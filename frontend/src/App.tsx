import { HealthStatus } from './HealthStatus'
import { OnboardingForm } from './OnboardingForm'
import { useWorkflow } from './useWorkflow'
import { WorkflowLookup } from './WorkflowLookup'
import { WorkflowSnapshot } from './WorkflowSnapshot'

export function App() {
  const { view, lookup, refresh, decide, beginOnboarding } = useWorkflow()

  return (
    <>
      <header className="site-header">
        <div className="container brand">
          <span className="brand-mark" aria-hidden="true">IF</span>
          IdentityFlow AI
        </div>
      </header>
      <main className="container dashboard">
        <h1>Customer onboarding dashboard</h1>
        <HealthStatus />
        <div className="onboarding-layout">
          <div className="dashboard-forms">
            <OnboardingForm beginOnboarding={beginOnboarding} />
            <WorkflowLookup onLookup={lookup} />
          </div>
          {view && <WorkflowSnapshot view={view} onRefresh={refresh} onDecision={decide} />}
        </div>
      </main>
    </>
  )
}
