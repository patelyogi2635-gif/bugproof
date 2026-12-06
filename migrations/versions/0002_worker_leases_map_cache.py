from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LEASE_INVARIANT = (
    "(status = 'running') = (lease_token IS NOT NULL AND lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)"
)


def upgrade() -> None:
    op.add_column("runs", sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False))
    op.add_column(
        "runs",
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.add_column("runs", sa.Column("lease_token", sa.Uuid(), nullable=True))
    op.add_column("runs", sa.Column("lease_owner", sa.Text(), nullable=True))
    op.add_column("runs", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("runs", sa.Column("map_schema_version", sa.Integer(), nullable=True))
    op.add_column("runs", sa.Column("map_config_hash", sa.Text(), nullable=True))

    op.execute(
        "UPDATE runs SET status = 'failed', error_code = 'worker_lost', "
        "error_message = 'Run was running before the worker existed', finished_at = now(), updated_at = now() "
        "WHERE status = 'running'"
    )

    op.create_check_constraint(op.f("ck_runs_attempts_non_negative"), "runs", "attempts >= 0")
    op.create_check_constraint(op.f("ck_runs_lease_matches_status"), "runs", LEASE_INVARIANT)
    op.create_index(
        "ix_runs_claimable",
        "runs",
        ["next_attempt_at", "created_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_runs_lease_expiry",
        "runs",
        ["lease_expires_at"],
        postgresql_where=sa.text("status = 'running'"),
    )

    op.create_table(
        "repo_maps",
        sa.Column("commit_sha", sa.String(length=40), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("config_hash", sa.Text(), nullable=False),
        sa.Column("map_json", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name=op.f("ck_repo_maps_commit_sha_hex")),
        sa.CheckConstraint("size_bytes >= 0", name=op.f("ck_repo_maps_size_non_negative")),
        sa.PrimaryKeyConstraint("commit_sha", "schema_version", "config_hash", name=op.f("pk_repo_maps")),
    )


def downgrade() -> None:
    op.drop_table("repo_maps")
    op.drop_index("ix_runs_lease_expiry", table_name="runs", postgresql_where=sa.text("status = 'running'"))
    op.drop_index("ix_runs_claimable", table_name="runs", postgresql_where=sa.text("status = 'queued'"))
    op.drop_constraint(op.f("ck_runs_lease_matches_status"), "runs", type_="check")
    op.drop_constraint(op.f("ck_runs_attempts_non_negative"), "runs", type_="check")
    op.drop_column("runs", "map_config_hash")
    op.drop_column("runs", "map_schema_version")
    op.drop_column("runs", "lease_expires_at")
    op.drop_column("runs", "lease_owner")
    op.drop_column("runs", "lease_token")
    op.drop_column("runs", "next_attempt_at")
    op.drop_column("runs", "attempts")
