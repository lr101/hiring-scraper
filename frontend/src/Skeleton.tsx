import type { CSSProperties, ReactNode } from 'react'

type SkeletonProps = {
  className?: string
  style?: CSSProperties
}

export function SkeletonLine({ width = '100%', height = 14, className = '' }: {
  width?: string | number
  height?: number
  className?: string
}) {
  return <span
    className={`skeleton skeleton-line ${className}`.trim()}
    style={{ width, height }}
    aria-hidden="true"
  />
}

export function SkeletonBlock({ width = '100%', height = 40, radius = 10, className = '' }: {
  width?: string | number
  height?: number | string
  radius?: number
  className?: string
}) {
  return <span
    className={`skeleton skeleton-block ${className}`.trim()}
    style={{ width, height, borderRadius: radius }}
    aria-hidden="true"
  />
}

export function SkeletonPill({ width = 72, height = 24, className = '' }: {
  width?: number | string
  height?: number
  className?: string
}) {
  return <span
    className={`skeleton skeleton-pill ${className}`.trim()}
    style={{ width, height }}
    aria-hidden="true"
  />
}

export function SkeletonRegion({ label, className = '', children }: {
  label: string
  className?: string
  children: ReactNode
}) {
  return <div className={`loading-state skeleton-region ${className}`.trim()} aria-busy="true">
    <span className="visually-hidden">{label}</span>
    {children}
  </div>
}

export function JobCardSkeleton({ className = '' }: SkeletonProps) {
  return <article className={`skeleton-card skeleton-job-card ${className}`.trim()} aria-hidden="true">
    <div className="skeleton-row skeleton-row-between">
      <div className="skeleton-stack" style={{ flex: 1 }}>
        <SkeletonLine width="52%" height={18} />
        <SkeletonLine width="32%" height={13} />
      </div>
      <div className="skeleton-row">
        <SkeletonPill width={64} height={24} />
        <SkeletonPill width={78} height={24} />
      </div>
    </div>
    <div className="skeleton-row" style={{ gap: 28 }}>
      <div className="skeleton-stack" style={{ gap: 4 }}>
        <SkeletonLine width={74} height={10} />
        <SkeletonLine width={128} height={13} />
      </div>
      <div className="skeleton-stack" style={{ gap: 4 }}>
        <SkeletonLine width={74} height={10} />
        <SkeletonLine width={88} height={13} />
      </div>
    </div>
    <div className="skeleton-row">
      <SkeletonPill width={132} height={24} />
      <SkeletonPill width={70} height={24} />
      <SkeletonPill width={62} height={24} />
      <SkeletonPill width={96} height={24} />
    </div>
    <SkeletonLine width="74%" height={13} />
    <SkeletonLine width="46%" height={13} />
    <div className="skeleton-row">
      <SkeletonLine width={64} height={11} />
      <SkeletonBlock width={118} height={34} radius={8} />
      <SkeletonBlock width={112} height={34} radius={8} />
      <SkeletonBlock width={86} height={34} radius={8} />
    </div>
    <div className="skeleton-row skeleton-card-footer">
      <SkeletonBlock width={138} height={36} radius={8} />
      <SkeletonBlock width={112} height={36} radius={8} />
    </div>
  </article>
}

export function JobCardSkeletonList({ count = 3, label = 'Loading roles…' }: { count?: number; label?: string }) {
  return <SkeletonRegion label={label} className="skeleton-job-list">
    {Array.from({ length: count }, (_, index) => <JobCardSkeleton key={index} />)}
  </SkeletonRegion>
}

export function CompanyRowsSkeleton({ count = 5, label = 'Loading companies…' }: { count?: number; label?: string }) {
  return <SkeletonRegion label={label} className="skeleton-table-list">
    {Array.from({ length: count }, (_, index) => <div className="skeleton-table-row" key={index} aria-hidden="true">
      <div className="skeleton-row" style={{ flex: 1.5 }}>
        <SkeletonBlock width={36} height={36} radius={9} />
        <div className="skeleton-stack" style={{ flex: 1 }}>
          <SkeletonLine width="64%" height={14} />
          <SkeletonLine width="42%" height={11} />
        </div>
      </div>
      <div className="skeleton-stack" style={{ flex: 1 }}>
        <SkeletonLine width="72%" height={13} />
        <SkeletonLine width="56%" height={11} />
      </div>
      <div className="skeleton-stack" style={{ flex: 1, gap: 6 }}>
        <SkeletonPill width={116} height={24} />
        <SkeletonLine width={74} height={11} />
      </div>
      <SkeletonLine width={56} height={13} />
    </div>)}
  </SkeletonRegion>
}

export function MetricCardsSkeleton({ count = 4 }: { count?: number }) {
  return <section className="metrics-grid" aria-busy="true" aria-label="Loading search overview">
    {Array.from({ length: count }, (_, index) => <article className="metric-card skeleton-metric-card" key={index} aria-hidden="true">
      <div className="skeleton-row skeleton-row-between">
        <SkeletonLine width={112} height={12} />
        <SkeletonBlock width={34} height={34} radius={9} />
      </div>
      <SkeletonLine width={78} height={28} />
      <SkeletonLine width="72%" height={12} />
    </article>)}
  </section>
}

export function JourneyPageSkeleton() {
  return <SkeletonRegion label="Loading application journey…" className="skeleton-page-stack">
    <section className="journey-focus skeleton-card skeleton-focus-accent" aria-hidden="true">
      <div className="skeleton-row skeleton-row-between">
        <SkeletonLine width={120} height={18} />
        <SkeletonPill width={44} height={14} />
      </div>
      <SkeletonLine width={190} height={13} />
      <SkeletonBlock height={50} radius={10} />
      <SkeletonBlock height={50} radius={10} />
    </section>
    <section className="journey-momentum-panel" aria-hidden="true">
      <div className="skeleton-card" style={{ border: 0, borderRadius: 0 }}>
        <div className="skeleton-grid-2">
          <div className="skeleton-stack">
            <div className="skeleton-row skeleton-row-between">
              <SkeletonLine width={88} height={14} />
              <SkeletonLine width={44} height={18} />
            </div>
            <SkeletonBlock height={6} radius={999} />
            <SkeletonLine width={110} height={12} />
          </div>
          <div className="skeleton-stack">
            <div className="skeleton-row skeleton-row-between">
              <SkeletonLine width={116} height={14} />
              <SkeletonLine width={56} height={18} />
            </div>
            <SkeletonLine width={132} height={12} />
          </div>
        </div>
      </div>
      <div className="journey-rewards-disclosure">
        <div className="skeleton-row skeleton-row-between">
          <SkeletonLine width={110} height={14} />
          <SkeletonLine width={186} height={12} />
        </div>
      </div>
    </section>
    <section className="skeleton-card skeleton-quest-card" aria-hidden="true">
      <div className="skeleton-row skeleton-row-between">
        <SkeletonLine width={180} height={22} />
        <SkeletonBlock width={164} height={36} radius={10} />
      </div>
      <div className="skeleton-quest-grid">
        <SkeletonBlock height={94} radius={12} />
        <div className="skeleton-stack"><SkeletonBlock height={94} radius={12} /><SkeletonBlock height={94} radius={12} /></div>
        <div className="skeleton-stack"><SkeletonBlock height={94} radius={12} /><SkeletonBlock height={94} radius={12} /></div>
        <SkeletonBlock height={94} radius={12} />
        <SkeletonBlock height={94} radius={12} />
      </div>
      <div className="skeleton-row skeleton-row-between" style={{ paddingTop: 8 }}>
        <SkeletonBlock width={116} height={34} radius={8} />
        <SkeletonBlock width={94} height={34} radius={8} />
      </div>
    </section>
    <section className="skeleton-card" style={{ gap: 14 }} aria-hidden="true">
      <div className="skeleton-row skeleton-row-between">
        <SkeletonLine width={96} height={20} />
        <div className="skeleton-row">
          <SkeletonLine width={58} height={14} />
          <SkeletonBlock width={130} height={30} radius={8} />
        </div>
      </div>
      <JobCardSkeleton />
      <JobCardSkeleton />
    </section>
  </SkeletonRegion>
}

export function SettingsTileSkeleton({ title, titleId, statusText, subtitleText, rows = 2, showLegend = false }: {
  title: string
  titleId?: string
  statusText?: string
  subtitleText?: string
  rows?: number
  showLegend?: boolean
}) {
  return <section className="usage-tile skeleton-settings-tile" aria-labelledby={titleId} aria-busy="true">
    <div className="usage-tile-head">
      <h2 id={titleId}>{title}</h2>
      <span>{statusText ?? 'Checking…'}</span>
    </div>
    {subtitleText && <span className="visually-hidden">{subtitleText}</span>}
    <div className="skeleton-meter-list" aria-hidden="true">
      {Array.from({ length: rows }, (_, index) => <div className="skeleton-meter-row" key={index}>
        <div className="skeleton-row skeleton-row-between">
          <SkeletonLine width={index === 0 ? 104 : 92} height={12} />
          <SkeletonLine width={136} height={12} />
        </div>
        <SkeletonBlock height={9} radius={999} />
        <SkeletonLine width={index === 0 ? '68%' : '54%'} height={11} />
      </div>)}
      {showLegend && <div className="skeleton-row" style={{ marginTop: 4 }}>
        <SkeletonLine width={44} height={11} />
        <SkeletonLine width={54} height={11} />
        <SkeletonLine width={76} height={11} />
      </div>}
    </div>
  </section>
}

export function ProfileCardsSkeleton({ count = 2 }: { count?: number }) {
  return <SkeletonRegion label="Loading profiles…" className="profile-overview-grid skeleton-profile-grid">
    {Array.from({ length: count }, (_, index) => <article className="saved-profile skeleton-card" key={index} aria-hidden="true">
      <div className="skeleton-row">
        <SkeletonBlock width={44} height={44} radius={10} />
        <div className="skeleton-stack" style={{ flex: 1 }}>
          <SkeletonLine width="58%" height={17} />
          <SkeletonLine width="88%" height={12} />
        </div>
      </div>
      <div className="skeleton-row">
        <SkeletonPill width={96} height={24} />
        <SkeletonPill width={84} height={24} />
        <SkeletonPill width={104} height={24} />
      </div>
      <SkeletonLine width="54%" height={13} />
      <SkeletonBlock height={44} radius={8} />
      <div className="skeleton-row skeleton-card-footer">
        <SkeletonBlock width={94} height={36} radius={8} />
        <SkeletonBlock width={86} height={36} radius={8} />
        <SkeletonBlock width={72} height={36} radius={8} />
      </div>
    </article>)}
  </SkeletonRegion>
}

export function ProfileEditorSkeleton() {
  return <SkeletonRegion label="Loading profile…" className="profile-workspace skeleton-profile-workspace">
    <aside className="profile-setup-sidebar" aria-hidden="true">
      <div className="skeleton-profile-steps">
        {Array.from({ length: 5 }, (_, index) => <SkeletonBlock key={index} height={64} radius={10} />)}
      </div>
    </aside>
    <div className="detail-panel profile-guided-form skeleton-card" aria-hidden="true">
      <div className="skeleton-row skeleton-row-between" style={{ paddingBottom: 18 }}>
        <div className="skeleton-stack" style={{ flex: 1 }}>
          <SkeletonLine width={140} height={14} />
          <SkeletonLine width="64%" height={12} />
        </div>
        <SkeletonBlock width={144} height={36} radius={8} />
      </div>
      <div className="skeleton-stack" style={{ gap: 18 }}>
        <SkeletonLine width={82} height={12} />
        <SkeletonLine width="46%" height={26} />
        <SkeletonLine width="72%" height={14} />
        <SkeletonBlock height={44} radius={8} />
        <SkeletonBlock height={44} radius={8} />
        <SkeletonBlock height={116} radius={10} />
      </div>
      <div className="skeleton-row skeleton-row-between skeleton-card-footer" style={{ marginTop: 12 }}>
        <SkeletonLine width={104} height={12} />
        <div className="skeleton-row">
          <SkeletonBlock width={98} height={38} radius={8} />
          <SkeletonBlock width={96} height={38} radius={8} />
        </div>
      </div>
    </div>
  </SkeletonRegion>
}

export function LocationCardsSkeleton({ count = 2 }: { count?: number }) {
  return <SkeletonRegion label="Loading saved locations…" className="configured-locations-grid skeleton-locations-grid">
    {Array.from({ length: count }, (_, index) => <article className="configured-location-card skeleton-card" key={index} aria-hidden="true">
      <div className="skeleton-row skeleton-row-between">
        <SkeletonBlock width={32} height={32} radius={8} />
        <SkeletonPill width={68} height={22} />
      </div>
      <SkeletonLine width="52%" height={20} />
      <SkeletonLine width="42%" height={13} />
      <div className="skeleton-row">
        <SkeletonPill width={84} height={22} />
        <SkeletonPill width={92} height={22} />
      </div>
      <SkeletonLine width="64%" height={13} />
      <div className="skeleton-row skeleton-card-footer">
        <SkeletonBlock width={104} height={34} radius={8} />
        <SkeletonBlock width={92} height={34} radius={8} />
      </div>
    </article>)}
  </SkeletonRegion>
}

export function FeedRowsSkeleton({ count = 3 }: { count?: number }) {
  return <SkeletonRegion label="Loading job feeds…" className="managed-feed-list">
    {Array.from({ length: count }, (_, index) => <article className="managed-feed-row" key={index} aria-hidden="true">
      <div className="managed-feed-summary">
        <div className="managed-feed-info skeleton-stack" style={{ gap: 8 }}>
          <div className="skeleton-row">
            <SkeletonLine width={180} height={17} />
            <SkeletonPill width={88} height={22} />
          </div>
          <SkeletonLine width="58%" height={13} />
        </div>
        <div className="managed-feed-actions">
          <SkeletonBlock width={82} height={34} radius={8} />
          <SkeletonBlock width={62} height={34} radius={8} />
          <SkeletonBlock width={54} height={34} radius={8} />
        </div>
      </div>
    </article>)}
  </SkeletonRegion>
}

export function DetailPageSkeleton({ kind }: { kind: 'company' | 'job' }) {
  if (kind === 'company') {
    return <SkeletonRegion label="Loading company details…" className="skeleton-page-stack">
      <section className="detail-hero skeleton-card" aria-hidden="true">
        <SkeletonLine width={140} height={12} />
        <SkeletonLine width="44%" height={34} />
        <SkeletonLine width="56%" height={15} />
        <div className="skeleton-row" style={{ marginTop: 8 }}>
          <SkeletonBlock width={132} height={40} radius={8} />
          <SkeletonBlock width={136} height={40} radius={8} />
          <SkeletonLine width={96} height={14} />
        </div>
      </section>
      <section className="detail-layout" aria-hidden="true">
        <article className="detail-panel skeleton-card">
          <SkeletonLine width={82} height={12} />
          <SkeletonLine width={92} height={24} />
          <SkeletonBlock height={116} radius={10} />
        </article>
        <article className="detail-panel skeleton-card">
          <SkeletonLine width={132} height={12} />
          <SkeletonLine width={180} height={24} />
          <div className="skeleton-grid-2">
            <SkeletonBlock height={56} radius={8} />
            <SkeletonBlock height={56} radius={8} />
            <SkeletonBlock height={56} radius={8} />
            <SkeletonBlock height={56} radius={8} />
            <SkeletonBlock height={56} radius={8} />
            <SkeletonBlock height={56} radius={8} />
          </div>
          <SkeletonBlock height={66} radius={10} />
        </article>
      </section>
    </SkeletonRegion>
  }
  return <SkeletonRegion label="Loading job details…" className="skeleton-page-stack">
    <article className="job-page" aria-hidden="true">
      <header className="job-page-header skeleton-job-header">
        <div className="job-page-title skeleton-stack" style={{ gap: 14 }}>
          <SkeletonLine width="74%" height={34} />
          <SkeletonLine width="48%" height={16} />
          <div className="skeleton-row" style={{ marginTop: 10 }}>
            <SkeletonBlock width={150} height={44} radius={8} />
            <SkeletonBlock width={132} height={44} radius={8} />
          </div>
        </div>
        <aside className="job-fit skeleton-stack" style={{ gap: 12 }}>
          <div className="skeleton-row">
            <SkeletonBlock width={72} height={42} radius={8} />
            <div className="skeleton-stack" style={{ flex: 1 }}>
              <SkeletonLine width="76%" height={16} />
              <SkeletonLine width="58%" height={13} />
            </div>
          </div>
          <SkeletonLine width="100%" height={10} />
          <SkeletonLine width="100%" height={10} />
          <SkeletonLine width="100%" height={10} />
          <SkeletonLine width="82%" height={13} />
          <div className="skeleton-row">
            <SkeletonLine width={104} height={13} />
            <SkeletonLine width={128} height={13} />
          </div>
        </aside>
      </header>
      <div className="job-facts skeleton-facts-grid">
        {Array.from({ length: 8 }, (_, index) => <div className="job-fact skeleton-stack" key={index} style={{ gap: 6 }}>
          <SkeletonLine width={68} height={11} />
          <SkeletonLine width="78%" height={16} />
        </div>)}
      </div>
      <div className="job-page-body">
        <div className="job-page-main skeleton-stack" style={{ gap: 14 }}>
          <SkeletonLine width={160} height={20} />
          <SkeletonLine width="96%" height={14} />
          <SkeletonLine width="92%" height={14} />
          <SkeletonLine width="84%" height={14} />
          <SkeletonLine width="90%" height={14} />
          <SkeletonLine width="76%" height={14} />
        </div>
        <aside className="job-page-aside">
          <div className="application-stage-actions skeleton-stack" style={{ gap: 10 }}>
            <SkeletonLine width={74} height={12} />
            <SkeletonLine width={104} height={22} />
            <SkeletonBlock height={44} radius={8} />
            <SkeletonBlock height={44} radius={8} />
            <SkeletonBlock height={44} radius={8} />
          </div>
        </aside>
      </div>
    </article>
  </SkeletonRegion>
}

export function ApplyPrepSkeleton() {
  return <SkeletonRegion label="Loading application workspace…" className="skeleton-page-stack">
    <div className="skeleton-stack" style={{ gap: 8 }}>
      <SkeletonLine width="46%" height={30} />
      <SkeletonLine width="28%" height={15} />
    </div>
    <section className="application-finish-card preparation-summary-card skeleton-card" aria-hidden="true">
      <div className="skeleton-row skeleton-row-between">
        <div className="skeleton-row">
          <SkeletonLine width={168} height={18} />
          <SkeletonPill width={128} height={24} />
          <SkeletonPill width={116} height={22} />
        </div>
        <SkeletonLine width={132} height={14} />
      </div>
    </section>
    <section className="application-finish-card skeleton-card" aria-hidden="true">
      <div className="skeleton-row skeleton-row-between">
        <div className="skeleton-row">
          <SkeletonBlock width={68} height={36} radius={8} />
          <SkeletonBlock width={108} height={36} radius={8} />
        </div>
        <div className="skeleton-row">
          <SkeletonBlock width={116} height={34} radius={8} />
          <SkeletonBlock width={112} height={34} radius={8} />
        </div>
      </div>
      <SkeletonBlock height={42} radius={8} />
      <SkeletonBlock height={380} radius={10} />
    </section>
  </SkeletonRegion>
}
