from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BASELINE_STATUSES = (
    "'passed', 'failed', 'no_tests', 'collection_error', 'timeout', 'oom', 'install_failed', 'install_timeout', "
    "'report_missing', 'report_invalid', 'report_too_large', 'pytest_error', 'unsupported_python', 'repo_too_large'"
)
COUNTS_NON_NEGATIVE = "total >= 0 AND passed >= 0 AND failed >= 0 AND errors >= 0 AND skipped >= 0"


def upgrade() -> None:
    op.create_table(
        "run_baselines",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("commit_sha", sa.String(length=40), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("python", sa.Text(), nullable=True),
        sa.Column("image_id", sa.Text(), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("passed", sa.Integer(), nullable=False),
        sa.Column("failed", sa.Integer(), nullable=False),
        sa.Column("errors", sa.Integer(), nullable=False),
        sa.Column("skipped", sa.Integer(), nullable=False),
        sa.Column("report", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(f"status IN ({BASELINE_STATUSES})", name=op.f("ck_run_baselines_status_valid")),
        sa.CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name=op.f("ck_run_baselines_commit_sha_hex")),
        sa.CheckConstraint(COUNTS_NON_NEGATIVE, name=op.f("ck_run_baselines_counts_non_negative")),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], name=op.f("fk_run_baselines_run_id_runs"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id", name=op.f("pk_run_baselines")),
    )


def downgrade() -> None:
    op.drop_table("run_baselines")
