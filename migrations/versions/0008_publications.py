from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_RUN_STATUSES = "status IN ('queued', 'running', 'done', 'failed')"
NEW_RUN_STATUSES = (
    "status IN ('queued', 'running', 'done', 'failed', 'awaiting_approval', 'publishing', 'published', "
    "'publish_failed', 'rejected')"
)
LEASE_INVARIANT = (
    "(status = 'running') = (lease_token IS NOT NULL AND lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)"
)


def upgrade() -> None:
    op.drop_constraint(op.f("ck_runs_status_valid"), "runs", type_="check")
    op.create_check_constraint(op.f("ck_runs_status_valid"), "runs", NEW_RUN_STATUSES)
    op.create_table(
        "publications",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.Text(), server_default="queued", nullable=False),
        sa.Column("repo_full_name", sa.Text(), nullable=False),
        sa.Column("branch", sa.Text(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("lease_token", sa.Uuid(), nullable=True),
        sa.Column("lease_owner", sa.Text(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("base_branch", sa.Text(), nullable=True),
        sa.Column("commit_sha", sa.String(length=40), nullable=True),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("pr_url", sa.Text(), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'done', 'failed')", name=op.f("ck_publications_status_valid")
        ),
        sa.CheckConstraint(LEASE_INVARIANT, name=op.f("ck_publications_lease_matches_status")),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_publications_attempts_non_negative")),
        sa.CheckConstraint(
            "commit_sha IS NULL OR commit_sha ~ '^[0-9a-f]{40}$'", name=op.f("ck_publications_commit_sha_hex")
        ),
        sa.CheckConstraint("pr_number IS NULL OR pr_number >= 1", name=op.f("ck_publications_pr_number_positive")),
        sa.CheckConstraint("branch LIKE 'bugproof/%'", name=op.f("ck_publications_branch_prefix")),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], name=op.f("fk_publications_run_id_runs"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_publications")),
    )
    op.create_index(
        "ix_publications_claimable",
        "publications",
        ["next_attempt_at", "created_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_publications_lease_expiry",
        "publications",
        ["lease_expires_at"],
        postgresql_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_publications_lease_expiry", table_name="publications", postgresql_where=sa.text("status = 'running'")
    )
    op.drop_index("ix_publications_claimable", table_name="publications", postgresql_where=sa.text("status = 'queued'"))
    op.drop_table("publications")
    op.execute(
        "UPDATE runs SET status = 'done', error_code = NULL, error_message = NULL, "
        "finished_at = coalesce(finished_at, now()), updated_at = now() "
        "WHERE status IN ('awaiting_approval', 'publishing', 'published', 'publish_failed', 'rejected')"
    )
    op.drop_constraint(op.f("ck_runs_status_valid"), "runs", type_="check")
    op.create_check_constraint(op.f("ck_runs_status_valid"), "runs", OLD_RUN_STATUSES)
