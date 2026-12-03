import { expect, test, type Page } from '@playwright/test'

import type { OnboardingResponse } from '../src/api'

const workflowId = '345b6794-c9a3-4bde-b66e-2ca639d488be'
const otherId = 'a49530a7-a31d-4024-ac80-de66bfea1b55'
const workflowUrl = (id: string) => `**/api/v1/onboarding/${id}`
const approvalUrl = `${workflowUrl(workflowId)}/approval`

const pending = {
  workflow_id: workflowId,
  status: 'awaiting_approval',
  identity_verified: true,
  risk_score: 90,
  risk_reasons: ['Synthetic high-risk profile'],
  document: null,
} satisfies OnboardingResponse

const approved = {
  ...pending,
  status: 'completed',
  document: JSON.stringify({
    summary: '<img src=x onerror=alert(1)>',
    verification_summary: 'Synthetic identity verified.',
    risk_summary: 'Above the approval threshold.',
    approval_summary: 'Human approval was granted.',
    approval_granted: true,
    next_steps: ['Retain the synthetic record.', 'Confirm the ingestion receipt.'],
  }),
} satisfies OnboardingResponse

const denied = { ...pending, status: 'rejected' } satisfies OnboardingResponse

function snapshot(page: Page) {
  return page.getByRole('region', { name: 'Workflow snapshot' })
}

function approveButton(page: Page) {
  return snapshot(page).getByRole('button', { name: 'Approve', exact: true })
}

function denyButton(page: Page) {
  return snapshot(page).getByRole('button', { name: 'Deny', exact: true })
}

async function lookup(page: Page, id = workflowId) {
  await page.getByLabel('Existing workflow ID').fill(id)
  await page.getByRole('button', { name: 'Look up workflow' }).click()
}

async function loadPending(page: Page) {
  await page.route(workflowUrl(workflowId), (route) => route.fulfill({ json: pending }))
  await page.goto('/')
  await lookup(page)
  await expect(approveButton(page)).toBeEnabled()
}

test.beforeEach(async ({ page }) => {
  await page.route('**/health', (route) => route.fulfill({
    json: { status: 'healthy', service: 'identityflow-ai' },
  }))
})

test('approves using the actual server result and renders the structured document as text', async ({ page }) => {
  await loadPending(page)
  const panel = snapshot(page).getByRole('region', { name: 'Human approval required' })
  await expect(panel).toContainText('90 / 100')
  await expect(panel).toContainText('Synthetic high-risk profile')
  await expect(panel).toContainText('Synthetic, unauthenticated local demonstration')
  await page.route(approvalUrl, (route) => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().postDataJSON()).toEqual({ approved: true })
    return route.fulfill({ json: approved })
  })
  await approveButton(page).click()
  await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Completed.')
  await expect(panel).toHaveCount(0)

  const document = snapshot(page).locator('details')
  await document.getByText('Synthetic onboarding document').click()
  await expect(document.getByText('Summary', { exact: true })).toBeVisible()
  await expect(document.getByText('<img src=x onerror=alert(1)>', { exact: true })).toBeVisible()
  await expect(document.locator('img')).toHaveCount(0)
  await expect(document.getByRole('listitem')).toHaveText(['Retain the synthetic record.', 'Confirm the ingestion receipt.'])
})

test('denies with a false decision and shows the rejected snapshot', async ({ page }) => {
  await loadPending(page)
  await page.route(approvalUrl, (route) => {
    expect(route.request().postDataJSON()).toEqual({ approved: false })
    return route.fulfill({ json: denied })
  })
  await denyButton(page).click()
  await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Rejected.')
  await expect(snapshot(page).getByRole('listitem').filter({ hasText: 'Human approval' })).toContainText('Denied')
  await expect(approveButton(page)).toHaveCount(0)
  await expect(denyButton(page)).toHaveCount(0)
})

test('recovers an existing pending workflow by UUID after reloading', async ({ page }) => {
  await loadPending(page)
  await page.reload()
  await expect(snapshot(page)).toHaveCount(0)
  await lookup(page, workflowId.toUpperCase())
  await expect(snapshot(page)).toContainText(workflowId)
  await expect(approveButton(page)).toBeEnabled()
  await expect(denyButton(page)).toBeEnabled()
})

test('shows an unknown workflow ID without displaying decision controls', async ({ page }) => {
  await page.route(workflowUrl(workflowId), (route) => route.fulfill({
    status: 404, json: { detail: 'Workflow not found' },
  }))
  await page.goto('/')
  await lookup(page, 'not-a-uuid')
  await expect(page.getByLabel('Existing workflow ID')).toHaveAccessibleDescription('Enter a workflow ID in UUID format.')
  await lookup(page)
  await expect(snapshot(page).getByRole('alert')).toHaveText('Workflow not found.')
  await expect(approveButton(page)).toHaveCount(0)
})

test('blocks duplicate and conflicting clicks while a decision is pending', async ({ page }) => {
  await loadPending(page)
  let release!: () => void
  const waitForRelease = new Promise<void>((resolve) => { release = resolve })
  let posts = 0
  await page.route(approvalUrl, async (route) => {
    posts++
    expect(route.request().postDataJSON()).toEqual({ approved: true })
    await waitForRelease
    await route.fulfill({ json: approved })
  })

  await approveButton(page).dblclick()
  await expect(approveButton(page)).toBeDisabled()
  await expect(denyButton(page)).toBeDisabled()
  await denyButton(page).dispatchEvent('click')
  await expect(snapshot(page).getByRole('status')).toHaveText('Submitting approval decision…')
  release()
  await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Completed.')
  expect(posts).toBe(1)
})

test('refreshes after a conflict and shows the actual settled workflow', async ({ page }) => {
  await loadPending(page)
  let refreshes = 0
  await page.route(workflowUrl(workflowId), (route) => {
    refreshes++
    return route.fulfill({ json: denied })
  })
  await page.route(approvalUrl, (route) => route.fulfill({
    status: 409, json: { detail: 'Workflow is not awaiting approval' },
  }))

  await approveButton(page).click()
  await expect(snapshot(page).getByRole('alert')).toContainText('HTTP 409')
  await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Rejected.')
  await expect(approveButton(page)).toHaveCount(0)
  expect(refreshes).toBe(1)
})

test('keeps decisions blocked after network ambiguity until a refresh succeeds', async ({ page }) => {
  await loadPending(page)
  let posts = 0
  await page.route(approvalUrl, (route) => {
    posts++
    return route.abort('connectionreset')
  })
  await page.route(workflowUrl(workflowId), (route) => route.abort('connectionreset'))
  await approveButton(page).click()
  await expect(snapshot(page).getByRole('alert')).toContainText('Refresh the workflow before making another decision.')
  await expect(approveButton(page)).toBeDisabled()
  await expect(denyButton(page)).toBeDisabled()

  await page.route(workflowUrl(workflowId), (route) => route.fulfill({ json: pending }))
  await snapshot(page).getByRole('button', { name: 'Refresh workflow' }).click()
  await expect(approveButton(page)).toBeEnabled()
  await expect(denyButton(page)).toBeEnabled()
  expect(posts).toBe(1)
})

for (const httpStatus of [404, 422, 500]) {
  test(`reconciles HTTP ${httpStatus} without retrying the decision`, async ({ page }) => {
    await loadPending(page)
    let posts = 0
    await page.route(approvalUrl, (route) => {
      posts++
      return route.fulfill({ status: httpStatus, json: { detail: 'Decision request failed' } })
    })
    const latest = httpStatus === 500
      ? { ...pending, status: 'outcome_unknown', risk_score: null, risk_reasons: null, identity_verified: null }
      : pending
    await page.route(workflowUrl(workflowId), (route) => httpStatus === 404
      ? route.fulfill({ status: 404, json: { detail: 'Workflow not found' } })
      : route.fulfill({ json: latest }))

    await approveButton(page).click()
    await expect(snapshot(page).getByRole('alert')).toContainText(`HTTP ${httpStatus}`)
    if (httpStatus === 422) {
      await expect(approveButton(page)).toBeEnabled()
    } else {
      await expect(approveButton(page)).toHaveCount(0)
    }
    if (httpStatus === 500) await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Outcome unknown.')
    expect(posts).toBe(1)
  })
}

test('reconciles a timed-out approval request', async ({ page }) => {
  await page.addInitScript(() => {
    const timeout = AbortSignal.timeout.bind(AbortSignal)
    AbortSignal.timeout = (ms) => timeout(ms === 35_000 ? 150 : ms)
  })
  await loadPending(page)
  await page.route(approvalUrl, () => {})
  await page.route(workflowUrl(workflowId), (route) => route.fulfill({ json: approved }))

  await approveButton(page).click()
  await expect(snapshot(page).getByRole('alert')).toContainText('The decision request timed out.')
  await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Completed.')
})

test('a slow lookup cannot replace a newer workflow selection', async ({ page }) => {
  let release!: () => void
  const waitForRelease = new Promise<void>((resolve) => { release = resolve })
  await page.route(workflowUrl(workflowId), async (route) => {
    await waitForRelease
    await route.fulfill({ json: pending })
  })
  await page.route(workflowUrl(otherId), (route) => route.fulfill({
    json: { ...denied, workflow_id: otherId },
  }))
  await page.goto('/')
  await lookup(page)
  await expect(snapshot(page).getByRole('status')).toHaveText('Retrieving workflow…')
  await lookup(page, otherId)
  await expect(snapshot(page)).toContainText(otherId)
  await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Rejected.')

  const delayed = page.waitForResponse(workflowUrl(workflowId))
  release()
  await (await delayed).finished()
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  await expect(snapshot(page)).toContainText(otherId)
  await expect(approveButton(page)).toHaveCount(0)
})

test('renders legacy plain text and hides approval controls for completed workflows', async ({ page }) => {
  const legacyDocument = 'Synthetic record\n<b>Keep this as text.</b>'
  await page.route(workflowUrl(workflowId), (route) => route.fulfill({
    json: { ...approved, document: legacyDocument },
  }))
  await page.goto('/')
  await lookup(page)
  await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Completed.')
  await expect(approveButton(page)).toHaveCount(0)
  await expect(denyButton(page)).toHaveCount(0)
  await snapshot(page).getByText('Synthetic onboarding document').click()
  const legacy = snapshot(page).locator('pre')
  await expect(legacy).toHaveText(legacyDocument)
  await expect(legacy.locator('b')).toHaveCount(0)
})

test('a late decision response cannot replace a different selected workflow', async ({ page }) => {
  await loadPending(page)
  let release!: () => void
  const waitForRelease = new Promise<void>((resolve) => { release = resolve })
  await page.route(approvalUrl, async (route) => {
    await waitForRelease
    await route.fulfill({ json: approved })
  })
  await page.route(workflowUrl(otherId), (route) => route.fulfill({
    json: { ...pending, workflow_id: otherId },
  }))

  await approveButton(page).click()
  await expect(approveButton(page)).toBeDisabled()
  await lookup(page, otherId)
  await expect(snapshot(page)).toContainText(otherId)
  await expect(approveButton(page)).toBeEnabled()

  const delayed = page.waitForResponse(approvalUrl)
  release()
  await (await delayed).finished()
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  await expect(snapshot(page)).toContainText(otherId)
  await expect(approveButton(page)).toBeEnabled()
})

test('blocks same-workflow lookup while a decision request is pending', async ({ page }) => {
  await loadPending(page)
  let reads = 0
  await page.route(workflowUrl(workflowId), (route) => {
    reads++
    return route.fulfill({ json: pending })
  })
  let release!: () => void
  const hold = new Promise<void>((resolve) => { release = resolve })
  await page.route(approvalUrl, async (route) => {
    await hold
    await route.fulfill({ json: approved })
  })

  try {
    await approveButton(page).click()
    await lookup(page)
    await expect(page.getByRole('region', { name: 'Recover a workflow' }).getByRole('alert'))
      .toContainText('A decision is already in progress for this workflow')
    await expect(approveButton(page)).toBeDisabled()
    await expect(denyButton(page)).toBeDisabled()
    expect(reads).toBe(0)
  } finally {
    release()
  }
  await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Completed.')
})

test('keeps a create replay locked while a decision for the same workflow is pending', async ({ page }) => {
  const keys: (string | undefined)[] = []
  await page.route('**/api/v1/onboarding', (route) => {
    keys.push(route.request().headers()['idempotency-key'])
    return keys.length === 1 ? route.abort('connectionreset') : route.fulfill({ json: pending })
  })
  await loadPending(page)
  await page.getByLabel('Full name').fill('Sample Customer')
  await page.getByLabel('Email address').fill('high-risk@example.test')
  await page.getByLabel('Country code').fill('GB')
  await page.getByRole('button', { name: 'Start onboarding' }).click()
  await expect(page.getByRole('button', { name: 'Retry submission' })).toBeEnabled()
  await lookup(page)
  await expect(approveButton(page)).toBeEnabled()

  let release!: () => void
  const hold = new Promise<void>((resolve) => { release = resolve })
  let decisions = 0
  await page.route(approvalUrl, async (route) => {
    decisions++
    await hold
    await route.fulfill({ json: approved })
  })

  try {
    await approveButton(page).click()
    await page.getByRole('button', { name: 'Retry submission' }).click()
    await expect(snapshot(page).getByRole('alert')).toContainText('A decision is already in progress')
    await expect(approveButton(page)).toBeDisabled()
    await expect(denyButton(page)).toBeDisabled()
    expect(keys).toHaveLength(2)
    expect(keys[0]).toBeTruthy()
    expect(keys[1]).toBe(keys[0])
    expect(decisions).toBe(1)
  } finally {
    release()
  }
})

test('ambiguous approval stays locked across pending reconciliation, lookup and create replay', async ({ page }) => {
  await loadPending(page)
  let decisions = 0
  await page.route(approvalUrl, (route) => {
    decisions++
    return route.fulfill({ status: 503, json: { detail: 'Unavailable' } })
  })

  await approveButton(page).click()
  const alert = snapshot(page).getByRole('alert')
  await expect(alert).toContainText('The original decision may still execute. Use Refresh workflow')
  await expect(approveButton(page)).toBeDisabled()
  await expect(denyButton(page)).toBeDisabled()
  await lookup(page)
  await expect(alert).toContainText('The original decision may still execute. Use Refresh workflow')
  await expect(approveButton(page)).toBeDisabled()

  await page.route('**/api/v1/onboarding', (route) => route.fulfill({ json: pending }))
  await page.getByLabel('Full name').fill('Sample Customer')
  await page.getByLabel('Email address').fill('high-risk@example.test')
  await page.getByLabel('Country code').fill('GB')
  await page.getByRole('button', { name: 'Start onboarding' }).click()
  await expect(page.getByRole('button', { name: 'Submitted' })).toBeDisabled()
  await expect(alert).toContainText('The original decision may still execute. Use Refresh workflow')
  await expect(denyButton(page)).toBeDisabled()

  const refresh = snapshot(page).getByRole('button', { name: 'Refresh workflow' })
  await refresh.click()
  await expect(alert).toContainText('The original decision may still execute. This refresh shows only the current workflow state.')
  await expect(approveButton(page)).toBeEnabled()

  await page.route(workflowUrl(workflowId), (route) => route.fulfill({ json: approved }))
  await refresh.click()
  await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Completed.')
  await expect(approveButton(page)).toHaveCount(0)
  expect(decisions).toBe(1)
})

test('an HTTP 200 with an invalid approval snapshot requires reconciliation', async ({ page }) => {
  await loadPending(page)
  await page.route(approvalUrl, (route) => route.fulfill({
    json: { ...approved, workflow_id: otherId },
  }))
  await approveButton(page).click()
  await expect(snapshot(page).getByRole('status')).toHaveText('Workflow status: Awaiting approval.')
  await expect(snapshot(page).getByRole('alert')).toContainText('The original decision may still execute.')
  await expect(approveButton(page)).toBeDisabled()
  await expect(snapshot(page)).not.toContainText(otherId)
})
