import StatusPopover from './StatusPopover'

type SiteHeaderProps = {
  active?: 'directory' | 'applications' | 'auto-apply' | 'profiles' | 'settings' | 'none'
}

type NavPage = 'applications' | 'directory' | 'auto-apply' | 'profiles' | 'settings'

function NavigationIcon({ page }: { page: NavPage }) {
  const paths: Record<NavPage, React.ReactNode> = {
    applications: <><path d="M4 20V5" /><path d="M5 6h13l-3 4 3 4H5" /><path d="M9 9h4" /></>,
    directory: <><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></>,
    'auto-apply': <><path d="M21 3 10 14" /><path d="m21 3-7 18-4-7-7-4 18-7Z" /></>,
    profiles: <><circle cx="12" cy="8" r="4" /><path d="M4 20c1.4-3.6 4.4-5.5 8-5.5s6.6 1.9 8 5.5" /></>,
    settings: <><path d="M12 8.5a3.5 3.5 0 1 0 0 7 3.5 3.5 0 0 0 0-7Z" /><path d="m19.4 15 .1.1 1.4 1.1-1.4 2.4-1.7-.7a8 8 0 0 1-1.6.9l-.3 1.8h-2.8l-.3-1.8a8 8 0 0 1-1.6-.9l-1.7.7-1.4-2.4 1.4-1.1a7 7 0 0 1 0-1.9l-1.4-1.1 1.4-2.4 1.7.7a8 8 0 0 1 1.6-.9l.3-1.8h2.8l.3 1.8a8 8 0 0 1 1.6.9l1.7-.7 1.4 2.4-1.4 1.1a7 7 0 0 1-.1 1.8Z" /></>,
  }
  return <svg className="navigation-icon" width="19" height="19" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{paths[page]}</svg>
}

const NAV_ITEMS: ReadonlyArray<{ page: NavPage; href: string; label: string; mobile: string }> = [
  { page: 'applications', href: '/', label: 'Journey', mobile: 'Journey' },
  { page: 'directory', href: '/discover', label: 'Explore', mobile: 'Explore' },
  { page: 'auto-apply', href: '/auto-apply', label: 'Auto-apply', mobile: 'Auto' },
  { page: 'profiles', href: '/profile', label: 'Profile', mobile: 'Profile' },
  { page: 'settings', href: '/settings', label: 'Settings', mobile: 'Settings' },
]

export default function SiteHeader({ active = 'none' }: SiteHeaderProps) {
  return <>
    <a className="skip-link" href="#main-content">Skip to main content</a>
    <header className="topbar">
      <a className="brand" href="/" aria-label="Radius Journey">
        <span className="brand-mark" aria-hidden="true">r.</span>
        <span className="brand-word">radius</span>
      </a>
      <nav className="primary-nav" aria-label="Main navigation">
        {NAV_ITEMS.map(item => <a key={item.page} href={item.href} aria-label={item.label}
          aria-current={active === item.page ? 'page' : undefined}
          className={active === item.page ? 'active' : ''}>
          <NavigationIcon page={item.page} />
          <span className="desktop-nav-label">{item.label}</span>
          <span className="mobile-nav-label">{item.mobile}</span>
        </a>)}
      </nav>
      <div className="topbar-end">
        <StatusPopover />
      </div>
    </header>
  </>
}
