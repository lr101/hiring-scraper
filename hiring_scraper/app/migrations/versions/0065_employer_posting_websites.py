"""Queue hiring employers without a website so their postings can identify it."""
from alembic import op
import sqlalchemy as sa


revision = '0065_employer_posting_websites'
down_revision = '0064_auto_apply_daily_cap'
branch_labels = None
depends_on = None

INDEX = 'ix_companies_posting_homepage_due'
ID_WINDOW = 5000
SPREAD_SECONDS = 14 * 86400

_QUEUE_WINDOW = """
UPDATE companies AS c
   SET posting_evidence_at = now(),
       homepage_resolution_next_at = COALESCE(
           c.homepage_resolution_next_at,
           now() + (c.id::bigint * 7919 % :spread) * interval '1 second')
 WHERE c.id > :first AND c.id <= :last
   AND c.source = 'job_feed_employer'
   AND c.website_url IS NULL
   AND c.posting_evidence_at IS NULL
   AND EXISTS (
       SELECT 1 FROM jobs AS j
        WHERE j.employer_company_id = c.id AND j.is_active
          AND j.raw_metadata ->> 'employer_type' IS DISTINCT FROM 'agency')
"""


def upgrade() -> None:
    op.execute('ALTER TABLE companies ADD COLUMN IF NOT EXISTS posting_evidence_at TIMESTAMPTZ')
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        valid = bind.execute(sa.text(
            'SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)'), {'name': INDEX}).scalar()
        if valid is False:
            op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {INDEX}')
        op.execute(
            f'CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX} '
            'ON companies (homepage_resolution_next_at, id) '
            'INCLUDE (homepage_resolution_attempts, homepage_resolution_lease_until) '
            'WHERE website_url IS NULL AND posting_evidence_at IS NOT NULL')
        last_id = bind.execute(sa.text('SELECT COALESCE(max(id), 0) FROM companies')).scalar_one()
        for first in range(0, last_id, ID_WINDOW):
            bind.execute(sa.text(_QUEUE_WINDOW), {
                'first': first, 'last': first + ID_WINDOW, 'spread': SPREAD_SECONDS})


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f'DROP INDEX CONCURRENTLY IF EXISTS {INDEX}')
    op.drop_column('companies', 'posting_evidence_at')
