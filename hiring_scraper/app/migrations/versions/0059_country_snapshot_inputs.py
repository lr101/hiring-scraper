"""Keep reusable country search inputs separate from public geography."""
from alembic import op
import sqlalchemy as sa

revision = '0059_country_snapshot_inputs'
down_revision = '0058_profile_attachments'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('job_search_results', sa.Column('projection', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('job_search_results', 'projection')
