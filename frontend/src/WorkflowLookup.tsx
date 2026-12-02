import { useState, type FormEvent } from 'react'

const workflowUuid = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i

export function WorkflowLookup({ onLookup }: { onLookup: (id: string) => boolean }) {
  const [workflowId, setWorkflowId] = useState('')
  const [issue, setIssue] = useState<string | null>(null)
  const invalid = issue !== null && !workflowUuid.test(workflowId.trim())

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const id = workflowId.trim().toLowerCase()
    if (!workflowUuid.test(id)) {
      setIssue('Enter a workflow ID in UUID format.')
      const input = event.currentTarget.elements.namedItem('workflowId')
      if (input instanceof HTMLInputElement) input.focus()
      return
    }
    setIssue(onLookup(id) ? null : 'A decision is already in progress for this workflow. Look it up again after the request settles.')
  }

  return (
    <section className="panel" aria-labelledby="lookup-heading">
      <h2 id="lookup-heading">Recover a workflow</h2>
      <form noValidate onSubmit={submit}>
        <div className="form-field lookup-field">
          <label htmlFor="lookup-id">Existing workflow ID</label>
          <input
            id="lookup-id"
            name="workflowId"
            autoCapitalize="none"
            autoComplete="off"
            spellCheck={false}
            value={workflowId}
            onChange={(event) => {
              setWorkflowId(event.currentTarget.value)
              setIssue(null)
            }}
            aria-invalid={invalid || undefined}
            aria-describedby={issue ? 'lookup-issue' : undefined}
            required
          />
          {issue && <p className="field-error" id="lookup-issue" role="alert">{issue}</p>}
        </div>
        <button type="submit">Look up workflow</button>
      </form>
    </section>
  )
}
