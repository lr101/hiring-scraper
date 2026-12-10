"""Indexed sheet matching without an inventory scan on every import."""
from alembic import op
import sqlalchemy as sa

revision = '0055_sheet_match_keys'
down_revision = '0054_auto_apply'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keep the initial snapshot consistent. Reads remain available; old workers
    # resume afterward and the trigger below retains their changes for repair.
    op.execute('LOCK TABLE jobs IN SHARE ROW EXCLUSIVE MODE')
    op.create_table(
        'job_sheet_match_keys',
        sa.Column('key_hash', sa.String(64), primary_key=True),
        sa.Column('job_id', sa.Integer(), sa.ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True),
    )
    op.create_index('ix_job_sheet_match_keys_job_id', 'job_sheet_match_keys', ['job_id'])
    op.create_table(
        'job_sheet_match_dirty',
        sa.Column('job_id', sa.Integer(), sa.ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True),
    )
    op.execute("""
        CREATE FUNCTION mark_job_sheet_match_dirty() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF NEW.title IS NOT DISTINCT FROM OLD.title
                   AND NEW.url IS NOT DISTINCT FROM OLD.url
                   AND (NEW.raw_metadata->>'apply_url') IS NOT DISTINCT FROM (OLD.raw_metadata->>'apply_url') THEN
                    RETURN NEW;
                END IF;
            END IF;
            INSERT INTO job_sheet_match_dirty(job_id) VALUES (NEW.id) ON CONFLICT DO NOTHING;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER jobs_sheet_match_dirty AFTER INSERT OR UPDATE OF title, url, raw_metadata ON jobs
        FOR EACH ROW EXECUTE FUNCTION mark_job_sheet_match_dirty()
    """)
    from hiring_scraper.app.sheet_matching import backfill_keys
    backfill_keys(op.get_bind())
    op.execute('GRANT SELECT, INSERT, UPDATE, DELETE ON job_sheet_match_keys, job_sheet_match_dirty TO hiring_app')


def downgrade() -> None:
    op.execute('DROP TRIGGER jobs_sheet_match_dirty ON jobs')
    op.execute('DROP FUNCTION mark_job_sheet_match_dirty()')
    op.drop_table('job_sheet_match_dirty')
    op.drop_table('job_sheet_match_keys')
