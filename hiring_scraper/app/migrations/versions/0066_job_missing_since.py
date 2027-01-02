"""Record since when complete scans have missed a job, so a posting is not closed within hours."""
from alembic import op
import sqlalchemy as sa

revision = '0066_job_missing_since'
down_revision = '0065_employer_posting_websites'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('jobs', sa.Column('missing_since', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('jobs', 'missing_since')
