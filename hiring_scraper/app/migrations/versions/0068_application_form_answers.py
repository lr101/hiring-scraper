"""Store pre-inspected employer form answers and profile-scoped browser apply URLs."""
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
        sa.Column('has_cover_letter_upload', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('input_digest', sa.String(length=64), nullable=True),
        sa.Column('questions', sa.JSON(), nullable=False),
        sa.Column('answers', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False, server_default='ok'),
        sa.Column('generation', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('language', sa.String(length=8), nullable=False, server_default='de'),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('available_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('lease_token', sa.String(length=64), nullable=True),
        sa.Column('request_options', sa.JSON(), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_application_form_answers_job_id', 'application_form_answers', ['job_id'])
    op.create_index(
        'ix_application_form_answers_queue',
        'application_form_answers',
        ['status', 'available_at'],
        postgresql_where=sa.text("status IN ('queued', 'running') AND available_at IS NOT NULL"),
    )

    op.create_table(
        'application_apply_urls',
        sa.Column('profile_id', sa.Integer(), sa.ForeignKey('user_profiles.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('job_id', sa.Integer(), sa.ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('url', sa.String(length=2000), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_application_apply_urls_job_id', 'application_apply_urls', ['job_id'])

    op.execute(sa.text(
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'hiring_app') THEN "
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE application_form_answers, application_apply_urls TO hiring_app; "
        "END IF; END $$"
    ))


def downgrade() -> None:
    op.drop_index('ix_application_apply_urls_job_id', table_name='application_apply_urls')
    op.drop_table('application_apply_urls')
    op.drop_index('ix_application_form_answers_queue', table_name='application_form_answers')
    op.drop_index('ix_application_form_answers_job_id', table_name='application_form_answers')
    op.drop_table('application_form_answers')
