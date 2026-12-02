import { useRef, useState } from 'react'

import { api, ApiError, type OnboardingResponse } from './api'

type Activity = 'idle' | 'loading' | 'deciding' | 'reconciling'

export interface WorkflowView {
  id: string
  snapshot: OnboardingResponse | null
  activity: Activity
  issue: string | null
  decisionReady: boolean
}

function timedOut(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'TimeoutError'
}

function readError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 404) return 'Workflow not found.'
    if (error.status === 422) return 'The backend rejected the workflow ID.'
    return `Could not retrieve the workflow (HTTP ${error.status}).`
  }
  return timedOut(error) ? 'Retrieving the workflow timed out.' : 'Could not retrieve the workflow. Check your connection.'
}

function decisionError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 404) return 'The backend could not find this workflow (HTTP 404).'
    if (error.status === 409) return 'The backend reported an approval conflict (HTTP 409).'
    if (error.status === 422) return 'The backend rejected the approval request (HTTP 422).'
    return `The decision could not be confirmed (HTTP ${error.status}).`
  }
  return timedOut(error)
    ? 'The decision request timed out.'
    : 'The decision could not be confirmed. The connection may have been interrupted.'
}

function isAmbiguousDecision(error: unknown): boolean {
  return !(error instanceof ApiError && [404, 409, 422].includes(error.status))
}

export function useWorkflow() {
  const [view, setView] = useState<WorkflowView | null>(null)
  const generation = useRef(0)
  const activeDecisions = useRef(new Set<string>())
  const ambiguousDecisions = useRef(new Set<string>())

  function showSnapshot(snapshot: OnboardingResponse, issue: string | null = null, manualRefresh = false) {
    const { workflow_id: id, status } = snapshot
    if (status === 'completed' || status === 'rejected' || status === 'failed') {
      ambiguousDecisions.current.delete(id)
    }
    const ambiguous = status === 'awaiting_approval' && ambiguousDecisions.current.has(id)
    if (ambiguous) {
      const instruction = manualRefresh
        ? 'This refresh shows only the current workflow state. Consider the risk before sending another decision.'
        : 'Use Refresh workflow before reconsidering another decision.'
      issue = [issue, `The original decision may still execute. ${instruction}`].filter(Boolean).join(' ')
    }
    setView({
      id,
      snapshot,
      activity: 'idle',
      issue,
      decisionReady: !ambiguous || manualRefresh,
    })
  }

  function beginOnboarding() {
    const token = ++generation.current
    setView(null)
    return (snapshot: OnboardingResponse) => {
      if (generation.current !== token) return
      if (activeDecisions.current.has(snapshot.workflow_id)) {
        setView({
          id: snapshot.workflow_id,
          snapshot,
          activity: 'idle',
          issue: 'A decision is already in progress for this workflow. Refresh after it settles.',
          decisionReady: false,
        })
      } else {
        showSnapshot(snapshot)
      }
    }
  }

  async function read(
    id: string,
    snapshot: OnboardingResponse | null,
    token: number,
    approvalIssue: string | null = null,
    manualRefresh = false,
  ) {
    try {
      const latest = await api.getOnboarding(id, { signal: AbortSignal.timeout(10_000) })
      if (generation.current === token) {
        showSnapshot(latest, approvalIssue && `${approvalIssue} The latest workflow snapshot is shown below.`, manualRefresh)
      }
    } catch (error) {
      if (generation.current !== token) return
      const missing = error instanceof ApiError && error.status === 404
      const warning = ambiguousDecisions.current.has(id) ? 'The original decision may still execute.' : null
      const instruction = approvalIssue || warning ? 'Refresh the workflow before making another decision.' : null
      setView({
        id,
        snapshot: missing ? null : snapshot,
        activity: 'idle',
        issue: [approvalIssue, readError(error), warning, instruction].filter(Boolean).join(' '),
        decisionReady: false,
      })
    }
  }

  function lookup(id: string): boolean {
    if (activeDecisions.current.has(id)) return false
    const token = ++generation.current
    setView({ id, snapshot: null, activity: 'loading', issue: null, decisionReady: false })
    void read(id, null, token)
    return true
  }

  function refresh() {
    if (!view || view.activity !== 'idle' || activeDecisions.current.has(view.id)) return
    const { id, snapshot } = view
    const token = ++generation.current
    setView({ ...view, activity: 'loading', issue: null, decisionReady: false })
    void read(id, snapshot, token, null, true)
  }

  async function decide(approved: boolean) {
    if (view?.snapshot?.status !== 'awaiting_approval' || !view.decisionReady ||
        view.activity !== 'idle' || activeDecisions.current.has(view.id)) return

    const { id, snapshot } = view
    const token = ++generation.current
    activeDecisions.current.add(id)
    setView({ ...view, activity: 'deciding', issue: null, decisionReady: false })
    try {
      const latest = await api.approveOnboarding(id, { approved }, { signal: AbortSignal.timeout(35_000) })
      if (generation.current === token) showSnapshot(latest)
    } catch (error) {
      if (isAmbiguousDecision(error)) ambiguousDecisions.current.add(id)
      if (generation.current !== token) return
      const issue = decisionError(error)
      setView({ ...view, activity: 'reconciling', issue, decisionReady: false })
      await read(id, snapshot, token, issue)
    } finally {
      activeDecisions.current.delete(id)
    }
  }

  return { view, lookup, refresh, decide, beginOnboarding }
}
