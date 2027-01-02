"""Store pre-inspected employer form questions and grounded pre-generated answers."""
from alembic import op
import sqlalchemy as sa

revision = '0068_application_form_answers'
down_revision = '0067_application_directions'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'application_form_answers',
        sa.Column('profile_id', sa.Integer(), sa.ForeignKey('user_profiles.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('job_id', sa.Integer(), sa.ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('source_url', sa.String(length=2000), nullable=False),
        sa.Column('tone', sa.String(length=16), nullable=False),
        sa.Column('has_cover_letter_upload', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('input_digest', sa.String(length=64), nullable=True),
        sa.Column('questions', sa.JSON(), nullable=False),
        sa.Column('answers', sa.JSON(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_application_form_answers_job_id', 'application_form_answers', ['job_id'])


def downgrade() -> None:
    op.drop_index('ix_application_form_answers_job_id', table_name='application_form_answers')
    op.drop_table('application_form_answers')
