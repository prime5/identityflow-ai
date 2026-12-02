import { useEffect, useState } from 'react'

import { api } from './api'

type ConnectionState = 'checking' | 'connected' | 'unavailable'

const messages: Record<ConnectionState, string> = {
  checking: 'Checking backend connection…',
  connected: 'Backend connected',
  unavailable: 'Backend unavailable. Check that the FastAPI server is running, then retry.',
}

export function HealthStatus() {
  const [status, setStatus] = useState<ConnectionState>('checking')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    const timeout = window.setTimeout(() => {
      controller.abort()
      setStatus('unavailable')
    }, 5000)

    void api.getHealth({ signal: controller.signal }).then(
      () => {
        if (!controller.signal.aborted) setStatus('connected')
      },
      () => {
        if (!controller.signal.aborted) setStatus('unavailable')
      },
    ).finally(() => window.clearTimeout(timeout))

    return () => {
      window.clearTimeout(timeout)
      controller.abort()
    }
  }, [attempt])

  function retry() {
    setStatus('checking')
    setAttempt((previous) => previous + 1)
  }

  return (
    <section className="health-card" aria-labelledby="health-heading">
      <div>
        <h2 id="health-heading">Backend connectivity</h2>
        <p className="health-status" data-state={status} role="status">
          <span className="status-dot" aria-hidden="true" />
          {messages[status]}
        </p>
      </div>
      <button type="button" onClick={retry} disabled={status === 'checking'}>
        {status === 'unavailable' ? 'Retry connection' : 'Check connection'}
      </button>
    </section>
  )
}
