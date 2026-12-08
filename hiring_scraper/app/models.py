"""Relational model for PostgreSQL/PostGIS (schema changes ship as Alembic migrations)."""
from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Date, DateTime, Float, ForeignKey, ForeignKeyConstraint, Index, Integer,
    LargeBinary,
    JSON, String, Text, UniqueConstraint, false, select, text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship
from pgvector.sqlalchemy import Vector


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    """Normalize timestamps to UTC, treating naive values as UTC."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    pass


class Company(Base):
    __tablename__ = "companies"
    __table_args__ = (
        UniqueConstraint("source", "source_id", name="uq_company_source_record"),
        Index("ix_companies_latitude_longitude", "latitude", "longitude"),
        # Discovery groups due companies by lower(domain); see database.RUNTIME_INDEXES.
        Index("ix_companies_lower_domain", text("lower(domain)")),
        Index("ix_companies_discovery_due", text("next_discovery_at ASC NULLS FIRST"),
              text("crawl_priority DESC"), "id", postgresql_include=["discovery_lease_until"],
              postgresql_where=text("website_url IS NOT NULL AND website_url <> '' AND crawl_paused IS false "
                                    "AND (category IS NULL OR category <> 'job_board_source')")),
        Index("ix_companies_homepage_resolution_due", "homepage_resolution_next_at", "id",
              postgresql_include=["homepage_resolution_attempts", "homepage_resolution_lease_until"],
              postgresql_where=text("website_url IS NULL AND homepage_source_tags IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    source_id: Mapped[str] = mapped_column(String(100), nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False, index=True)
    website_url: Mapped[str | None] = mapped_column(Text)
    domain: Mapped[str | None] = mapped_column(String(255), index=True)
    domain_match_method: Mapped[str | None] = mapped_column(String(60))
    domain_evidence_url: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str | None] = mapped_column(String(120), index=True)
    country_code: Mapped[str | None] = mapped_column(String(2), index=True)
    employee_count: Mapped[int | None] = mapped_column(Integer)
    size_evidence: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    crawl_priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text('0'), index=True)
    crawl_interval_days: Mapped[int | None] = mapped_column(Integer, default=7, server_default=text('7'))
    crawl_reason: Mapped[str | None] = mapped_column(Text)
    crawl_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text('false'))
    irrelevant_checks: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text('0'))
    ranking_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    homepage_source_tags: Mapped[dict | None] = mapped_column(JSON)
    homepage_resolution_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    homepage_resolution_next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    homepage_resolution_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    homepage_resolution_token: Mapped[str | None] = mapped_column(String(36))
    category: Mapped[str | None] = mapped_column(String(120))
    source_url: Mapped[str | None] = mapped_column(Text)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    location_precision: Mapped[str | None] = mapped_column(String(40))
    location_label: Mapped[str | None] = mapped_column(String(255))
    career_url: Mapped[str | None] = mapped_column(Text)
    career_url_manual: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    career_status: Mapped[str] = mapped_column(String(40), nullable=False, default="not_checked")
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_discovery_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    discovery_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    discovery_attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    discovery_error: Mapped[str | None] = mapped_column(Text)

    feeds: Mapped[list[JobFeed]] = relationship(back_populates="company", cascade="all, delete-orphan")
    discovery_runs: Mapped[list[DiscoveryRun]] = relationship(back_populates="company", cascade="all, delete-orphan")
    employer_jobs: Mapped[list["Job"]] = relationship(
        back_populates="employer_company", foreign_keys="Job.employer_company_id")


class DiscoveryRun(Base):
    __tablename__ = "discovery_runs"
    __table_args__ = (
        Index("ix_discovery_runs_finished_cleanup", "finished_at", "id",
              postgresql_where=text("status <> 'running' AND finished_at IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    pages_checked: Mapped[int | None] = mapped_column(Integer)
    jobs_found: Mapped[int | None] = mapped_column(Integer)
    evidence: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    error: Mapped[str | None] = mapped_column(Text)

    company: Mapped[Company] = relationship(back_populates="discovery_runs")


class ConfiguredLocation(Base):
    __tablename__ = "configured_locations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    city: Mapped[str | None] = mapped_column(String(120))
    search_scope: Mapped[str] = mapped_column(String(16), nullable=False, default="radius", server_default="radius")
    state: Mapped[str | None] = mapped_column(String(120))
    postcode: Mapped[str | None] = mapped_column(String(20))
    latitude: Mapped[float] = mapped_column(Float, nullable=False)
    longitude: Mapped[float] = mapped_column(Float, nullable=False)
    radius_km: Mapped[float] = mapped_column(Float, nullable=False, default=15)
    interval_days: Mapped[int] = mapped_column(Integer, nullable=False, default=7)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    discovery_jobs: Mapped[list[DiscoveryJob]] = relationship(back_populates="configured_location")


class DiscoveryJob(Base):
    __tablename__ = "discovery_jobs"
    __table_args__ = (
        Index(
            "uq_active_germany_inventory",
            "search_scope",
            unique=True,
            postgresql_where=text("search_scope = 'country' AND stage IN ('company_homepage_discovery', 'career_page_discovery') AND status IN ('scheduled', 'queued', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    configured_location_id: Mapped[int | None] = mapped_column(
        ForeignKey("configured_locations.id", ondelete="SET NULL"), index=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False, default="manual")
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    city: Mapped[str | None] = mapped_column(String(120))
    search_scope: Mapped[str] = mapped_column(String(16), nullable=False, default="radius", server_default="radius")
    state: Mapped[str | None] = mapped_column(String(120))
    postcode: Mapped[str | None] = mapped_column(String(20))
    latitude: Mapped[float] = mapped_column(Float, nullable=False)
    longitude: Mapped[float] = mapped_column(Float, nullable=False)
    radius_km: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    stage: Mapped[str] = mapped_column(String(40), nullable=False, default="career_page_discovery")
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    candidate_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    succeeded_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    jobs_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    companies_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    homepages_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    progress_message: Mapped[str | None] = mapped_column(String(500))
    progress_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    location_scan_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    location_scan_token: Mapped[str | None] = mapped_column(String(36))
    map_cursor: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    location_scan_attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text)

    configured_location: Mapped[ConfiguredLocation | None] = relationship(back_populates="discovery_jobs")
    companies: Mapped[list[DiscoveryJobCompany]] = relationship(back_populates="discovery_job",
                                                                 cascade="all, delete-orphan")


class DiscoveryJobCompany(Base):
    __tablename__ = "discovery_job_companies"
    __table_args__ = (
        UniqueConstraint("discovery_job_id", "company_id", name="uq_discovery_job_company"),
        Index("ix_discovery_job_companies_claim", "status", "discovery_job_id"),
        Index("ix_discovery_job_companies_active_company", "company_id",
              postgresql_where=text("status IN ('queued', 'running')")),
        Index("ix_discovery_job_companies_queued", "discovery_job_id", "id",
              postgresql_where=text("status = 'queued'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    discovery_job_id: Mapped[int] = mapped_column(
        ForeignKey("discovery_jobs.id", ondelete="CASCADE"), nullable=False)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False)
    discovery_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("discovery_runs.id", ondelete="SET NULL"), index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="queued", index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    jobs_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)

    discovery_job: Mapped[DiscoveryJob] = relationship(back_populates="companies")
    company: Mapped[Company] = relationship()
    discovery_run: Mapped[DiscoveryRun | None] = relationship()


class JobFeed(Base):
    __tablename__ = "job_feeds"
    __table_args__ = (UniqueConstraint("company_id", "provider", "feed_url", name="uq_job_feed_source"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(60), nullable=False)
    tenant: Mapped[str | None] = mapped_column(String(255))
    source_config: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    pending_search_scopes: Mapped[list] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'"))
    board_url: Mapped[str | None] = mapped_column(Text)
    feed_url: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    source_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    job_count: Mapped[int | None] = mapped_column(Integer)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    etag: Mapped[str | None] = mapped_column(String(500))
    last_modified: Mapped[str | None] = mapped_column(String(255))
    last_error: Mapped[str | None] = mapped_column(Text)

    company: Mapped[Company] = relationship(back_populates="feeds")
    jobs: Mapped[list[Job]] = relationship(back_populates="feed", cascade="all, delete-orphan")


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("feed_id", "external_id", name="uq_job_feed_external_id"),
        Index("ix_jobs_remote_active", "is_remote", "is_active"),
        # Analysis reuse looks up identical descriptions within a feed; hashing
        # keeps the index small and below btree's row-size limit.
        Index("ix_jobs_feed_description_md5", "feed_id", text("md5(description)"),
              postgresql_where=text("description IS NOT NULL")),
        Index("ix_jobs_active_id", "id", postgresql_where=text("is_active")),
        Index("ix_jobs_germany_candidate", "is_active", "id", postgresql_where=text("germany_candidate IS TRUE")),
        Index(
            "ix_jobs_location_states",
            "location_states",
            postgresql_using="gin",
            postgresql_with={"fastupdate": "off"},
        ),
        Index("ix_jobs_location_scope_version", "location_scope_version", "id"),
        Index(
            "ix_jobs_remote_candidate_active",
            "id",
            postgresql_where=text(
                "is_active IS TRUE AND (work_arrangement = 'remote' "
                "OR (is_remote IS TRUE AND work_arrangement IS NULL))"
            ),
        ),
        Index(
            "ix_jobs_closed_cleanup",
            "closed_at",
            "id",
            postgresql_where=text("is_active IS FALSE AND closed_at IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    feed_id: Mapped[int] = mapped_column(ForeignKey("job_feeds.id", ondelete="CASCADE"), nullable=False, index=True)
    employer_company_id: Mapped[int | None] = mapped_column(
        ForeignKey("companies.id", ondelete="SET NULL"), index=True)
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(1000), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    location_text: Mapped[str | None] = mapped_column(Text)
    germany_candidate: Mapped[bool | None] = mapped_column(Boolean, nullable=True, deferred=True)
    location_states: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True, deferred=True)
    location_scope_version: Mapped[str | None] = mapped_column(String(40), nullable=True, deferred=True)
    is_remote: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    work_arrangement: Mapped[str | None] = mapped_column(String(40))
    employment_type: Mapped[str | None] = mapped_column(String(120))
    schedule: Mapped[str | None] = mapped_column(String(120))
    department: Mapped[str | None] = mapped_column(String(255))
    seniority: Mapped[str | None] = mapped_column(String(120))
    date_posted: Mapped[str | None] = mapped_column(String(80))
    salary: Mapped[str | None] = mapped_column(String(500))
    raw_metadata: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    enrichment: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    missing_complete_scans: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, deferred=True)

    feed: Mapped[JobFeed] = relationship(back_populates="jobs")
    employer_company: Mapped[Company | None] = relationship(
        back_populates="employer_jobs", foreign_keys=[employer_company_id])
    locations: Mapped[list[JobLocation]] = relationship(back_populates="job", cascade="all, delete-orphan")
    applications: Mapped[list[JobApplication]] = relationship(back_populates="job", cascade="all, delete-orphan")
    vacancy_group: Mapped[JobVacancyGroup | None] = relationship(
        back_populates='job', foreign_keys='JobVacancyGroup.job_id',
        uselist=False, lazy='selectin', cascade='all, delete-orphan', passive_deletes=True)

    @property
    def vacancy_group_id(self) -> int | None:
        """Persisted canonical group for this source row, when indexed."""
        return self.vacancy_group.vacancy_group_id if self.vacancy_group is not None else None



class JobLocation(Base):
    __tablename__ = "job_locations"
    __table_args__ = (
        Index("ix_job_locations_job_id", "job_id"),
        Index("ix_job_locations_latitude_longitude", "latitude", "longitude"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False)
    label: Mapped[str] = mapped_column(String(500), nullable=False)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    precision: Mapped[str | None] = mapped_column(String(40))
    country_code: Mapped[str | None] = mapped_column(String(2))

    job: Mapped[Job] = relationship(back_populates="locations")


class JobLocationScopeDirty(Base):
    __tablename__ = "job_location_scope_dirty"

    # Independent marks let concurrent writers commit without contending for
    # the same row. There is no FK, so marking never locks the parent job.
    job_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    change_xid: Mapped[str] = mapped_column(Text, primary_key=True)


class LocationCache(Base):
    __tablename__ = "location_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    query_key: Mapped[str] = mapped_column(String(500), nullable=False, unique=True)
    results: Mapped[list[dict]] = mapped_column(JSON, nullable=False)
    cached_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class UserProfile(Base):
    __tablename__ = "user_profiles"
    # Radius serves one person: the unique index on a constant allows one row (0053).
    __table_args__ = (Index("uq_user_profiles_single", text("(true)"), unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    preferences: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    low_afd_vote_share_weight: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    match_index_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Bumped by every declared input change (source_changes); publishers compare it.
    source_version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    # Set when a presentation-only edit (threshold, unknown policy) arrives while the
    # index is still backfilling; the worker re-evaluates New rows when it completes.
    presentation_refresh_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    applications: Mapped[list[JobApplication]] = relationship(back_populates="profile", cascade="all, delete-orphan")
    deduplication_archive: Mapped[list[JobApplicationDeduplicationArchive]] = relationship(
        back_populates='profile', cascade='all, delete-orphan')
    cv: Mapped[ProfileCV | None] = relationship(
        back_populates="profile", cascade="all, delete-orphan", uselist=False, lazy="selectin")
    photo: Mapped[ProfilePhoto | None] = relationship(back_populates="profile", cascade="all, delete-orphan", uselist=False)

    @property
    def matching_preferences(self) -> dict:
        """Only matching inputs affect derived scores and their index version.

        Career narratives contribute content signals. Drafting instructions,
        translations and contact details do not rescan the job inventory.
        """
        matching_fields = {
            'skills', 'desired_roles', 'secondary_roles', 'work_styles',
            'employment_types', 'seniority_levels', 'experience_years',
            'languages', 'language_levels', 'excluded_terms', 'skill_evidence',
            'search_area', 'education', 'certifications', 'matching_defaults', 'duty_evidence',
        }
        preferences = {key: value for key, value in (self.preferences or {}).items()
                       if key in matching_fields}
        # Roles from the German (and English) profile tab name the same targets in the other
        # language: job titles are matched against both. Other translated text stays out.
        localized_roles = {
            language: roles for language, content in ((self.preferences or {}).get('localized_content') or {}).items()
            if isinstance(content, dict) and (roles := {
                field: content[field] for field in ('desired_roles', 'secondary_roles') if content.get(field)})
        }
        if localized_roles:
            preferences['localized_content'] = localized_roles
        from hiring_scraper.app.tex_cv import cv_language_fallback, cv_career_fallback
        cv_facts = cv_career_fallback(self.cv)
        if cv_facts:
            preferences['cv_career_facts'] = cv_facts
        levels = dict(preferences.get('language_levels') or {})
        cv_levels = cv_language_fallback(self.cv, levels)
        if cv_levels:
            preferences['language_levels'] = {**levels, **cv_levels}
        logistics = ((self.preferences or {}).get('application_details') or {}).get('preferences') or {}
        allowed_logistics = ('authorization_country', 'authorized_to_work', 'sponsorship_required',
                             'willing_to_relocate', 'willing_to_work_onsite')
        relevant_logistics = {key: logistics[key] for key in allowed_logistics
                              if key in logistics and logistics[key] not in ('', None)}
        if relevant_logistics:
            preferences['application_preferences'] = relevant_logistics
        from hiring_scraper.matching import profile_content_sources
        sources = profile_content_sources(self.preferences or {})
        if sources:
            preferences['content_sources'] = sources
        defaults = dict(preferences.get("matching_defaults") or {})
        defaults["low_afd_vote_share_weight"] = self.low_afd_vote_share_weight
        preferences["matching_defaults"] = defaults
        return preferences


class ProfileCV(Base):
    __tablename__ = "profile_cvs"

    profile_id: Mapped[int] = mapped_column(ForeignKey("user_profiles.id", ondelete="CASCADE"), primary_key=True)
    filename: Mapped[str] = mapped_column(String(200), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, deferred=True)
    variants: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict, server_default=text("'{}'"))
    extracted_text: Mapped[str] = mapped_column(Text, nullable=False, deferred=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    profile: Mapped[UserProfile] = relationship(back_populates="cv")


class ProfilePhoto(Base):
    __tablename__ = "profile_photos"

    profile_id: Mapped[int] = mapped_column(ForeignKey("user_profiles.id", ondelete="CASCADE"), primary_key=True)
    filename: Mapped[str] = mapped_column(String(200), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, deferred=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    profile: Mapped[UserProfile] = relationship(back_populates="photo")


class JobApplication(Base):
    __tablename__ = "job_applications"
    __table_args__ = (
        UniqueConstraint("profile_id", "job_id", name="uq_job_application_profile_job"),
        CheckConstraint("status IN ('new', 'open', 'in_gots_hand', 'not_interested', 'waiting_for_reply', 'automated_application', 'interview', 'rejected', 'accepted', 'closed')",
                        name="ck_job_application_status"),
        Index("ix_job_applications_profile_status", "profile_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("user_profiles.id", ondelete="CASCADE"), nullable=False)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="new")
    previous_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    auto_created: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    profile: Mapped[UserProfile] = relationship(back_populates="applications")
    job: Mapped[Job] = relationship(back_populates="applications")


class JobVacancyIdentity(Base):
    """Retained source identities connect copies even after Journey cleanup."""
    __tablename__ = 'job_vacancy_identities'

    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    vacancy_group_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), nullable=False, index=True)


class JobVacancyGroup(Base):
    """Job-to-group mapping kept separate from source rows to avoid lock cycles."""
    __tablename__ = 'job_vacancy_groups'

    job_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True)
    vacancy_group_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), nullable=False, index=True)
    job: Mapped[Job] = relationship(back_populates='vacancy_group', foreign_keys=[job_id])


class JobApplicationDeduplicationArchive(Base):
    """Original states removed by the historical Journey cleanup migration."""
    __tablename__ = 'job_application_deduplication_archive'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    original_application_id: Mapped[int] = mapped_column(Integer, nullable=False)
    profile_id: Mapped[int] = mapped_column(ForeignKey('user_profiles.id', ondelete='CASCADE'), nullable=False, index=True)
    job_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(24))
    auto_created: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    profile: Mapped[UserProfile] = relationship(back_populates='deduplication_archive')


class AppDataMigration(Base):
    """Completed data upgrades for stores that use additive schema startup."""
    __tablename__ = 'app_data_migrations'

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ApplicationMomentumEvent(Base):
    __tablename__ = "application_momentum_events"
    __table_args__ = (
        CheckConstraint("event_type IN ('applied', 'interview', 'accepted')",
                        name="ck_application_momentum_event_type"),
        CheckConstraint("source IN ('radius', 'sheet')", name="ck_application_momentum_source"),
        CheckConstraint("job_id IS NOT NULL OR sheet_row_key IS NOT NULL",
                        name="ck_application_momentum_target"),
        Index("ix_application_momentum_events_type_date", "event_type", "occurred_at"),
        Index("ix_application_momentum_events_job", "job_id"),
        Index("uq_application_momentum_sheet_row", "profile_id", "event_type", "sheet_row_key",
              unique=True, postgresql_where=text("sheet_row_key IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("user_profiles.id", ondelete="CASCADE"), nullable=False)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), nullable=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(24), nullable=False, default='radius', server_default=text("'radius'"))
    sheet_row_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    is_legacy: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))


class ProfileJobMatch(Base):
    """Derived, rebuildable profile/job match data, separate from user tracking state."""
    __tablename__ = "profile_job_matches"
    __table_args__ = (
        Index("ix_profile_job_matches_profile_score", "profile_id", "match_score", "job_id"),
        Index("ix_profile_job_matches_job_profile", "job_id", "profile_id"),
    )

    profile_id: Mapped[int] = mapped_column(
        ForeignKey("user_profiles.id", ondelete="CASCADE"), primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    match_score: Mapped[int] = mapped_column(Integer, nullable=False)
    match_tier: Mapped[str] = mapped_column(String(24), nullable=False)
    match_uncertain: Mapped[bool] = mapped_column(Boolean, nullable=False)
    explanation: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    score_version: Mapped[str | None] = mapped_column(String(80), nullable=True)
    match_input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, deferred=True)


class JobAnalysis(Base):
    """Local-LLM duties/requirements of one posting; rebuildable from the job source."""
    __tablename__ = 'job_analyses'

    job_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True)
    version: Mapped[str] = mapped_column(String(200), nullable=False)
    # Indexed for identical-text analysis reuse (see database.RUNTIME_INDEXES).
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # Identity of this output (version + payload); pair evidence is valid only for the same value.
    result_hash: Mapped[str] = mapped_column(String(64), nullable=False, default='')
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)  # ok | stale | failed
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(String(300))
    analysed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProfileEvidenceUnits(Base):
    """Citable CV lines of one profile with their local E5 vectors."""
    __tablename__ = 'profile_evidence_units'

    profile_id: Mapped[int] = mapped_column(ForeignKey('user_profiles.id', ondelete='CASCADE'), primary_key=True)
    version: Mapped[str] = mapped_column(String(200), nullable=False)
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    vectors: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, default=b'')
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class MatchEvidence(Base):
    """Reranker-checked duty/requirement evidence for one profile/job pair."""
    __tablename__ = 'match_evidence'

    profile_id: Mapped[int] = mapped_column(ForeignKey('user_profiles.id', ondelete='CASCADE'), primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True, index=True)
    version: Mapped[str] = mapped_column(String(200), nullable=False)
    # Inputs that produced this row (JobAnalysis.result_hash and the CV units hash); either
    # changing makes it stale (still shown until replaced).
    analysis_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    units_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class JobAnalysisQueue(Base):
    """Jobs waiting for (re)analysis by the local LLM; drained by the job analysis worker."""
    __tablename__ = 'job_analysis_queue'
    __table_args__ = (
        Index('ix_job_analysis_queue_priority', 'similarity', 'job_id',
              postgresql_where=text('priority IS TRUE')),
        Index('ix_job_analysis_queue_scored', 'profile_set_hash', 'similarity', 'job_id',
              postgresql_where=text('similarity IS NOT NULL')),
        Index('ix_job_analysis_queue_prerank', 'profile_set_hash', 'job_id'),
    )

    job_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    priority: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    similarity: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Plain E5 similarity before the title boost; orders the reserved exploration slots.
    raw_similarity: Mapped[float | None] = mapped_column(Float, nullable=True)
    profile_set_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class MatchEvidenceQueue(Base):
    """Profile/job pairs whose reranker evidence must be (re)computed."""
    __tablename__ = 'match_evidence_queue'

    profile_id: Mapped[int] = mapped_column(ForeignKey('user_profiles.id', ondelete='CASCADE'), primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True, index=True)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class MatchDirtyJob(Base):
    """Coalesced transactional invalidations; revision makes acknowledgements safe."""
    __tablename__ = "match_dirty_jobs"
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    revision: Mapped[str] = mapped_column(String(32), nullable=False)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)


class JobFilter(Base):
    """Postings the profile filter hides (scrape_filter); absent means not filtered.

    Kept beside ``jobs`` so stamping or re-checking a verdict never rewrites a wide
    job row. A filtered posting skips analysis, evidence and match rows unless the
    user acted on it.
    """
    __tablename__ = "job_filters"
    __table_args__ = (
        Index("ix_job_filters_recheck", "job_id", postgresql_where=text("spec_hash = ''")),
    )
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True)
    reason: Mapped[str] = mapped_column(String(24), nullable=False)
    # FilterSpec.hash the verdict was computed under; lets the sweep catch verdicts
    # an ingestion committed with profile inputs that changed meanwhile.
    spec_hash: Mapped[str] = mapped_column(String(16), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ScrapeFilterProgress(Base):
    """Keyset sweep that re-checks active postings after the filter inputs change."""
    __tablename__ = "scrape_filter_progress"
    key: Mapped[str] = mapped_column(String(16), primary_key=True)
    profiles_key: Mapped[str] = mapped_column(String(16), nullable=False)
    spec_hash: Mapped[str] = mapped_column(String(16), nullable=False)
    # Next page starts after this id; NULL when the sweep is complete.
    cursor: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # After a sweep completes, re-check verdicts stamped under an older spec until then.
    recheck_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ProfileMatchProgress(Base):
    """Restartable high-water scan; one committed inventory page per worker step."""
    __tablename__ = "profile_match_progress"
    profile_id: Mapped[int] = mapped_column(ForeignKey("user_profiles.id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[str] = mapped_column(String(40), nullable=False)
    cursor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    high_water: Mapped[int] = mapped_column(Integer, nullable=False)
    advanced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class JobSearchState(Base):
    """Append-only change marker; its generated ID is a cheap search generation."""
    __tablename__ = "job_search_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)


class JobSearchSnapshot(Base):
    """A materialized, ordered result set for one normalized search request."""
    __tablename__ = "job_search_snapshots"
    __table_args__ = (
        Index("ix_job_search_snapshots_criteria_created", "criteria_hash", "created_at"),
        Index("ix_job_search_snapshots_cleanup", "is_prewarmed", "created_at", "key"),
    )

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    criteria_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    is_prewarmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())


class JobSearchRefresh(Base):
    """Durable, debounced work queue for refreshing stale search snapshots."""
    __tablename__ = "job_search_snapshot_refreshes"
    __table_args__ = (
        Index("ix_job_search_snapshot_refresh_claim", "requested_at", "lease_until"),
    )

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    criteria: Mapped[dict] = mapped_column(JSON, nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    lease_token: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    prewarm: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # Consecutive failed refreshes; drives capped exponential retry backoff.
    # Added by database.ensure_runtime_schema, so a rollback image still starts.
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # A user search is waiting on this refresh; claimed before background prewarm.
    interactive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())


class SemanticSearchDocument(Base):
    """Current local-model vector for a searchable company or job record."""
    __tablename__ = "semantic_search_documents"
    __table_args__ = (
        Index("ix_semantic_search_documents_entity_revision", "entity_type", "model_revision"),
    )

    entity_type: Mapped[str] = mapped_column(String(16), primary_key=True)
    entity_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    model_revision: Mapped[str] = mapped_column(String(128), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(384), nullable=False)
    indexed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class SemanticSearchRefresh(Base):
    """Durable queue for asynchronous vector indexing and record updates."""
    __tablename__ = "semantic_search_refreshes"
    __table_args__ = (
        Index("ix_semantic_search_refresh_claim", "queued_at", "lease_until"),
    )

    entity_type: Mapped[str] = mapped_column(String(16), primary_key=True)
    entity_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    lease_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SemanticSearchIndexState(Base):
    """Tracks when the initial vector backfill is complete for one model/type."""
    __tablename__ = "semantic_search_index_state"

    entity_type: Mapped[str] = mapped_column(String(16), primary_key=True)
    model_revision: Mapped[str] = mapped_column(String(128), primary_key=True)
    backfill_complete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    # Highest id the backfill scan has passed, so a restart resumes there.
    # Added by database.ensure_runtime_schema (server default only), so a
    # rollback image still starts and inserts that omit it keep working.
    backfill_cursor: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))


class JobSearchResult(Base):
    """One scoped, canonical job in a materialized search candidate set."""
    __tablename__ = "job_search_results"
    __table_args__ = (
        Index("ix_job_search_results_snapshot_sort",
              "snapshot_key", "posted_rank", "discovered_rank", "job_id"),
    )

    snapshot_key: Mapped[str] = mapped_column(
        ForeignKey("job_search_snapshots.key", ondelete="CASCADE"), primary_key=True)
    job_id: Mapped[int] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), primary_key=True, index=True)
    scope: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    scope_uncertain: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    posted_rank: Mapped[float] = mapped_column(Float, nullable=False)
    discovered_rank: Mapped[float] = mapped_column(Float, nullable=False)
    title_sort: Mapped[str] = mapped_column(Text, nullable=False)
    company_sort: Mapped[str] = mapped_column(Text, nullable=False)
    remote_sort: Mapped[bool] = mapped_column(Boolean, nullable=False)


def _lock_job_source_rows(connection, job_ids) -> None:
    ordered_ids = sorted({int(job_id) for job_id in job_ids if job_id is not None})
    if not ordered_ids:
        return
    # NO KEY UPDATE serializes source writers and application tracking while
    # remaining compatible with the FK KEY SHARE locks used by match indexes.
    for start in range(0, len(ordered_ids), 500):
        connection.execute(select(Job.id).where(Job.id.in_(ordered_ids[start:start + 500]))
                            .order_by(Job.id).with_for_update(key_share=True)).all()


class ProfileIndexChanged(RuntimeError):
    """A publication's profile inputs changed, or are being edited; retry later."""


def hold_profiles(session: Session, profiles, *, wait: bool = True, exclusive: bool = False) -> dict[int, int]:
    """Hold profiles against input edits until commit; return ``{id: source_version}``.

    Editors bump ``source_version`` (see ``source_changes``), which locks the row
    only for their own short transaction. Publishers compute without profile
    locks, then call this after computing and before their derived writes, the
    same profile -> derived order editors use, so the two cannot deadlock.

    ``profiles`` is an iterable of ids, or ``{id: expected_version}`` captured
    when computation started: any difference (or a deleted profile) raises
    ``ProfileIndexChanged``. ``FOR SHARE`` lets publishers run side by side;
    ``exclusive`` (``FOR NO KEY UPDATE``) is for one that also writes the
    profile row. With ``wait=False`` an in-flight edit defers the publication
    instead of queueing behind it. Both modes let foreign-key inserts through.
    """
    expected = profiles if isinstance(profiles, dict) else None
    ids = sorted({int(profile_id) for profile_id in profiles})
    if not ids:
        return {}
    statement = (select(UserProfile.id, UserProfile.source_version).where(UserProfile.id.in_(ids))
                 .order_by(UserProfile.id)
                 .with_for_update(read=not exclusive, key_share=exclusive, nowait=not wait))
    if wait:
        versions = dict(session.execute(statement).all())
    else:
        from sqlalchemy.exc import OperationalError
        try:
            with session.begin_nested():
                versions = dict(session.execute(statement).all())
        except OperationalError as error:
            raise ProfileIndexChanged('Profile is being edited; publication deferred') from error
    if expected is not None and any(versions.get(profile_id) != version
                                    for profile_id, version in expected.items()):
        raise ProfileIndexChanged('Profile changed during matching')
    return versions


def hold_profile_rows(session: Session, profile_ids) -> None:
    """``FOR SHARE`` on profile rows without reading versions.

    For publishers that need no version check, including historical migrations
    that run before ``source_version`` exists.
    """
    ids = sorted({int(profile_id) for profile_id in profile_ids})
    if ids:
        session.execute(select(UserProfile.id).where(UserProfile.id.in_(ids)).order_by(UserProfile.id)
                        .with_for_update(read=True)).all()


def profile_source_versions(session: Session, profile_ids) -> dict[int, int]:
    """Read committed versions directly, bypassing the ORM identity map."""
    ids = sorted({int(profile_id) for profile_id in profile_ids})
    if not ids:
        return {}
    return dict(session.connection().execute(select(UserProfile.id, UserProfile.source_version)
                                             .where(UserProfile.id.in_(ids))).all())


def reserve_job_source_rows(session: Session, job_ids) -> None:
    """Reserve a known batch of job rows, in id order, before multi-flush ingestion.

    Source writers lock only job rows. Derived per-profile data is refreshed
    through the ``match_dirty_jobs`` queue, so ingestion never waits on, or
    holds, profile rows.
    """
    ids = sorted({int(job_id) for job_id in job_ids if job_id is not None})
    _lock_job_source_rows(session.connection(), ids)


class ScanRun(Base):
    __tablename__ = "scan_runs"
    __table_args__ = (
        Index("ix_scan_runs_finished_cleanup", "finished_at", "id",
              postgresql_where=text("status <> 'running' AND finished_at IS NOT NULL")),
        Index("ix_scan_runs_feed_http_id", "feed_id", "id",
              postgresql_where=text("status <> 'running' AND http_status IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    feed_id: Mapped[int] = mapped_column(ForeignKey("job_feeds.id", ondelete="CASCADE"), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    search_scope: Mapped[dict | None] = mapped_column(JSON)
    http_status: Mapped[int | None] = mapped_column(Integer)
    item_count: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


class LegacyApplicationPreparationTask(Base):
    """Preparation records kept for binary rollback to the old worker."""

    __tablename__ = 'application_preparation_tasks'

    profile_id: Mapped[int] = mapped_column(ForeignKey('user_profiles.id', ondelete='CASCADE'), primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True, index=True)
    record: Mapped[dict] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_token: Mapped[str | None] = mapped_column(String(32))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class ApplicationPreparationTask(Base):
    __tablename__ = 'application_document_preparation_tasks'
    __table_args__ = (
        Index('ix_app_prep_tasks_finished_cleanup', 'updated_at', 'profile_id', 'job_id',
              postgresql_where=text(
                  "state NOT IN ('running', 'cancelling') "
                  "AND NOT COALESCE(jsonb_typeof(record::jsonb->'held') = 'object' "
                  "AND record::jsonb->'held' <> '{}'::jsonb, false)"
              )),
    )

    profile_id: Mapped[int] = mapped_column(ForeignKey('user_profiles.id', ondelete='CASCADE'), primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True, index=True)
    record: Mapped[dict] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_token: Mapped[str | None] = mapped_column(String(32))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class ApplicationDocument(Base):
    """One saved version of a structured CV or letter for a (profile, job)."""
    __tablename__ = 'application_documents'
    __table_args__ = (
        CheckConstraint("kind IN ('cv', 'letter')", name='ck_application_documents_kind'),
        CheckConstraint('version > 0', name='ck_application_documents_version'),
        # Latest-version lookups read the PK backwards; this covers per-profile cleanup.
        Index('ix_application_documents_job', 'job_id'),
        Index('ix_application_documents_ai_created_at', 'created_at', 'profile_id', 'job_id', 'kind', 'version',
              postgresql_where=text("origin = 'ai'")),
    )

    profile_id: Mapped[int] = mapped_column(ForeignKey('user_profiles.id', ondelete='CASCADE'), primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey('jobs.id', ondelete='CASCADE'), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[str] = mapped_column(String(32), nullable=False,
                                           server_default=text("replace(gen_random_uuid()::text, '-', '')"))
    language: Mapped[str] = mapped_column(String(8), nullable=False)
    body: Mapped[dict] = mapped_column(JSONB, nullable=False)
    findings: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    stale_inputs: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    input_digest: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ApplicationDocumentRender(Base):
    """A verified PDF of one document version; removed with the version it renders."""
    __tablename__ = 'application_document_renders'
    __table_args__ = (
        ForeignKeyConstraint(
            ['profile_id', 'job_id', 'kind', 'version'],
            ['application_documents.profile_id', 'application_documents.job_id',
             'application_documents.kind', 'application_documents.version'],
            ondelete='CASCADE', name='fk_application_document_renders_document'),
        Index('ix_application_document_renders_created_at',
              'created_at', 'profile_id', 'job_id', 'kind', 'version', 'template'),
    )

    profile_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    template: Mapped[str] = mapped_column(String(40), primary_key=True)
    pdf: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, deferred=True)
    pages: Mapped[int] = mapped_column(Integer, nullable=False)
    checks: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ApplicationRenderTask(Base):
    """Render lane: PDF exports queue here so they never wait behind model inference.

    ``available_at`` is the next time the row may be claimed: the retry time
    while queued, the lease expiry while running, NULL once failed.
    """
    __tablename__ = 'application_render_tasks'
    __table_args__ = (
        ForeignKeyConstraint(
            ['profile_id', 'job_id', 'kind', 'version'],
            ['application_documents.profile_id', 'application_documents.job_id',
             'application_documents.kind', 'application_documents.version'],
            ondelete='CASCADE', name='fk_application_render_tasks_document'),
        Index('ix_application_render_tasks_available_at', 'available_at'),
        Index('ix_app_render_tasks_failed_cleanup', 'updated_at', 'profile_id', 'job_id', 'kind', 'version', 'template',
              postgresql_where=text("state = 'failed'")),
    )

    profile_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    template: Mapped[str] = mapped_column(String(40), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text('0'))
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(32))
    error_code: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class AutoApplySettings(Base):
    """Singleton configuration and sheet-import status for automatic applications."""
    __tablename__ = 'auto_apply_settings'
    __table_args__ = (
        CheckConstraint('id = 1', name='ck_auto_apply_settings_singleton'),
        CheckConstraint("mode IN ('dry_run', 'live')", name='ck_auto_apply_settings_mode'),
        CheckConstraint('min_score >= 0 AND min_score <= 100', name='ck_auto_apply_settings_min_score'),
        CheckConstraint('manual_score >= 0 AND manual_score <= 100 AND manual_score >= min_score',
                        name='ck_auto_apply_settings_manual_score'),
        CheckConstraint('daily_limit >= 1 AND daily_limit <= 100', name='ck_auto_apply_settings_daily_limit'),
        CheckConstraint('sheet_interval_minutes >= 5 AND sheet_interval_minutes <= 1440',
                        name='ck_auto_apply_settings_sheet_interval'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default='dry_run', server_default=text("'dry_run'"))
    min_score: Mapped[int] = mapped_column(Integer, nullable=False, default=60, server_default=text('60'))
    manual_score: Mapped[int] = mapped_column(Integer, nullable=False, default=85, server_default=text('85'))
    daily_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=5, server_default=text('5'))
    channels: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=lambda: ['email', 'form'],
        server_default=text("""'["email", "form"]'::jsonb"""),
    )
    sheet_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    sheet_imported_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    sheet_generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text('0'))
    sheet_interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default=text('30'))
    sheet_last_import_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sheet_last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sheet_last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sheet_row_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text('0'))
    planner_cursor_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    planner_cursor_job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Round 5 (1.2): the inbox has its own switch; IMAP env alone never starts polling.
    inbox_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # Round 5 (4.1): bumped when a save changes min_score, manual_score or channels.
    settings_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text('1'))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ExternalApplication(Base):
    """Manual applications imported from the applicant's Google Sheet (notes column never stored)."""
    __tablename__ = 'external_applications'
    __table_args__ = (
        CheckConstraint("status IN ('planned', 'applied', 'interview', 'rejected', 'accepted', 'closed')",
                        name='ck_external_applications_status'),
        Index('ix_external_applications_status', 'status'),
        Index('ix_external_applications_url_key', 'url_key'),
        Index('ix_external_applications_company_keys', 'company_keys', postgresql_using='gin'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    row_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    title_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    company: Mapped[str] = mapped_column(String(500), nullable=False)
    company_keys: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]"),
    )
    location: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    raw_status: Mapped[str | None] = mapped_column(String(120), nullable=True)
    event_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    link: Mapped[str | None] = mapped_column(Text, nullable=True)
    normalized_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    url_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    generation: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text('0'))
    matched_job_id: Mapped[int | None] = mapped_column(
        ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True, index=True,
    )
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class AutoApplication(Base):
    """Durable ledger of auto-apply runs; enforces never-apply-twice via partial unique index."""
    __tablename__ = 'auto_applications'
    __table_args__ = (
        CheckConstraint("channel IN ('email', 'form')", name='ck_auto_applications_channel'),
        CheckConstraint("mode IN ('dry_run', 'live')", name='ck_auto_applications_mode'),
        CheckConstraint(
            "state IN ('queued', 'preparing', 'ready', 'sending', 'sent', "
            "'dry_run_done', 'needs_manual', 'failed', 'skipped', 'uncertain')",
            name='ck_auto_applications_state',
        ),
        CheckConstraint('notify_attempts >= 0', name='ck_auto_applications_notify_attempts'),
        Index(
            'uq_auto_applications_live_vacancy',
            'profile_id', 'vacancy_key',
            unique=True,
            postgresql_where=text("mode = 'live' AND (state <> 'skipped' OR send_attempted)"),
        ),
        Index(
            'ix_auto_applications_active_work',
            'state', 'next_attempt_at', 'id',
            postgresql_where=text("state IN ('queued', 'preparing', 'ready', 'sending')"),
        ),
        Index('ix_auto_applications_profile_created', 'profile_id', text('created_at DESC'), text('id DESC')),
        Index(
            'ix_auto_applications_live_sent',
            'profile_id', 'sent_at',
            postgresql_where=text("mode = 'live' AND channel = 'email' AND send_attempted"),
        ),
        Index('ix_auto_applications_vacancy_mode', 'profile_id', 'vacancy_key', 'mode'),
        Index('ix_auto_applications_company_keys', 'company_keys', postgresql_using='gin'),
        Index(
            'ix_auto_applications_form_ready_notify',
            'notify_next_attempt_at', 'id',
            postgresql_where=text(
                "state = 'needs_manual' AND reason = 'form_ready' AND notified_at IS NULL AND notify_attempts < 5"
            ),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey('user_profiles.id', ondelete='CASCADE'), nullable=False)
    job_id: Mapped[int | None] = mapped_column(ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True, index=True)
    vacancy_key: Mapped[str] = mapped_column(String(128), nullable=False)
    company_keys: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]"),
    )
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text('0'))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_token: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)
    sending_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    send_attempted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    rearmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    planned_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    planned_content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    settings_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    documents: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    log: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notify_skipped: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    notify_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text('0'))
    notify_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notify_claim_token: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True)
    notify_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    job: Mapped[Job | None] = relationship()


class AutoApplySendReceipt(Base):
    """Profile-independent per-job send receipt so never-apply-twice survives profile replacement and group merges."""
    __tablename__ = 'auto_apply_send_receipts'
    __table_args__ = (
        CheckConstraint("channel IN ('email', 'form')", name='ck_auto_apply_send_receipts_channel'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    vacancy_key: Mapped[str] = mapped_column(String(128), nullable=False)
    company_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    first_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    claim_token: Mapped[str | None] = mapped_column(UUID(as_uuid=False), nullable=True, index=True)
    auto_application_id: Mapped[int | None] = mapped_column(
        ForeignKey('auto_applications.id', ondelete='SET NULL'), nullable=True, index=True,
    )


class AutoApplyNotification(Base):
    """Recorded Message-IDs of Radius's own form-ready digest notification emails."""
    __tablename__ = 'auto_apply_notifications'
    __table_args__ = (
        CheckConstraint('row_count >= 1', name='ck_auto_apply_notifications_row_count'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)


class AutoApplyNotifiedJob(Base):
    """Profile-independent per-job reminder reservation/notification marker across modes and group merges."""
    __tablename__ = 'auto_apply_notified_jobs'
    __table_args__ = (
        CheckConstraint("state IN ('reserved', 'notified')", name='ck_auto_apply_notified_jobs_state'),
    )

    job_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    claim_token: Mapped[str] = mapped_column(UUID(as_uuid=False), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class AutoApplyInboxState(Base):
    """Singleton IMAP polling cursor and connection status for the application inbox."""
    __tablename__ = 'auto_apply_inbox_state'
    __table_args__ = (
        CheckConstraint('id = 1', name='ck_auto_apply_inbox_state_singleton'),
        CheckConstraint('last_uid >= 0', name='ck_auto_apply_inbox_state_last_uid'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    # Round 28 (item 4): ``imap_account_id`` the cursor belongs to; another account starts a fresh cursor.
    account_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    folder: Mapped[str] = mapped_column(String(255), nullable=False, default='INBOX', server_default=text("'INBOX'"))
    uidvalidity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_uid: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text('0'))
    # Round 26: highest UID that existed when a generation change was detected; UIDs at or below it are
    # rescans (merge on the raw digest or review-only). Cleared once ``last_uid`` reaches it.
    rescan_boundary_uid: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Round 27: the SEARCH SINCE date of a pending rescan or initial scan, fixed when the scan starts and
    # reused by every retry; cleared with the boundary (or, without one, once the initial scan is done).
    rescan_since: Mapped[date | None] = mapped_column(Date, nullable=True)
    # Round 28 (item 2): the pending boundary is the first scan of this account (first-poll rules: no
    # merge, not review-only) rather than a generation change. Cleared with the boundary.
    initial_scan: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text('false'))
    last_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ApplicationEmail(Base):
    """Classified employer reply or bounce fetched read-only from the application mailbox."""
    __tablename__ = 'application_emails'
    __table_args__ = (
        CheckConstraint(
            "kind IN ('acknowledgement', 'rejection', 'interview', 'offer', 'request', "
            "'bounce', 'delivery_delay', 'unparseable', 'too_large', 'size_unknown', 'other')",
            name='ck_application_emails_kind',
        ),
        CheckConstraint(
            "model_status IS NULL OR model_status IN ('pending', 'confirmed', 'disagreed', 'unavailable')",
            name='ck_application_emails_model_status',
        ),
        CheckConstraint(
            'model_confidence IS NULL OR (model_confidence >= 0.0 AND model_confidence <= 1.0)',
            name='ck_application_emails_model_confidence',
        ),
        CheckConstraint('confidence >= 0.0 AND confidence <= 1.0', name='ck_application_emails_confidence'),
        CheckConstraint("resolved_by IN ('auto', 'user')", name='ck_application_emails_resolved_by'),
        CheckConstraint("match_strength IN ('strong', 'weak', 'user', 'none')", name='ck_application_emails_match_strength'),
        Index('ix_application_emails_message_id', 'message_id'),
        Index(
            'uq_application_emails_delivery',
            'account_id', 'folder', 'uidvalidity', 'uid',
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_where=text('folder IS NOT NULL AND uid IS NOT NULL'),
        ),
        Index(
            'ix_application_emails_model_pending',
            'model_next_attempt_at', 'id',
            postgresql_where=text("model_status = 'pending'"),
        ),
        Index(
            'ix_application_emails_raw_sha256',
            'raw_sha256',
            postgresql_where=text('raw_sha256 IS NOT NULL'),
        ),
        Index('ix_application_emails_received_at', text('received_at DESC'), text('id DESC')),
        Index('ix_application_emails_auto_application_id', 'auto_application_id'),
        Index('ix_application_emails_job_id', 'job_id'),
        Index('ix_application_emails_external_application_id', 'external_application_id'),
        Index(
            'ix_application_emails_active_kind',
            'kind', text('received_at DESC'), text('id DESC'),
            postgresql_where=text('ignored = false'),
        ),
        Index(
            'ix_application_emails_snippet_cleanup',
            'received_at', 'id',
            postgresql_where=text("snippet <> ''"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Round 28 (item 4): ``imap_account_id`` of the mailbox; part of the delivery key.
    account_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    folder: Mapped[str | None] = mapped_column(String(255), nullable=True)
    uidvalidity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    uid: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # SHA-256 of the complete raw message; NULL for a truncated, oversized or unread body.
    raw_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message_id: Mapped[str] = mapped_column(String(512), nullable=False)
    in_reply_to: Mapped[str | None] = mapped_column(String(512), nullable=True)
    references: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]"),
    )
    from_address: Mapped[str] = mapped_column(String(320), nullable=False)
    from_domain: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False, default='', server_default=text("''"))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    snippet: Mapped[str] = mapped_column(String(600), nullable=False, default='', server_default=text("''"))
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    match_strength: Mapped[str] = mapped_column(String(16), nullable=False, default='none', server_default=text("'none'"))
    needs_review_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    auto_application_id: Mapped[int | None] = mapped_column(
        ForeignKey('auto_applications.id', ondelete='SET NULL'), nullable=True,
    )
    job_id: Mapped[int | None] = mapped_column(
        ForeignKey('jobs.id', ondelete='SET NULL'), nullable=True,
    )
    external_application_id: Mapped[int | None] = mapped_column(
        ForeignKey('external_applications.id', ondelete='SET NULL'), nullable=True,
    )
    applied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    previous_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    effect_record: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    focus_suppressed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    ignored: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    resolved_by: Mapped[str] = mapped_column(String(16), nullable=False, default='auto', server_default=text("'auto'"))
    # Review round 4 A: the model check. Only its verdict is stored, never the prompt or the mail text.
    model_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    model_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text('0'))
    model_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    model_kind: Mapped[str | None] = mapped_column(String(24), nullable=True)
    model_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    evidence_quote: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Round 6 (7): the model returned a quote that failed validation; it was not stored.
    model_quote_invalid: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # Round 21 (item 3): closed no-effect reason recorded at ingest/rematch/retry so no-effect mails never act.
    no_effect_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # D3: the exact DSN tuple, kept to revalidate a bounce under the ledger lock.
    dsn_original_message_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    dsn_failed_recipients: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]"),
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    auto_application: Mapped[AutoApplication | None] = relationship()
    job: Mapped[Job | None] = relationship()
    external_application: Mapped[ExternalApplication | None] = relationship()


# Write paths declare their changes through source_changes; importing it installs
# the detector that reports undeclared changes for every Session.
from hiring_scraper.app import source_changes  # noqa: E402,F401
