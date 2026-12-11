import DetailPage from './DetailPage'
import FeedSourcesPage from './FeedSourcesPage'
import LocationsPage from './LocationsPage'
import ProfilesPage from './ProfilesPage'
import ApplicationsPage from './ApplicationsPage'
import AutoApplyPage from './AutoApplyPage'
import SettingsPage from './SettingsPage'
import ApplicationPreparationPage from './ApplicationPreparationPage'
import DirectoryPage from './DirectoryPage'
import SiteHeader from './SiteHeader'

function NotFoundPage() {
  return <div className="app-shell">
    <SiteHeader active="none" />
    <main id="main-content" className="content">
      <section className="empty-state not-found-panel">
        <h1>Page not found</h1>
        <p>The page you requested doesn’t exist or may have moved.</p>
        <div className="not-found-actions">
          <a className="primary-button" href="/">Open Journey</a>
          <a className="page-link" href="/discover">Browse Discover</a>
        </div>
      </section>
    </main>
  </div>
}

function App() {
  const path = window.location.pathname
  if (/^\/profile(?:\/(?:new|\d+\/edit))?\/?$/.test(path)) return <ProfilesPage />
  if (path === '/applications' || path === '/applications/') return <ApplicationsPage />
  if (path === '/auto-apply' || path === '/auto-apply/') return <AutoApplyPage />
  if (path === '/discover' || path === '/discover/') return <DirectoryPage />
  if (path === '/settings' || path === '/settings/') return <SettingsPage />
  if (path === '/locations' || path === '/locations/') return <LocationsPage />
  if (path === '/feeds' || path === '/feeds/') return <FeedSourcesPage />
  const applicationPreparationMatch = path.match(/^\/jobs\/(\d+)\/apply\/?$/)
  if (applicationPreparationMatch) return <ApplicationPreparationPage jobId={Number(applicationPreparationMatch[1])} />
  const companyMatch = path.match(/^\/companies\/(\d+)\/?$/)
  if (companyMatch) return <DetailPage kind="company" id={Number(companyMatch[1])} />
  const jobMatch = path.match(/^\/jobs\/(\d+)\/?$/)
  if (jobMatch) return <DetailPage kind="job" id={Number(jobMatch[1])} />
  if (path === '/' || path === '') return <ApplicationsPage />
  return <NotFoundPage />
}

export default App
