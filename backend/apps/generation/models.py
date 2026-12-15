from django.contrib.postgres.functions import RandomUUID
from django.contrib.postgres.indexes import HashIndex
from django.db import models
from django.db.models.expressions import RawSQL
from django.db.models.functions import Lower
from apps.common.indexes import PostgreSQLIndex

from apps.projects.models import Project
from apps.library.models import Folder


class TriggerSetIntegerField(models.IntegerField):
    """An integer column a database trigger writes; inserts read the trigger's value back (RETURNING)."""
    db_returning = True


class GenerationNameOwner(models.Model):
    """One immutable name reservation, shared only by a draft and its finals."""
    id = models.UUIDField(primary_key=True)
    permanent_name = models.TextField()
    legacy_name_duplicate = models.IntegerField(default=0, db_default=0)

    class Meta:
        db_table = 'generation_name_owners'
        constraints = [models.UniqueConstraint(Lower('permanent_name'), models.F('legacy_name_duplicate'),
            name='generation_name_owners_name_key')]


class GeminiImageAttempt(models.Model):
    """Durable NB3 POST fence: only a recorded unbilled response permits another attempt."""
    id = models.UUIDField(primary_key=True, db_default=RandomUUID())
    generation = models.ForeignKey('Generation', on_delete=models.CASCADE, db_index=False)
    number = models.PositiveSmallIntegerField()
    owner = models.TextField()
    contract_hash = models.TextField()
    state = models.TextField()
    created_at = models.BigIntegerField()
    deadline_at = models.BigIntegerField()
    retry_at = models.BigIntegerField(null=True)
    response = models.JSONField(null=True)

    class Meta:
        db_table = 'gemini_image_attempts'
        constraints = [models.UniqueConstraint(fields=['generation', 'number'], name='gemini_image_attempt_number_key')]


class Generation(models.Model):
    id = models.UUIDField(primary_key=True, db_default=RandomUUID())
    permanent_name = models.TextField(null=True)
    legacy_name_duplicate = models.IntegerField(default=0, db_default=0)
    name_owner = models.ForeignKey(GenerationNameOwner, on_delete=models.RESTRICT, null=True, db_index=False)
    kind = models.TextField()
    status = models.TextField()
    cancellation_state = models.TextField(null=True)
    prompt = models.TextField()
    model = models.TextField()
    aspect_ratio = models.TextField()
    resolution = models.TextField(null=True)
    duration = models.IntegerField(null=True)
    url = models.TextField(null=True)
    poster = models.TextField(null=True)
    error = models.TextField(null=True)
    provider_responses = models.JSONField(null=True)
    submission_input = models.JSONField(null=True)
    # The validated result of a text job (kind 'text'), e.g. a board's AI sticky notes; null for media.
    output = models.JSONField(null=True)
    # Layer decomposition (Seedream 5.5, Nano Banana 3): [{url, zIndex, width?, height?, boundingBox?, textRecognition?}],
    # base image in `url`. Nano Banana 3 SVG_LAYERING stores one {url, mimeType 'image/svg+xml', label, zIndex} entry.
    layers = models.JSONField(null=True)
    # Set (epoch ms) when the stored master of a succeeded row was verified absent and unrecoverable. The row keeps its
    # status, cost and name; the library shows a "File missing" tile and downloads/exports skip it.
    media_missing_at = models.BigIntegerField(null=True)
    moderation_blocked = models.BooleanField(null=True)
    reference_images = models.JSONField(null=True)
    reference_videos = models.JSONField(null=True)
    reference_audios = models.JSONField(null=True)
    project = models.ForeignKey(Project, on_delete=models.RESTRICT, db_column='project_id', null=True, db_index=False)
    folder = models.ForeignKey(Folder, on_delete=models.RESTRICT, db_column='folder_id', null=True, db_index=False)
    user_id = models.UUIDField(null=True)
    # Provider cost (what ModelArk and the other providers bill) and how sure it is (apps.generation.cost_basis).
    cost_cents = models.IntegerField(default=0, db_default=0)
    cost_basis = models.TextField(default="estimated", db_default='estimated')
    # The user price: cost plus the model's margin (admin_dashboard.PricePolicy) as it stood when the row was created,
    # less any credit. The trigger generation_user_price derives both from cost_cents on every write, so no code path can
    # set a price apart from its cost; rows from before the column read their price as their cost (cost_basis.price_of).
    price_cents = TriggerSetIntegerField(null=True)
    price_margin_bps = TriggerSetIntegerField(null=True)
    # A credit given back to the user (manage.py credit_generation_prices, audited in generation_price_credits): the
    # trigger subtracts it from the price, never below zero, and the cost stays what the provider billed. Null is none.
    price_credit_cents = models.IntegerField(null=True)
    # Provider-reported usage behind a reconciled cost, e.g. {'tokens': [completion tokens per accepted task]} or
    # {'generatedImages': 3, 'sizes': ['2048x2048', ...]}; null while the cost is an estimate.
    provider_usage = models.JSONField(null=True)
    # When the billing resolver last asked the provider about a billing_unconfirmed row (epoch ms).
    cost_checked_at = models.BigIntegerField(null=True)
    is_favorite = models.BooleanField(default=False, db_default=False)
    favorited_at = models.BigIntegerField(null=True)
    task_id = models.TextField(null=True)
    source_generation_id = models.UUIDField(null=True)
    draft_task_id = models.TextField(null=True)
    submitted_at = models.BigIntegerField(null=True)
    provider_created_at = models.BigIntegerField(null=True)
    provider_updated_at = models.BigIntegerField(null=True)
    completed_at = models.BigIntegerField(null=True)
    last_poll_at = models.BigIntegerField(null=True)
    next_poll_at = models.BigIntegerField(null=True)
    poll_attempts = models.IntegerField(default=0, db_default=0)
    callback_received_at = models.BigIntegerField(null=True)
    provider_status = models.TextField(null=True)
    worker_lease_id = models.TextField(null=True)
    worker_lease_until = models.BigIntegerField(null=True)
    poll_error_count = models.IntegerField(default=0, db_default=0)
    last_poll_error_at = models.BigIntegerField(null=True)
    generate_audio = models.BooleanField(null=True)
    draft_mode = models.BooleanField(null=True)
    bitrate_mode = models.TextField(null=True)
    video_task_mode = models.TextField(null=True)
    progress_percent = models.IntegerField(null=True)
    progress_message = models.TextField(null=True)
    track_characters = models.BooleanField(null=True)
    depth_claim_id = models.UUIDField(null=True)
    depth_claim_worker_id = models.TextField(null=True)
    depth_reap_attempts = models.IntegerField(default=0, db_default=0)
    seed = models.IntegerField(null=True)
    candidate_task_ids = models.JSONField(null=True)
    continuation_frame_url = models.TextField(null=True)
    last_frame_url = models.TextField(null=True)
    flagged = models.BooleanField(default=False, db_default=False)
    flagged_at = models.BigIntegerField(null=True)
    flag_reason = models.TextField(null=True)
    judge_score = models.JSONField(null=True)
    location_version = models.IntegerField(default=1, db_default=1)
    # Agent provenance (apps.mcp_auth): 'mcp' for MCP submissions, 'agent' for the in-app Agents tab, 'board' for
    # board AI jobs, null for the web; 'mcp' and 'agent' share the agent budget (policy.AGENT_ORIGINS). mcp_token_id
    # is the grant id (an MCP token family or an Agents tab grant) and mcp_client_id the OAuth client row id; both
    # are null for web rows. agent_run_id links an Agents tab job to the run that submitted it.
    created_via = models.TextField(null=True)
    mcp_token_id = models.UUIDField(null=True)
    mcp_client_id = models.UUIDField(null=True)
    agent_run_id = models.UUIDField(null=True)
    created_at = models.BigIntegerField()
    updated_at = models.BigIntegerField()

    class Meta:
        managed = True
        db_table = 'generations'
        indexes = [
            PostgreSQLIndex(name='generations_created_at_idx', fields=['created_at']),
            PostgreSQLIndex(name='generations_queue_idx', fields=['status', 'kind', 'created_at']),
            PostgreSQLIndex(name='generations_project_id_idx', fields=['project']),
            PostgreSQLIndex(name='generations_folder_id_idx', fields=['folder']),
            PostgreSQLIndex(name='generations_user_created_idx', fields=['user_id', 'created_at']),
            PostgreSQLIndex(models.F('created_at').desc(nulls_last=True), models.F('id').desc(nulls_last=True), name='generations_created_keyset_idx'),
            PostgreSQLIndex(models.F('project').asc(nulls_last=True), models.F('created_at').desc(nulls_last=True), models.F('id').desc(nulls_last=True), name='generations_project_keyset_idx'),
            PostgreSQLIndex(models.F('folder').asc(nulls_last=True), models.F('created_at').desc(nulls_last=True), models.F('id').desc(nulls_last=True), name='generations_folder_keyset_idx'),
            PostgreSQLIndex(models.F('favorited_at').desc(nulls_last=True), models.F('id').desc(nulls_last=True), name='generations_favorite_keyset_idx', condition=models.Q(is_favorite=True)),
            PostgreSQLIndex(models.F('flagged_at').desc(nulls_last=True), models.F('id').desc(nulls_last=True), name='generations_flagged_keyset_idx', condition=models.Q(flagged=True)),
            PostgreSQLIndex(name='generations_stale_video_poll_idx', fields=['updated_at','created_at','id'],
                condition=models.Q(RawSQL("kind = 'video' and status in ('queued', 'running') and task_id is not null", [], output_field=models.BooleanField()))),
            PostgreSQLIndex(name='generations_coordinator_due_idx', fields=['status','next_poll_at','created_at'],
                condition=models.Q(RawSQL("(kind = 'video' and status in ('queued', 'running')) or (kind = 'image' and (status = 'queued' or (status = 'running' and model like 'Magnific %%')))", [], output_field=models.BooleanField()))),
            PostgreSQLIndex(name='generations_mcp_token_created_idx', fields=['mcp_token_id', 'created_at'],
                condition=models.Q(mcp_token_id__isnull=False)),
            HashIndex(name='generations_url_hash_idx', fields=['url']),
            PostgreSQLIndex(name='generations_agent_run_idx', fields=['agent_run_id'], condition=models.Q(agent_run_id__isnull=False)),
        ]


class GenerationNameChange(models.Model):
    """Immutable rename receipts, retained independently of media/user deletion."""
    id = models.UUIDField(primary_key=True)
    generation_id = models.UUIDField(db_index=True)
    old_name = models.TextField()
    new_name = models.TextField()
    actor_id = models.UUIDField()
    changed_at = models.BigIntegerField()
    transaction_id = models.BigIntegerField()

    class Meta:
        db_table = 'generation_name_changes'


class DeletedGenerationCost(models.Model):
    """What a deleted generation cost, kept when its row is deleted so spend still reconciles with the provider invoice.

    One row per deleted generation, written in the delete's transaction (apps.generation.history_writes)."""
    generation_id = models.UUIDField(primary_key=True)
    user_id = models.UUIDField(null=True)
    kind = models.TextField()
    model = models.TextField()
    provider_model = models.TextField(null=True)
    status = models.TextField()
    resolution = models.TextField(null=True)
    duration = models.IntegerField(null=True)
    task_id = models.TextField(null=True)
    cost_cents = models.IntegerField()
    price_cents = models.IntegerField()
    cost_basis = models.TextField()
    provider_usage = models.JSONField(null=True)
    created_via = models.TextField(null=True)
    mcp_token_id = models.UUIDField(null=True)
    mcp_client_id = models.UUIDField(null=True)
    created_at = models.BigIntegerField()
    billed_at = models.BigIntegerField()
    deleted_at = models.BigIntegerField()
    deleted_by = models.UUIDField(null=True)

    class Meta:
        db_table = 'deleted_generation_costs'
        indexes = [PostgreSQLIndex(name='deleted_generation_costs_billed_idx', fields=['billed_at']),
                   PostgreSQLIndex(name='deleted_generation_costs_created_idx', fields=['created_at'])]


class GenerationCostAdjustment(models.Model):
    """One generation's cost before and after a correction run (manage.py reconcile_generation_costs), so every
    correction is auditable and revertible. A row is applied at most once per run."""
    id = models.UUIDField(primary_key=True, db_default=RandomUUID())
    run_id = models.UUIDField()
    generation_id = models.UUIDField()
    category = models.TextField()
    before = models.JSONField()
    after = models.JSONField()
    applied_at = models.BigIntegerField()
    reverted_at = models.BigIntegerField(null=True)

    class Meta:
        db_table = 'generation_cost_adjustments'
        constraints = [models.UniqueConstraint(fields=['run_id', 'generation_id'], name='generation_cost_adjustments_run_uniq')]
        indexes = [PostgreSQLIndex(name='generation_cost_adjustments_gen_idx', fields=['generation_id'])]


class GenerationPriceCredit(models.Model):
    """One credit on one generation's user price (manage.py credit_generation_prices), with its reason and who gave it,
    so every credit is auditable and revertible. A row is credited at most once per run."""
    id = models.UUIDField(primary_key=True, db_default=RandomUUID())
    run_id = models.UUIDField()
    generation_id = models.UUIDField()
    user_id = models.UUIDField(null=True)
    credit_cents = models.IntegerField()
    price_before_cents = models.IntegerField()
    price_after_cents = models.IntegerField()
    reason = models.TextField()
    actor = models.TextField()
    applied_at = models.BigIntegerField()
    reverted_at = models.BigIntegerField(null=True)

    class Meta:
        db_table = 'generation_price_credits'
        constraints = [models.UniqueConstraint(fields=['run_id', 'generation_id'], name='generation_price_credits_run_uniq')]
        indexes = [PostgreSQLIndex(name='generation_price_credits_gen_idx', fields=['generation_id'])]
