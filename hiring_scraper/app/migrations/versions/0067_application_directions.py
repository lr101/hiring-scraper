"""Store which job direction the applicant chose for one application."""
from alembic import op
import sqlalchemy as sa

revision = '0067_application_directions'
down_revision = '0066_job_missing_since'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'application_directions',
        sa.Column('profile_id', sa.Integer(), sa.ForeignKey('user_profiles.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('job_id', sa.Integer(), sa.ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('direction_id', sa.String(length=40), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_application_directions_job_id', 'application_directions', ['job_id'])


def downgrade() -> None:
    op.drop_index('ix_application_directions_job_id', table_name='application_directions')
    op.drop_table('application_directions')
