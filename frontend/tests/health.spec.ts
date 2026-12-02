import { expect, test } from '@playwright/test'

const healthy = { status: 'healthy', service: 'identityflow-ai' }

test('announces loading before showing a healthy backend', async ({ page }) => {
  let releaseResponse!: () => void
  const responseReady = new Promise<void>((resolve) => { releaseResponse = resolve })
  await page.route('**/health', async (route) => {
    await responseReady
    await route.fulfill({ json: healthy })
  })

  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Customer onboarding dashboard' })).toBeVisible()
  await expect(page.getByRole('region', { name: 'Backend connectivity' }).getByRole('status')).toHaveText('Checking backend connection…')
  await expect(page.getByRole('button', { name: 'Check connection' })).toBeDisabled()
  releaseResponse()
  await expect(page.getByRole('region', { name: 'Backend connectivity' }).getByRole('status')).toHaveText('Backend connected')
})

test('shows a connection error and recovers on retry', async ({ page }) => {
  await page.route('**/health', (route) => route.abort('connectionrefused'))
  await page.goto('/')
  await expect(page.getByRole('region', { name: 'Backend connectivity' }).getByRole('status')).toContainText('Backend unavailable')

  await page.unroute('**/health')
  await page.route('**/health', (route) => route.fulfill({ json: healthy }))
  await page.getByRole('button', { name: 'Retry connection' }).click()
  await expect(page.getByRole('region', { name: 'Backend connectivity' }).getByRole('status')).toHaveText('Backend connected')
})

test('treats an unexpected successful response as unavailable', async ({ page }) => {
  await page.route('**/health', (route) => route.fulfill({ json: { status: 'healthy', service: 'other' } }))
  await page.goto('/')
  await expect(page.getByRole('region', { name: 'Backend connectivity' }).getByRole('status')).toContainText('Backend unavailable')
})
