// Wire contracts from backend/models.py, main.py, and api/onboarding.py.
export interface HealthResponse {
  status: 'healthy'
  service: 'identityflow-ai'
}

export interface CustomerRequest {
  full_name: string
  email: string
  /** Two uppercase letters, enforced by the API. */
  country: string
}

export type WorkflowStatus =
  | 'pending'
  | 'in_progress'
  | 'awaiting_approval'
  | 'completed'
  | 'rejected'
  | 'failed'
  | 'outcome_unknown'

export interface OnboardingResponse {
  workflow_id: string
  status: WorkflowStatus
  identity_verified: boolean | null
  risk_score: number | null
  risk_reasons: string[] | null
  /** JSON-encoded text for new workflows, original plain text for older ones. */
  document: string | null
}

export interface ApprovalRequest {
  approved: boolean
}

export interface ValidationIssue {
  loc: (string | number)[]
  msg: string
  type: string
  input?: unknown
  ctx?: Record<string, unknown>
}

export interface ApiErrorResponse {
  detail: string | ValidationIssue[]
}

interface RequestOptions {
  signal?: AbortSignal
}

interface CreateOnboardingOptions extends RequestOptions {
  /** Sent as Idempotency-Key. The API accepts 1–255 characters. */
  idempotencyKey?: string
}

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly detail: ApiErrorResponse['detail'] | null,
    public readonly workflowId: string | null,
  ) {
    super(typeof detail === 'string' ? detail : `API request failed (HTTP ${status})`)
    this.name = 'ApiError'
  }
}

function isValidationIssue(value: unknown): value is ValidationIssue {
  return (
    typeof value === 'object' && value !== null &&
    'loc' in value && Array.isArray(value.loc) &&
    value.loc.every((part: unknown) => typeof part === 'string' || typeof part === 'number') &&
    'msg' in value && typeof value.msg === 'string' &&
    'type' in value && typeof value.type === 'string' &&
    (!('ctx' in value) || (
      typeof value.ctx === 'object' && value.ctx !== null && !Array.isArray(value.ctx)
    ))
  )
}

function errorDetail(body: unknown): ApiErrorResponse['detail'] | null {
  if (typeof body !== 'object' || body === null || !('detail' in body)) return null

  const { detail } = body
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail) && detail.every(isValidationIssue)) return detail
  return null
}

async function request<T>(
  path: string,
  { signal }: RequestOptions,
  init: RequestInit = {},
): Promise<T> {
  const response = await fetch(path, { ...init, signal: signal ?? null })
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null)
    throw new ApiError(response.status, errorDetail(body), response.headers.get('X-Workflow-ID'))
  }
  return response.json() as Promise<T>
}

function workflowPath(workflowId: string): string {
  return `/api/v1/onboarding/${encodeURIComponent(workflowId)}`
}

export const api = {
  async getHealth(options: RequestOptions = {}): Promise<HealthResponse> {
    const body = await request<unknown>('/health', options, { cache: 'no-store' })
    if (
      typeof body === 'object' && body !== null &&
      'status' in body && body.status === 'healthy' &&
      'service' in body && body.service === 'identityflow-ai'
    ) {
      return { status: body.status, service: body.service }
    }
    throw new Error('Unexpected health response')
  },

  createOnboarding(customer: CustomerRequest, options: CreateOnboardingOptions = {}) {
    const headers = new Headers({ 'Content-Type': 'application/json' })
    if (options.idempotencyKey !== undefined) headers.set('Idempotency-Key', options.idempotencyKey)
    return request<OnboardingResponse>('/api/v1/onboarding', options, {
      method: 'POST',
      headers,
      body: JSON.stringify(customer),
    })
  },

  getOnboarding(workflowId: string, options: RequestOptions = {}) {
    return request<OnboardingResponse>(workflowPath(workflowId), options, { cache: 'no-store' })
  },

  approveOnboarding(
    workflowId: string,
    approval: ApprovalRequest,
    options: RequestOptions = {},
  ) {
    return request<OnboardingResponse>(`${workflowPath(workflowId)}/approval`, options, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(approval),
    })
  },
}
