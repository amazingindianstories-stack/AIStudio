"""Give users back part of what they were charged for given generations, without touching the provider cost.

The input names each generation and its credit in cents, one per line (``<generation id> <cents>``; blank lines and
``#`` comments are ignored), from a file or ``-`` for standard input. The credit is stored in
``generations.price_credit_cents`` and the database trigger takes it off the user price, never below zero, so every
spend cap, admin price total and agent spend report counts the lower price at once. ``cost_cents`` stays what the
provider billed, so provider spend still matches the invoice.

Dry run by default: it prints what would be credited, per user, and why other lines were left alone. ``--apply``
writes, one row per transaction, and keeps one generation_price_credits row per credit, with the reason, who gave it
and the price before and after, under the run's id. ``--revert RUN_ID --apply`` takes a run's credits back where
nobody has changed them since. Rerunning is safe: a generation that holds a credit is never credited again until that
credit is reverted, and a credit larger than the price is refused.
"""
import json
import re
import sys
from collections import Counter
from uuid import UUID, uuid4

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.common.leases import now_ms
from apps.generation.cost_basis import item_price
from apps.generation.models import Generation, GenerationPriceCredit

LINE = re.compile(r'^(\S+)\s+(\d+)$')


def parse(text):
    """[(generation id, cents)] in input order; any malformed, zero or repeated line refuses the whole input."""
    credits, seen = [], set()
    for number, line in enumerate(text.splitlines(), 1):
        line = line.split('#', 1)[0].strip()
        if not line:
            continue
        match = LINE.match(line)
        try:
            identifier = UUID(match[1]) if match else None
        except ValueError:
            identifier = None
        if identifier is None or int(match[2]) <= 0:
            raise CommandError(f'Line {number}: expected "<generation id> <cents>" with a positive whole number of cents.')
        if identifier in seen:
            raise CommandError(f'Line {number}: generation {identifier} is listed twice.')
        seen.add(identifier)
        credits.append((identifier, int(match[2])))
    if not credits:
        raise CommandError('The input lists no credits.')
    return credits


class Command(BaseCommand):
    help = "Credit part of the user price of given generations; the provider cost is kept (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument('--input', dest='source', metavar='PATH', help='Lines of "<generation id> <cents>"; - reads standard input.')
        parser.add_argument('--reason', help='Required: why the credit is given (the incident), kept with every credit.')
        parser.add_argument('--actor', help='Required: who gives the credit, kept with every credit.')
        parser.add_argument('--apply', action='store_true', help='Write the credits. Without it nothing is changed.')
        parser.add_argument('--revert', metavar='RUN_ID', help="Take back a run's credits (with --apply).")
        parser.add_argument('--show-rows', action='store_true', help='Print one line per generation credited or skipped.')

    def handle(self, *args, source, reason, actor, apply, revert, show_rows, **options):
        if revert:
            return self.revert(revert, apply=apply, show_rows=show_rows)
        if not source:
            raise CommandError('--input is required.')
        if not (reason or '').strip() or not (actor or '').strip():
            raise CommandError('--reason and --actor are required.')
        if source == '-':
            text = sys.stdin.read()
        else:
            with open(source, encoding='utf-8') as lines:
                text = lines.read()
        credits = parse(text)
        run_id, now = uuid4(), now_ms()
        by_user, skips, total, count = Counter(), Counter(), 0, 0
        for identifier, cents in credits:
            with transaction.atomic():
                rows = Generation.objects.filter(pk=identifier)
                item = (rows.select_for_update() if apply else rows).first()
                skip = self.refusal(item, cents)
                before = None if skip else item_price(item)
                if skip is None and apply:
                    Generation.objects.filter(pk=item.pk).update(price_credit_cents=cents, updated_at=max(now, item.updated_at + 1))
                    item.refresh_from_db(fields=['price_cents', 'price_credit_cents'])
                    GenerationPriceCredit.objects.create(
                        run_id=run_id, generation_id=item.id, user_id=item.user_id, credit_cents=cents, price_before_cents=before,
                        price_after_cents=item.price_cents, reason=reason.strip(), actor=actor.strip(), applied_at=now)
            if skip:
                skips[skip] += 1
                if show_rows:
                    self.stdout.write(f'skip   {identifier}: {skip}')
                continue
            count += 1
            total += cents
            by_user[str(item.user_id)] += cents
            if show_rows:
                self.stdout.write(f'credit {identifier} user {item.user_id}: {cents} cents, price {before} -> {before - cents}')
        self.stdout.write(json.dumps({'mode': 'apply' if apply else 'dry-run', 'runId': str(run_id) if apply and count else None,
                                      'credited': count, 'creditCents': total, 'creditCentsByUser': dict(sorted(by_user.items())),
                                      'skipped': dict(skips)}, indent=2))

    @staticmethod
    def refusal(item, cents):
        if item is None:
            return 'not found (deleted or never existed)'
        if item.price_credit_cents is not None:
            return 'already credited (revert that credit first)'
        if cents > item_price(item):
            return 'credit exceeds the price'
        return None

    def revert(self, run_id, *, apply, show_rows):
        try:
            run_id = UUID(run_id)
        except ValueError:
            raise CommandError('--revert needs a run id (a UUID).')
        credits = GenerationPriceCredit.objects.filter(run_id=run_id, reverted_at__isnull=True).order_by('applied_at', 'generation_id')
        if not credits.exists():
            raise CommandError(f'Run {run_id} has no applied credits.')
        now, counts, cents = now_ms(), Counter(), 0
        for credit in credits.iterator(chunk_size=500):
            with transaction.atomic():
                item = Generation.objects.select_for_update().filter(pk=credit.generation_id).first()
                # Lock and recheck the audit row after the generation lock: another revert may have
                # finished while we waited, followed by a fresh credit of the same amount.
                credit = GenerationPriceCredit.objects.select_for_update().get(pk=credit.pk)
                if credit.reverted_at is not None:
                    outcome = 'already reverted'
                elif item is None:
                    outcome = 'deleted'
                elif item.price_credit_cents != credit.credit_cents:
                    outcome = 'changed since'
                else:
                    outcome = 'reverted'
                    cents += credit.credit_cents
                    if apply:
                        Generation.objects.filter(pk=item.pk).update(price_credit_cents=None, updated_at=max(now, item.updated_at + 1))
                        GenerationPriceCredit.objects.filter(pk=credit.pk).update(reverted_at=now)
            counts[outcome] += 1
            if show_rows:
                self.stdout.write(f'{outcome} {credit.generation_id}')
        self.stdout.write(json.dumps({'mode': 'apply' if apply else 'dry-run', 'runId': str(run_id), 'revert': dict(counts),
                                      'creditCents': cents}, indent=2))
