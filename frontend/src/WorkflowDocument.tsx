const fieldLabels = [
  ['summary', 'Summary'],
  ['verification_summary', 'Identity verification'],
  ['identity_verified', 'Identity verified'],
  ['risk_summary', 'Risk assessment'],
  ['risk_score', 'Risk score'],
  ['approval_summary', 'Human approval'],
  ['approval_granted', 'Approval granted'],
  ['workflow_id', 'Workflow ID'],
] as const

function parseDocument(content: string): Record<string, unknown> | null {
  try {
    const value: unknown = JSON.parse(content)
    if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
      return value as Record<string, unknown>
    }
  } catch {
    // Earlier workflow records use plain text.
  }
  return null
}

export function WorkflowDocument({ content }: { content: string }) {
  const document = parseDocument(content)
  const fields = fieldLabels.flatMap(([key, label]) => {
    const value = document?.[key]
    if (typeof value === 'string' || typeof value === 'number') return [{ key, label, value }]
    if (typeof value === 'boolean') return [{ key, label, value: value ? 'Yes' : 'No' }]
    if (key === 'approval_granted' && value === null) return [{ key, label, value: 'Not required' }]
    return []
  })
  const steps = document?.next_steps
  const nextSteps = Array.isArray(steps)
    ? steps.filter((step: unknown): step is string => typeof step === 'string')
    : []

  return (
    <details className="snapshot-details">
      <summary>Synthetic onboarding document</summary>
      <p className="muted">The workflow snapshot does not identify the document provider.</p>
      {fields.length > 0 && (
        <dl className="document-facts">
          {fields.map(({ key, label, value }) => (
            <div key={key}>
              <dt>{label}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      )}
      {nextSteps.length > 0 && (
        <>
          <h3>Next steps</h3>
          <ol>{nextSteps.map((step, index) => <li key={index}>{step}</li>)}</ol>
        </>
      )}
      {fields.length === 0 && nextSteps.length === 0 && <pre>{content}</pre>}
    </details>
  )
}
