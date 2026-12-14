"""Deduplicate job feeds that fetch the same page and prevent future duplicates."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from hiring_scraper.app.feed_deduplication import deduplicate_job_feeds

revision = "0061_deduplicate_job_feeds"
down_revision = "0060_manual_recovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    columns = {column["name"] for column in inspect(connection).get_columns("job_feeds")}
    if "canonical_feed_key" not in columns:
        op.add_column("job_feeds", sa.Column("canonical_feed_key", sa.String(length=64), nullable=True))
    with Session(bind=connection) as session:
        deduplicate_job_feeds(session)
        session.flush()
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_job_feeds_canonical_feed_key "
        "ON job_feeds (canonical_feed_key) "
        "WHERE canonical_feed_key IS NOT NULL AND status NOT IN ('source_replaced', 'duplicate')"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_job_feeds_canonical_feed_key")
    op.drop_column("job_feeds", "canonical_feed_key")
