import type { OnboardingResponse, WorkflowStatus } from './api'
import type { WorkflowView } from './useWorkflow'
import { WorkflowDocument } from './WorkflowDocument'

const statusLabels: Record<WorkflowStatus, string> = {
  pending: 'Pending',
  in_progress: 'In progress',
  awaiting_approval: 'Awaiting approval',
  completed: 'Completed',
  rejected: 'Rejected',
  failed: 'Failed',
  outcome_unknown: 'Outcome unknown',
}

const approvalThreshold = 70 // backend/workflows/services.py

type StageStatus =
  | 'Completed'
  | 'Skipped'
  | 'Awaiting approval'
  | 'Rejected'
  | 'Denied'
  | 'Not reached'
  | 'Not confirmed'
  | 'Unknown'

function inferStages(snapshot: OnboardingResponse): [string, StageStatus][] {
  const { status, identity_verified, risk_score, document } = snapshot
  const completed = status === 'completed'
  const awaitingApproval = status === 'awaiting_approval'
  const identityRejected = status === 'rejected' && identity_verified === false
  const approvalDenied = status === 'rejected' && identity_verified === true
  const unconfirmed = status === 'outcome_unknown' ? 'Unknown' : 'Not confirmed'
  const downstream = identityRejected || approvalDenied
    ? 'Skipped'
    : awaitingApproval ? 'Not reached' : unconfirmed

  let approval: StageStatus = unconfirmed
  if (identityRejected || (risk_score !== null && risk_score < approvalThreshold)) {
    approval = 'Skipped'
  } else if (approvalDenied) {
    approval = 'Denied'
  } else if (awaitingApproval) {
    approval = 'Awaiting approval'
  } else if (completed && risk_score !== null) {
    approval = 'Completed'
  }

  return [
    ['Identity verification', identity_verified === true ? 'Completed' : identityRejected ? 'Rejected' : unconfirmed],
    ['Risk assessment', risk_score !== null ? 'Completed' : identityRejected ? 'Skipped' : unconfirmed],
    ['Human approval', approval],
    ['Document generation', document !== null ? 'Completed' : downstream],
    ['Customer ingestion', completed ? 'Completed' : downstream],
  ]
}

interface WorkflowSnapshotProps {
  view: WorkflowView
  onRefresh: () => void
  onDecision: (approved: boolean) => void
}

const activityLabels = {
  idle: '',
  loading: 'Retrieving workflow…',
  deciding: 'Submitting approval decision…',
  reconciling: 'Checking the current workflow snapshot…',
}

export function WorkflowSnapshot({ view, onRefresh, onDecision }: WorkflowSnapshotProps) {
  const { activity, snapshot, issue, decisionReady } = view
  const awaitingApproval = snapshot?.status === 'awaiting_approval'
  const busy = activity !== 'idle'

  return (
    <section className="panel workflow-panel" aria-labelledby="workflow-heading">
      <div className="workflow-heading">
        <h2 id="workflow-heading">Workflow snapshot</h2>
        {snapshot && (
          <span className="workflow-status" data-status={snapshot.status}>{statusLabels[snapshot.status]}</span>
        )}
        <button type="button" onClick={onRefresh} disabled={busy}>Refresh workflow</button>
      </div>
      <div className="form-status" role="status" aria-atomic="true">
        {activityLabels[activity] || (snapshot ? `Workflow status: ${statusLabels[snapshot.status]}.` : '')}
      </div>
      {issue && <p className="workflow-notice" role="alert">{issue}</p>}
      <dl className="snapshot-facts">
        <div>
          <dt>Workflow ID</dt>
          <dd><code>{view.id}</code></dd>
        </div>
        {snapshot && !awaitingApproval && snapshot.risk_score !== null && (
          <div>
            <dt>Risk score</dt>
            <dd>{snapshot.risk_score} / 100</dd>
          </div>
        )}
      </dl>
      {snapshot && (
        <>
          {awaitingApproval && (
            <section className="approval-panel" aria-labelledby="approval-heading">
              <h3 id="approval-heading">Human approval required</h3>
              <p>Workflows with a risk score of {approvalThreshold} or higher pause for a human decision before document generation and ingestion.</p>
              {snapshot.risk_score !== null && <p><strong>Risk score</strong> {snapshot.risk_score} / 100</p>}
              <RiskReasons reasons={snapshot.risk_reasons} />
              <p className="approval-demo">Synthetic, unauthenticated local demonstration. Use synthetic customer data only.</p>
              <div className="form-actions">
                <button type="button" className="primary-button" disabled={busy || !decisionReady} onClick={() => onDecision(true)}>
                  Approve
                </button>
                <button type="button" className="deny-button" disabled={busy || !decisionReady} onClick={() => onDecision(false)}>
                  Deny
                </button>
              </div>
            </section>
          )}
          {snapshot.status === 'outcome_unknown' && (
            <p className="workflow-notice">The backend could not determine the final outcome. Ingestion may have occurred.</p>
          )}
          {snapshot.status === 'failed' && (
            <p className="workflow-notice">The backend reported a failed workflow. Individual stage outcomes may be unavailable.</p>
          )}
          <p className="muted">Stage states are inferred from this snapshot. The API reports the overall workflow status.</p>
          <ol className="stage-list" aria-label="Inferred workflow stages">
            {inferStages(snapshot).map(([name, state]) => (
              <li key={name}>
                <span>{name}</span>
                <strong>{state}</strong>
              </li>
            ))}
          </ol>
          {!awaitingApproval && <RiskReasons reasons={snapshot.risk_reasons} />}
          {snapshot.document !== null && <WorkflowDocument content={snapshot.document} />}
        </>
      )}
    </section>
  )
}

function RiskReasons({ reasons }: { reasons: string[] | null }) {
  if (reasons === null) return null
  return (
    <div className="snapshot-details">
      <h3>Risk reasons</h3>
      {reasons.length > 0
        ? <ul>{reasons.map((reason, index) => <li key={index}>{reason}</li>)}</ul>
        : <p>No reasons returned.</p>}
    </div>
  )
}
