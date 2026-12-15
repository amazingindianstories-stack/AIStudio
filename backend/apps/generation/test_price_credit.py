"""User-price credits (docs/architecture/pricing.md, "Credits"): the trigger takes a credit off the price and never below
zero while the provider cost stays, every reader of the price sees it, and manage.py credit_generation_prices applies
and reverts credits exactly once, with an audit row per credit.
"""
import io
import json
from unittest.mock import patch
from uuid import uuid4

from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from apps.admin_dashboard.models import PricePolicy
from apps.admin_dashboard.queries import COST
from apps.canvas import ai_allowance
from apps.mcp_auth import controls
from . import cost_basis
from .history_writes import keep_cost
from .models import DeletedGenerationCost, Generation, GenerationPriceCredit
from .serialization import generation_item
from .services import executor


def generation(**values):
    now = executor.now_ms()
    return Generation.objects.create(**{'kind': 'image', 'status': 'succeeded', 'model': 'Nano Banana 2.1', 'prompt': 'fixture',
                                        'aspect_ratio': '21:9', 'resolution': '2K', 'user_id': uuid4(), 'cost_cents': 6,
                                        'created_at': now, 'updated_at': now, **values})


def before_prices(item):
    """Make a row look written before migration 0015: no price and no margin."""
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL session_replication_role = 'replica'")   # ordinary triggers do not fire
        cursor.execute('UPDATE generations SET price_cents = NULL, price_margin_bps = NULL WHERE id = %s', [item.id])
        cursor.execute('SET LOCAL session_replication_role = DEFAULT')
    item.refresh_from_db()
    return item


def credit(item, cents):
    Generation.objects.filter(pk=item.pk).update(price_credit_cents=cents)
    item.refresh_from_db()
    return item


class TriggerTests(TestCase):
    def test_a_credit_lowers_the_price_and_keeps_the_cost(self):
        item = credit(generation(cost_cents=21, model='Nano Banana Pro'), 7)
        self.assertEqual((item.cost_cents, item.price_cents, item.price_credit_cents), (21, 14, 7))
        self.assertEqual(cost_basis.item_price(item), 14)
        Generation.objects.filter(pk=item.pk).update(price_credit_cents=None)
        item.refresh_from_db()
        self.assertEqual((item.cost_cents, item.price_cents), (21, 21), 'clearing the credit restores the price')

    def test_the_credit_comes_off_the_price_with_its_margin(self):
        PricePolicy.objects.create(model='Nano Banana 2.1', margin_bps=5000, updated_at=1)
        item = credit(generation(cost_cents=6), 2)
        self.assertEqual((item.price_margin_bps, item.price_cents), (5000, 7))   # 6 + 3 - 2
        self.assertEqual(cost_basis.item_price(item), 7)
        Generation.objects.filter(pk=item.pk).update(cost_cents=8)
        item.refresh_from_db()
        self.assertEqual(item.price_cents, 10, 'a later cost change keeps the credit')   # 8 + 4 - 2

    def test_the_price_never_goes_below_zero(self):
        item = credit(generation(cost_cents=6), 9)
        self.assertEqual(item.price_cents, 0)
        self.assertEqual(cost_basis.item_price(item), 0)
        self.assertEqual(cost_basis.price_of(6, 0, 9), 0)

    def test_a_row_from_before_prices_is_priced_when_credited(self):
        item = credit(before_prices(generation(cost_cents=6)), 2)
        self.assertEqual((item.price_margin_bps, item.price_cents), (None, 4))
        self.assertEqual(cost_basis.item_price(item), 4)

    def test_a_credit_must_be_positive(self):
        item = generation()
        for cents in (0, -1):
            with self.subTest(cents=cents), self.assertRaises(IntegrityError), transaction.atomic():
                Generation.objects.filter(pk=item.pk).update(price_credit_cents=cents)

    def test_a_new_row_without_a_credit_is_priced_as_before(self):
        item = generation(cost_cents=21)
        self.assertEqual((item.price_cents, item.price_credit_cents), (21, None))


class ReaderTests(TestCase):
    def test_spend_caps_and_admin_totals_count_the_credited_price_and_the_full_cost(self):
        user = uuid4()
        rows = [credit(generation(user_id=user, created_via='mcp'), 2), generation(user_id=user, created_via='mcp'),
                credit(generation(user_id=user, created_via='board', model='Nano Banana Pro', cost_cents=21), 7)]
        self.assertEqual(controls._generation_cents(Generation.objects.filter(id__in=[row.id for row in rows[:2]])), 10)
        self.assertEqual(ai_allowance.spent_cents(user), 14)
        with connection.cursor() as cursor:
            cursor.execute('SELECT ' + COST + ' FROM generations WHERE user_id = %s', [user])
            totals = dict(zip([column.name for column in cursor.description], cursor.fetchone()))
        self.assertEqual((totals['cost'], totals['price']), (33, 24))

    def test_the_library_item_shows_the_credited_price_and_the_credit(self):
        item = credit(generation(), 2)
        public = generation_item(item, filename='x.png')
        self.assertEqual((public['costCents'], public['priceCents'], public['priceCreditCents']), (6, 4, 2))
        self.assertNotIn('priceCreditCents', generation_item(generation(), filename='y.png'))

    def test_a_deleted_credited_job_keeps_its_credited_price(self):
        item = credit(generation(), 2)
        keep_cost(item, None)
        self.assertEqual(DeletedGenerationCost.objects.values_list('cost_cents', 'price_cents').get(generation_id=item.id), (6, 4))


class CreditCommandTests(TestCase):
    REASON = 'Nano Banana 2K/4K stored at 1K'

    def run_command(self, *args, lines=None):
        out = io.StringIO()
        extra = ()
        if lines is not None:
            extra = ('--input', '-', '--reason', self.REASON, '--actor', 'ops')
        with patch('sys.stdin', io.StringIO(lines or '')):
            call_command('credit_generation_prices', *args, *extra, stdout=out)
        text = out.getvalue()
        return json.loads(text[text.index('{'):])

    def rows(self):
        self.alice, self.bob = uuid4(), uuid4()
        return {
            'alice_21': generation(user_id=self.alice),
            'alice_pro': generation(user_id=self.alice, model='Nano Banana Pro', cost_cents=21),
            'bob_legacy': before_prices(generation(user_id=self.bob)),
            'too_much': generation(user_id=self.bob),
            'untouched': generation(user_id=self.bob),
        }

    def lines(self, made, missing):
        return '\n'.join(['# incident credit', f"{made['alice_21'].id} 2", f"{made['alice_pro'].id} 7  # pro",
                          f"{made['bob_legacy'].id} 2", f"{made['too_much'].id} 7", f'{missing} 2', ''])

    def state(self, item):
        item.refresh_from_db()
        return item.cost_cents, item.price_cents, item.price_credit_cents

    def test_dry_run_changes_nothing_and_apply_credits_each_listed_row_once(self):
        made, missing = self.rows(), uuid4()
        snapshot = {name: self.state(item) for name, item in made.items()}
        dry = self.run_command(lines=self.lines(made, missing))
        self.assertEqual((dry['mode'], dry['runId'], dry['credited'], dry['creditCents']), ('dry-run', None, 3, 11))
        self.assertEqual({name: self.state(item) for name, item in made.items()}, snapshot)
        self.assertFalse(GenerationPriceCredit.objects.exists())

        applied = self.run_command('--apply', lines=self.lines(made, missing))
        self.assertEqual((applied['credited'], applied['creditCents']), (3, 11))
        self.assertEqual(applied['creditCentsByUser'], {str(self.alice): 9, str(self.bob): 2})
        self.assertEqual(applied['skipped'], {'credit exceeds the price': 1, 'not found (deleted or never existed)': 1})
        self.assertEqual({name: self.state(item) for name, item in made.items()}, {
            'alice_21': (6, 4, 2), 'alice_pro': (21, 14, 7), 'bob_legacy': (6, 4, 2), 'too_much': (6, 6, None), 'untouched': (6, 6, None)})
        record = GenerationPriceCredit.objects.get(generation_id=made['alice_pro'].id)
        self.assertEqual((str(record.run_id), record.user_id, record.credit_cents, record.price_before_cents, record.price_after_cents,
                          record.reason, record.actor, record.reverted_at),
                         (applied['runId'], self.alice, 7, 21, 14, self.REASON, 'ops', None))

        again = self.run_command('--apply', lines=self.lines(made, missing))
        self.assertEqual((again['credited'], again['runId']), (0, None), 'a credited row is never credited twice')
        self.assertEqual(again['skipped']['already credited (revert that credit first)'], 3)
        self.assertEqual(GenerationPriceCredit.objects.count(), 3)

    def test_revert_takes_a_run_back_except_rows_changed_or_deleted_since(self):
        made = self.rows()
        run_id = self.run_command('--apply', lines=self.lines(made, uuid4()))['runId']
        Generation.objects.filter(pk=made['alice_pro'].pk).update(price_credit_cents=5)
        GenerationPriceCredit.objects.filter(generation_id=made['bob_legacy'].id).update(generation_id=uuid4())
        preview = self.run_command('--revert', run_id)
        self.assertEqual((preview['revert'], preview['creditCents']), ({'reverted': 1, 'changed since': 1, 'deleted': 1}, 2))
        self.assertEqual(self.state(made['alice_21']), (6, 4, 2), 'a revert without --apply changes nothing')
        self.assertEqual(self.run_command('--revert', run_id, '--apply')['revert'], preview['revert'])
        self.assertEqual(self.state(made['alice_21']), (6, 6, None))
        self.assertEqual(self.state(made['alice_pro']), (21, 16, 5))
        self.assertIsNotNone(GenerationPriceCredit.objects.get(generation_id=made['alice_21'].id).reverted_at)
        with self.assertRaisesMessage(CommandError, 'has no applied credits'):
            self.run_command('--revert', str(uuid4()))
        rerun = self.run_command('--apply', lines=f"{made['alice_21'].id} 2\n")
        self.assertEqual(rerun['credited'], 1, 'a reverted row can be credited again')

    def test_bad_input_refuses_the_whole_run(self):
        item = generation()
        for text, message in [(f'{item.id} 0', 'positive whole number'), (f'{item.id} -2', 'positive whole number'),
                              (f'{item.id} 1.5', 'positive whole number'), ('not-a-uuid 2', 'positive whole number'),
                              (f'{item.id} 2\n{item.id} 3', 'listed twice'), ('# nothing\n', 'lists no credits')]:
            with self.subTest(text=text), self.assertRaisesMessage(CommandError, message):
                self.run_command('--apply', lines=text)
        self.assertEqual(self.state(item), (6, 6, None))

    def test_reason_actor_and_input_are_required(self):
        with self.assertRaisesMessage(CommandError, '--input is required'):
            call_command('credit_generation_prices', '--reason', 'r', '--actor', 'a', stdout=io.StringIO())
        for args in (('--reason', ' ', '--actor', 'a'), ('--actor', 'a'), ('--reason', 'r')):
            with self.subTest(args=args), self.assertRaisesMessage(CommandError, '--reason and --actor are required'):
                call_command('credit_generation_prices', '--input', '-', *args, stdout=io.StringIO())


class MigrationTests(TransactionTestCase):
    def test_upgrade_keeps_every_price_and_downgrade_restores_the_old_trigger(self):
        executor = MigrationExecutor(connection)
        final = executor.loader.graph.leaf_nodes()
        previous = [node for node in final if node[0] != 'generation'] + [('generation', '0015_generation_price_and_cost_records')]
        identifier = uuid4()
        try:
            executor.migrate(previous)
            old = executor.loader.project_state(previous).apps.get_model('generation', 'Generation')
            old.objects.create(id=identifier, kind='image', status='succeeded', prompt='old', model='Nano Banana Pro', aspect_ratio='1:1',
                               cost_cents=21, created_at=1, updated_at=2)
            executor = MigrationExecutor(connection)
            self.assertEqual([(m.app_label, m.name) for m, backward in executor.migration_plan(final)],
                             [('generation', '0016_generation_price_credit'), ('generation', '0017_nb3_threads'),
                              ('generation', '0018_generation_mask_chain_index')])
            executor.migrate(final)
            row = Generation.objects.get(pk=identifier)
            self.assertEqual((row.cost_cents, row.price_cents, row.price_margin_bps, row.price_credit_cents), (21, 21, 0, None))
            self.assertEqual(credit(row, 7).price_cents, 14)
            Generation.objects.filter(pk=identifier).update(price_credit_cents=None)

            MigrationExecutor(connection).migrate(previous)
            with connection.cursor() as cursor:
                cursor.execute("SELECT to_regclass('public.generation_price_credits')")
                self.assertIsNone(cursor.fetchone()[0])
                cursor.execute('UPDATE generations SET cost_cents = 22 WHERE id = %s RETURNING price_cents', [identifier])
                self.assertEqual(cursor.fetchone()[0], 22, 'the old trigger prices rows again')
        finally:
            MigrationExecutor(connection).migrate(final)
