"""Initial durable execution schema and singleton lock rows.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-29 23:45:00
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "runtime_state",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("emergency_stop", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_by", sa.String(length=128), nullable=True),
        sa.Column("updated_reason", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "jobs",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True, unique=True),
        sa.Column("mode", sa.String(length=32), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("model_profile", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("worker_id", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("budget_tokens", sa.Integer(), nullable=False),
        sa.Column("budget_usd", sa.Float(), nullable=False),
        sa.Column("reserved_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("actual_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("uncertain_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reserved_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("actual_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("uncertain_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("missing_gaps_json", sa.JSON(), nullable=True),
        sa.Column("final_answer", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
    )
    op.create_index("ix_jobs_status", "jobs", ["status"])
    op.create_index("ix_jobs_lease_expires_at", "jobs", ["lease_expires_at"])
    op.create_index("ix_jobs_expires_at", "jobs", ["expires_at"])
    op.create_index("ix_jobs_created_at", "jobs", ["created_at"])

    op.create_table(
        "task_nodes",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "job_id",
            sa.String(length=64),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role_title", sa.String(length=128), nullable=False),
        sa.Column("spec_json", sa.JSON(), nullable=False),
        sa.Column("depends_on_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reassigned_from", sa.String(length=64), nullable=True),
        sa.Column("output_summary", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_task_nodes_job_id", "task_nodes", ["job_id"])

    op.create_table(
        "sources",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "job_id",
            sa.String(length=64),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("cleaned_text", sa.Text(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=True),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sources_job_id", "sources", ["job_id"])
    op.create_index("ix_sources_content_hash", "sources", ["content_hash"])

    op.create_table(
        "claims",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "job_id",
            sa.String(length=64),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "task_id",
            sa.String(length=64),
            sa.ForeignKey("task_nodes.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("author_agent", sa.String(length=128), nullable=False),
        sa.Column("claim_type", sa.String(length=32), nullable=False),
        sa.Column("claim_text", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("support_payload_json", sa.JSON(), nullable=True),
        sa.Column("revision_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_claims_job_id", "claims", ["job_id"])

    op.create_table(
        "claim_revisions",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "job_id",
            sa.String(length=64),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "claim_id",
            sa.String(length=64),
            sa.ForeignKey("claims.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("claim_text_snapshot", sa.Text(), nullable=False),
        sa.Column("verdict", sa.String(length=32), nullable=False),
        sa.Column("deterministic_check_passed", sa.Boolean(), nullable=True),
        sa.Column("reviewer_notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_claim_revisions_job_id", "claim_revisions", ["job_id"])
    op.create_index("ix_claim_revisions_claim_id", "claim_revisions", ["claim_id"])

    op.create_table(
        "agent_messages",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "job_id",
            sa.String(length=64),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("task_id", sa.String(length=64), nullable=True),
        sa.Column("sender", sa.String(length=128), nullable=False),
        sa.Column("recipient", sa.String(length=128), nullable=False),
        sa.Column("message_type", sa.String(length=32), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("evidence_refs_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_agent_messages_job_id", "agent_messages", ["job_id"])

    op.create_table(
        "job_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "job_id",
            sa.String(length=64),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_job_events_job_id", "job_events", ["job_id"])

    op.create_table(
        "provider_usage_ledger",
        sa.Column("call_id", sa.String(length=64), primary_key=True),
        sa.Column("job_id", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("outcome", sa.String(length=40), nullable=False),
        sa.Column("reserved_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reserved_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("actual_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("actual_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("uncertain_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("uncertain_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("error_category", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(reserved_tokens >= 0 AND actual_tokens >= 0 AND uncertain_tokens >= 0)",
            name="ck_ledger_nonneg_tokens",
        ),
        sa.CheckConstraint(
            "(reserved_cost_usd >= 0 AND actual_cost_usd >= 0 AND uncertain_cost_usd >= 0)",
            name="ck_ledger_nonneg_cost",
        ),
        sa.CheckConstraint(
            "((CASE WHEN reserved_tokens > 0 OR reserved_cost_usd > 0 THEN 1 ELSE 0 END) + "
            "(CASE WHEN actual_tokens > 0 OR actual_cost_usd > 0 THEN 1 ELSE 0 END) + "
            "(CASE WHEN uncertain_tokens > 0 OR uncertain_cost_usd > 0 THEN 1 ELSE 0 END)) <= 1",
            name="ck_ledger_single_active_bucket",
        ),
    )
    op.create_index("ix_provider_usage_ledger_job_id", "provider_usage_ledger", ["job_id"])
    op.create_index("ix_provider_usage_ledger_created_at", "provider_usage_ledger", ["created_at"])
    op.create_index("ix_ledger_outcome_created", "provider_usage_ledger", ["outcome", "created_at"])
    op.create_index("ix_ledger_job_outcome", "provider_usage_ledger", ["job_id", "outcome"])

    # Seed singleton global budget-lock row and operator-controls row.
    now = datetime.now(UTC)
    runtime_table = sa.table(
        "runtime_state",
        sa.column("id", sa.String),
        sa.column("emergency_stop", sa.Boolean),
        sa.column("updated_by", sa.String),
        sa.column("updated_reason", sa.Text),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(
        runtime_table,
        [
            {
                "id": "global_24h_budget",
                "emergency_stop": False,
                "updated_by": "alembic_0001",
                "updated_reason": "singleton_lock_row",
                "updated_at": now,
            },
            {
                "id": "operator_controls",
                "emergency_stop": False,
                "updated_by": "alembic_0001",
                "updated_reason": "initial_controls",
                "updated_at": now,
            },
        ],
    )


def downgrade() -> None:
    op.drop_index("ix_ledger_job_outcome", table_name="provider_usage_ledger")
    op.drop_index("ix_ledger_outcome_created", table_name="provider_usage_ledger")
    op.drop_index("ix_provider_usage_ledger_created_at", table_name="provider_usage_ledger")
    op.drop_index("ix_provider_usage_ledger_job_id", table_name="provider_usage_ledger")
    op.drop_table("provider_usage_ledger")
    op.drop_index("ix_job_events_job_id", table_name="job_events")
    op.drop_table("job_events")
    op.drop_index("ix_agent_messages_job_id", table_name="agent_messages")
    op.drop_table("agent_messages")
    op.drop_index("ix_claim_revisions_claim_id", table_name="claim_revisions")
    op.drop_index("ix_claim_revisions_job_id", table_name="claim_revisions")
    op.drop_table("claim_revisions")
    op.drop_index("ix_claims_job_id", table_name="claims")
    op.drop_table("claims")
    op.drop_index("ix_sources_content_hash", table_name="sources")
    op.drop_index("ix_sources_job_id", table_name="sources")
    op.drop_table("sources")
    op.drop_index("ix_task_nodes_job_id", table_name="task_nodes")
    op.drop_table("task_nodes")
    op.drop_index("ix_jobs_created_at", table_name="jobs")
    op.drop_index("ix_jobs_expires_at", table_name="jobs")
    op.drop_index("ix_jobs_lease_expires_at", table_name="jobs")
    op.drop_index("ix_jobs_status", table_name="jobs")
    op.drop_table("jobs")
    op.drop_table("runtime_state")
