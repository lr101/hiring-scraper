import AutoApplySettings from './AutoApplySettings'
import SiteHeader from './SiteHeader'

export default function AutoApplyPage() {
  return <div className="app-shell">
    <SiteHeader active="auto-apply" />
    <main id="main-content" className="content settings-page auto-apply-page">
      <AutoApplySettings />
    </main>
  </div>
}
