import { expect, test, type Page } from '@playwright/test'

import type { OnboardingResponse } from '../src/api'

const createUrl = '**/api/v1/onboarding'
const workflowId = '345b6794-c9a3-4bde-b66e-2ca639d488be'
const emptySnapshot = {
  workflow_id: workflowId,
  identity_verified: null,
  risk_score: null,
  risk_reasons: null,
  document: null,
} satisfies Omit<OnboardingResponse, 'status'>

const completed = {
  ...emptySnapshot,
  status: 'completed',
  identity_verified: true,
  risk_score: 10,
  risk_reasons: ['Synthetic low-risk profile'],
  document: '{"summary":"Synthetic onboarding record"}',
} satisfies OnboardingResponse

async function fillCustomer(page: Page, email = 'sample@example.test') {
  await page.getByLabel('Full name').fill('Sample Customer')
  await page.getByLabel('Email address').fill(email)
  await page.getByLabel('Country code').fill('gb')
}

function workflow(page: Page) {
  return page.getByRole('region', { name: 'Workflow snapshot' })
}

function stage(page: Page, name: string) {
  return workflow(page).getByRole('list', { name: 'Inferred workflow stages' })
    .getByRole('listitem').filter({ hasText: name }).locator('strong')
}

test.beforeEach(async ({ page }) => {
  await page.route('**/health', (route) => route.fulfill({
    json: { status: 'healthy', service: 'identityflow-ai' },
  }))
})

test('validates the form accessibly and avoids sending invalid input', async ({ page }) => {
  let requests = 0
  await page.route(createUrl, (route) => {
    requests++
    return route.fulfill({ json: completed })
  })
  await page.goto('/')
  await page.getByLabel('Email address').fill('invalid-email')
  await page.getByLabel('Country code').fill('gbr')
  await page.getByRole('button', { name: 'Start onboarding' }).click()

  await expect(page.getByLabel('Full name')).toBeFocused()
  await expect(page.getByLabel('Full name')).toHaveAccessibleDescription('Enter a full name.')
  await expect(page.getByLabel('Email address')).toHaveAttribute('aria-invalid', 'true')
  await expect(page.getByLabel('Email address')).toHaveAccessibleDescription('Enter a valid email address.')
  await expect(page.getByLabel('Country code')).toHaveAccessibleDescription('Enter a two-letter country code, such as GB.')
  expect(requests).toBe(0)
})

test('submits normalized details and shows the actual low-risk snapshot', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 780 })
  let submittedBody: unknown
  await page.route(createUrl, (route) => {
    submittedBody = route.request().postDataJSON()
    return route.fulfill({ json: completed })
  })
  await page.goto('/')
  await fillCustomer(page)
  await expect(page.getByLabel('Country code')).toHaveValue('GB')
  await page.getByRole('button', { name: 'Start onboarding' }).click()

  await expect(workflow(page)).toContainText(workflowId)
  expect(submittedBody).toEqual({ full_name: 'Sample Customer', email: 'sample@example.test', country: 'GB' })
  await expect(workflow(page).getByText('Completed', { exact: true }).first()).toBeVisible()
  await expect(workflow(page)).toContainText('10 / 100')
  await expect(workflow(page)).toContainText('Synthetic low-risk profile')
  await expect(stage(page, 'Human approval')).toHaveText('Skipped')
  await expect(stage(page, 'Customer ingestion')).toHaveText('Completed')
  await workflow(page).getByText('Synthetic onboarding document').click()
  await expect(workflow(page)).toContainText('Synthetic onboarding record')
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(375)
})

test('shows unverified identity rejection and skipped stages for the null fields', async ({ page }) => {
  await page.route(createUrl, (route) => route.fulfill({
    json: { ...emptySnapshot, status: 'rejected', identity_verified: false },
  }))
  await page.goto('/')
  await fillCustomer(page, 'unverified@example.test')
  await page.getByRole('button', { name: 'Start onboarding' }).click()

  await expect(stage(page, 'Identity verification')).toHaveText('Rejected')
  for (const name of ['Risk assessment', 'Human approval', 'Document generation', 'Customer ingestion']) {
    await expect(stage(page, name)).toHaveText('Skipped')
  }
  await expect(workflow(page).getByText('Risk score')).toHaveCount(0)
  await expect(workflow(page).getByText('Risk reasons')).toHaveCount(0)
  await expect(workflow(page).getByText('Synthetic onboarding document')).toHaveCount(0)
})

test('displays high risk and a paused approval with downstream stages unreached', async ({ page }) => {
  await page.route(createUrl, (route) => route.fulfill({
    json: { ...completed, status: 'awaiting_approval', risk_score: 90, document: null },
  }))
  await page.goto('/')
  await fillCustomer(page, 'high-risk@example.test')
  await page.getByRole('button', { name: 'Start onboarding' }).click()

  await expect(workflow(page)).toContainText('90 / 100')
  await expect(stage(page, 'Human approval')).toHaveText('Awaiting approval')
  await expect(stage(page, 'Document generation')).toHaveText('Not reached')
  await expect(stage(page, 'Customer ingestion')).toHaveText('Not reached')
  await expect(workflow(page).getByRole('button', { name: 'Approve', exact: true })).toBeEnabled()
})

test('retries after a network failure with the same idempotency key', async ({ page }) => {
  const keys: (string | undefined)[] = []
  await page.route(createUrl, (route) => {
    keys.push(route.request().headers()['idempotency-key'])
    return keys.length === 1 ? route.abort('connectionreset') : route.fulfill({ json: completed })
  })
  await page.goto('/')
  await fillCustomer(page)
  await page.getByRole('button', { name: 'Start onboarding' }).click()

  await expect(page.getByRole('alert')).toContainText('Could not confirm the submission')
  await expect(workflow(page)).toHaveCount(0)
  await page.getByRole('button', { name: 'Retry submission' }).click()

  await expect(workflow(page)).toContainText(workflowId)
  expect(keys).toHaveLength(2)
  expect(keys[0]).toMatch(/^[a-f0-9-]{36}$/)
  expect(keys[1]).toBe(keys[0])
})

test('double-click starts only one submission and the loading state disables the form', async ({ page }) => {
  let releaseResponse!: () => void
  const responseReady = new Promise<void>((resolve) => { releaseResponse = resolve })
  let requests = 0
  await page.route(createUrl, async (route) => {
    requests++
    await responseReady
    await route.fulfill({ json: completed })
  })
  await page.goto('/')
  await fillCustomer(page)
  await page.getByRole('button', { name: 'Start onboarding' }).dblclick()
  await expect(page.getByRole('button', { name: 'Submitting…' })).toBeDisabled()
  await expect(page.getByLabel('Full name')).toBeDisabled()
  releaseResponse()
  await expect(page.getByRole('button', { name: 'Submitted' })).toBeDisabled()
  expect(requests).toBe(1)
})

test('shows an unknown outcome without treating null stages as skipped or failed', async ({ page }) => {
  await page.route(createUrl, (route) => route.fulfill({
    json: { ...emptySnapshot, status: 'outcome_unknown' },
  }))
  await page.goto('/')
  await fillCustomer(page)
  await page.getByRole('button', { name: 'Start onboarding' }).click()

  await expect(workflow(page).getByText('Outcome unknown', { exact: true })).toBeVisible()
  await expect(workflow(page)).toContainText('Ingestion may have occurred.')
  await expect(workflow(page)).toContainText('Stage states are inferred')
  await expect(workflow(page).getByText('Unknown', { exact: true })).toHaveCount(5)
  await expect(workflow(page).getByText('Skipped', { exact: true })).toHaveCount(0)
  await expect(workflow(page).getByText('Risk score')).toHaveCount(0)
})

test('looks up the server-provided workflow ID after a create error to display a confirmed failure', async ({ page }) => {
  await page.route(createUrl, (route) => route.fulfill({
    status: 500,
    headers: { 'X-Workflow-ID': workflowId },
    json: { detail: 'Onboarding workflow failed' },
  }))
  let lookupMethod: string | undefined
  await page.route(`**/api/v1/onboarding/${workflowId}`, (route) => {
    lookupMethod = route.request().method()
    return route.fulfill({ json: { ...emptySnapshot, status: 'failed' } })
  })
  await page.goto('/')
  await fillCustomer(page)
  await page.getByRole('button', { name: 'Start onboarding' }).click()

  await expect(workflow(page).getByText('Failed', { exact: true })).toBeVisible()
  await expect(workflow(page)).toContainText(workflowId)
  await expect(stage(page, 'Customer ingestion')).toHaveText('Not confirmed')
  expect(lookupMethod).toBe('GET')
})

test('bounds the create request and preserves its idempotency key on timeout retry', async ({ page }) => {
  await page.addInitScript(() => {
    const timeout = AbortSignal.timeout.bind(AbortSignal)
    AbortSignal.timeout = (ms) => timeout(ms === 35_000 ? 150 : ms)
  })
  const keys: (string | undefined)[] = []
  await page.route(createUrl, async (route) => {
    keys.push(route.request().headers()['idempotency-key'])
    if (keys.length > 1) await route.fulfill({ json: completed })
  })
  await page.goto('/')
  await fillCustomer(page)
  await page.getByRole('button', { name: 'Start onboarding' }).click()

  await expect(page.getByRole('alert')).toContainText('The submission timed out. The server may still have processed it.')
  await expect(workflow(page)).toHaveCount(0)
  await page.getByRole('button', { name: 'Retry submission' }).click()
  await expect(workflow(page)).toContainText(workflowId)
  expect(keys).toHaveLength(2)
  expect(keys[0]).toBeTruthy()
  expect(keys[1]).toBe(keys[0])
})
