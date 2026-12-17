"""Store the applicant's own reason for a job, used by cover letters."""
from alembic import op
import sqlalchemy as sa

revision = "0062_application_motivations"
down_revision = "0061_deduplicate_job_feeds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "application_motivations",
        sa.Column("profile_id", sa.Integer(), sa.ForeignKey("user_profiles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("text", sa.String(length=600), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_application_motivations_job_id", "application_motivations", ["job_id"])


def downgrade() -> None:
    op.drop_index("ix_application_motivations_job_id", table_name="application_motivations")
    op.drop_table("application_motivations")
