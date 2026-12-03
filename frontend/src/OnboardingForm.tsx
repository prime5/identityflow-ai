import { useRef, useState, type FormEvent } from 'react'

import { api, ApiError, type CustomerRequest, type OnboardingResponse } from './api'

type Field = keyof CustomerRequest
type FieldErrors = Partial<Record<Field, string>>

const fields = [
  { name: 'full_name', label: 'Full name', type: 'text', autoComplete: 'name' },
  { name: 'email', label: 'Email address', type: 'email', autoComplete: 'email' },
  { name: 'country', label: 'Country code', type: 'text', autoComplete: 'country' },
] as const
const emptyCustomer = { full_name: '', email: '', country: '' }

function normalizeCustomer({ full_name, email, country }: CustomerRequest): CustomerRequest {
  return { full_name: full_name.trim(), email: email.trim(), country: country.trim() }
}

function validate(customer: CustomerRequest, invalidEmail: boolean): FieldErrors {
  const errors: FieldErrors = {}
  if (!customer.full_name) errors.full_name = 'Enter a full name.'
  if (!customer.email || invalidEmail) errors.email = 'Enter a valid email address.'
  if (!/^[A-Z]{2}$/.test(customer.country)) errors.country = 'Enter a two-letter country code, such as GB.'
  return errors
}

function serverValidation(error: ApiError): FieldErrors {
  const errors: FieldErrors = {}
  if (error.status === 422 && Array.isArray(error.detail)) {
    for (const { loc, msg } of error.detail) {
      const [source, field] = loc
      if (source === 'body' && (field === 'full_name' || field === 'email' || field === 'country')) {
        errors[field] ??= msg
      }
    }
  }
  return errors
}

interface OnboardingFormProps {
  beginOnboarding: () => (snapshot: OnboardingResponse) => void
}

export function OnboardingForm({ beginOnboarding }: OnboardingFormProps) {
  const [customer, setCustomer] = useState<CustomerRequest>(emptyCustomer)
  const [errors, setErrors] = useState<FieldErrors>({})
  const [issue, setIssue] = useState<{ message: string; workflowId: string | null } | null>(null)
  const [submission, setSubmission] = useState<{ payload: string; snapshotReceived: boolean } | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const inFlight = useRef(false)
  const attempt = useRef<{ payload: string; key: string; snapshotReceived: boolean } | null>(null)

  function updateField(field: Field, value: string) {
    setCustomer((current) => ({ ...current, [field]: field === 'country' ? value.toUpperCase() : value }))
    setErrors((current) => {
      const next = { ...current }
      delete next[field]
      return next
    })
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (inFlight.current) return

    const form = event.currentTarget
    const emailInput = form.elements.namedItem('email') as HTMLInputElement
    const normalized = normalizeCustomer(customer)
    const fieldErrors = validate(normalized, emailInput.validity.typeMismatch)
    setErrors(fieldErrors)
    if (Object.keys(fieldErrors).length > 0) {
      const first = fields.find(({ name }) => fieldErrors[name])
      if (first) (form.elements.namedItem(first.name) as HTMLInputElement).focus()
      return
    }

    const payload = JSON.stringify(normalized)
    if (attempt.current?.payload !== payload) {
      attempt.current = { payload, key: crypto.randomUUID(), snapshotReceived: false }
    }
    const currentAttempt = attempt.current
    if (currentAttempt.snapshotReceived) return

    inFlight.current = true
    setSubmitting(true)
    setIssue(null)
    setSubmission({ payload, snapshotReceived: false })
    const receiveSnapshot = beginOnboarding()
    try {
      let result: OnboardingResponse
      try {
        result = await api.createOnboarding(normalized, {
          idempotencyKey: currentAttempt.key,
          signal: AbortSignal.timeout(35_000),
        })
      } catch (error) {
        if (!(error instanceof ApiError) || !error.workflowId) throw error
        // A create error can follow a durable write. Read the actual snapshot if the server supplied its ID.
        try {
          result = await api.getOnboarding(error.workflowId, { signal: AbortSignal.timeout(10_000) })
        } catch {
          throw error
        }
      }
      currentAttempt.snapshotReceived = true
      setSubmission({ payload, snapshotReceived: true })
      receiveSnapshot(result)
    } catch (error) {
      if (error instanceof ApiError) {
        setErrors(serverValidation(error))
        setIssue({
          message: error.status === 422
            ? 'The backend rejected the request. Review the highlighted fields and try again.'
            : 'The backend could not return a workflow snapshot. It may still have processed the submission. You can retry with the same details.',
          workflowId: error.workflowId,
        })
      } else {
        setIssue({
          message: error instanceof DOMException && error.name === 'TimeoutError'
            ? 'The submission timed out. The server may still have processed it. Retry with the same details.'
            : 'Could not confirm the submission. The server may still have processed it. Check your connection and retry with the same details.',
          workflowId: null,
        })
      }
    } finally {
      inFlight.current = false
      setSubmitting(false)
    }
  }

  function startNewOnboarding() {
    attempt.current = null
    setCustomer(emptyCustomer)
    setErrors({})
    setSubmission(null)
  }

  const samePayload = submission?.payload === JSON.stringify(normalizeCustomer(customer))
  const submitted = samePayload && submission?.snapshotReceived === true
  const buttonLabel = submitting ? 'Submitting…' : submitted ? 'Submitted'
    : issue && samePayload ? 'Retry submission' : 'Start onboarding'

  return (
    <section className="panel" aria-labelledby="form-heading">
      <h2 id="form-heading">New customer</h2>
      <p className="muted">Use synthetic customer details.</p>
      <form noValidate onSubmit={submit}>
        <fieldset disabled={submitting}>
          {fields.map(({ name, label, type, autoComplete }) => (
            <div className="form-field" key={name}>
              <label htmlFor={name}>{label}</label>
              <input
                id={name}
                name={name}
                type={type}
                autoComplete={autoComplete}
                value={customer[name]}
                onChange={(event) => updateField(name, event.currentTarget.value)}
                aria-invalid={errors[name] ? true : undefined}
                aria-describedby={errors[name] ? `${name}-error` : name === 'country' ? 'country-hint' : undefined}
                required
              />
              {name === 'country' && <span className="field-hint" id="country-hint">Two letters, such as GB.</span>}
              {errors[name] && <p role="alert" className="field-error" id={`${name}-error`}>{errors[name]}</p>}
            </div>
          ))}
          <div className="form-actions">
            <button className="primary-button" type="submit" disabled={submitted}>{buttonLabel}</button>
            {submission?.snapshotReceived && (
              <button type="button" onClick={startNewOnboarding}>Clear form</button>
            )}
          </div>
        </fieldset>
      </form>
      <div role="status" className="form-status">
        {submitting ? 'Submitting customer details…' : submission?.snapshotReceived ? 'Workflow snapshot received.' : ''}
      </div>
      {issue && (
        <div role="alert" className="form-error">
          <p>{issue.message}</p>
          {issue.workflowId && <p>Workflow ID <code>{issue.workflowId}</code></p>}
        </div>
      )}
    </section>
  )
}
