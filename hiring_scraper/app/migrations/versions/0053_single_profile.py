"""Radius serves one person: allow at most one profile.

The unique index on a constant lets the table hold one row. Should a database
still hold several profiles, the upgrade stops instead of merging or deleting
any of them, so nobody's data is lost without a decision.
"""
from alembic import op


revision = '0053_single_profile'
down_revision = '0052_scrape_filter'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A DO block, so the guard also runs from `alembic upgrade --sql` output.
    op.execute("""
        DO $$
        DECLARE profiles bigint;
        BEGIN
            SELECT count(*) INTO profiles FROM user_profiles;
            IF profiles > 1 THEN
                RAISE EXCEPTION 'Radius now supports one profile, but this database holds % profiles. '
                    'Delete the profiles you no longer need, then run the migration again.', profiles;
            END IF;
        END $$
    """)
    op.execute('CREATE UNIQUE INDEX uq_user_profiles_single ON user_profiles ((true))')


def downgrade() -> None:
    op.execute('DROP INDEX IF EXISTS uq_user_profiles_single')
