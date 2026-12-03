import { mock } from 'node:test'

import { expect, test } from '@playwright/test'

import { api, type OnboardingResponse } from '../src/api'

const workflow: OnboardingResponse = {
  workflow_id: 'dc45d867-7128-4d29-ae64-bfa6bc656fd3',
  status: 'awaiting_approval',
  identity_verified: true,
  risk_score: 85,
  risk_reasons: ['Synthetic high-risk profile'],
  document: null,
}
const customer = { full_name: 'Sample Customer', email: 'sample@example.test', country: 'GB' }

test.afterEach(() => mock.reset())

test('sends the create payload and optional idempotency key', async () => {
  const fetch = mock.method(globalThis, 'fetch', async () => Response.json(workflow))

  await expect(api.createOnboarding(customer, { idempotencyKey: 'replay-key' })).resolves.toEqual(workflow)
  await expect(api.createOnboarding(customer)).resolves.toEqual(workflow)

  const [path, options] = fetch.mock.calls[0]!.arguments
  expect(path).toBe('/api/v1/onboarding')
  expect(options?.method).toBe('POST')
  expect(new Headers(options?.headers).get('Content-Type')).toBe('application/json')
  expect(new Headers(options?.headers).get('Idempotency-Key')).toBe('replay-key')
  expect(options?.body).toBe(JSON.stringify(customer))
  expect(new Headers(fetch.mock.calls[1]!.arguments[1]?.headers).has('Idempotency-Key')).toBe(false)
})

test('uses the workflow URL for lookup and posts a strict boolean decision to approval', async () => {
  const fetch = mock.method(globalThis, 'fetch', async () => Response.json(workflow))
  const signal = new AbortController().signal
  const path = `/api/v1/onboarding/${workflow.workflow_id}`

  await expect(api.getOnboarding(workflow.workflow_id, { signal })).resolves.toEqual(workflow)
  await expect(api.approveOnboarding(workflow.workflow_id, { approved: false })).resolves.toEqual(workflow)

  expect(fetch.mock.calls[0]!.arguments).toEqual([path, { cache: 'no-store', signal }])
  expect(fetch.mock.calls[1]!.arguments).toEqual([
    `${path}/approval`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"approved":false}', signal: null },
  ])
})

test('preserves validation issues and the workflow ID on execution errors', async () => {
  const detail = [{ loc: ['body', 'country'], msg: 'Invalid country', type: 'string_pattern_mismatch' }]
  mock.method(globalThis, 'fetch', async () => Response.json({ detail }, { status: 422 }))
  await expect(api.createOnboarding(customer)).rejects.toMatchObject({ name: 'ApiError', status: 422, detail })

  mock.reset()
  mock.method(globalThis, 'fetch', async () => Response.json(
    { detail: 'Onboarding workflow failed' },
    { status: 500, headers: { 'X-Workflow-ID': workflow.workflow_id } },
  ))
  await expect(api.createOnboarding(customer)).rejects.toMatchObject({
    name: 'ApiError',
    status: 500,
    detail: 'Onboarding workflow failed',
    workflowId: workflow.workflow_id,
  })
})

test('preserves the status when an intermediary returns a non-JSON error', async () => {
  mock.method(globalThis, 'fetch', async () => new Response('Bad gateway', { status: 502 }))

  await expect(api.getHealth()).rejects.toMatchObject({
    name: 'ApiError', status: 502, detail: null, workflowId: null,
  })
})

test('rejects invalid success payloads and snapshots belonging to a different workflow', async () => {
  const fetch = mock.method(globalThis, 'fetch', async () => Response.json({ ...workflow, status: 'approved' }))
  await expect(api.createOnboarding(customer)).rejects.toThrow('Unexpected workflow response')

  fetch.mock.mockImplementation(async () => Response.json({ ...workflow, risk_score: 150 }))
  await expect(api.getOnboarding(workflow.workflow_id)).rejects.toThrow('Unexpected workflow response')

  fetch.mock.mockImplementation(async () => Response.json(workflow))
  await expect(api.approveOnboarding('a49530a7-a31d-4024-ac80-de66bfea1b55', { approved: true }))
    .rejects.toThrow('Unexpected workflow response')
})
