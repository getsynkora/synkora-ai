'use client'

import { Suspense, useEffect, useRef, useState } from 'react'
import { useRouter, useSearchParams } from 'next/navigation'
import toast from 'react-hot-toast'
import { apiClient } from '@/lib/api/http'

/**
 * Where an OAuth provider sends the admin back after they approve access to an MCP server.
 * The code is handed to the API together with the signed-in session, so only the person who
 * started the sign-in can finish it.
 */
function MCPOAuthCallback() {
  const router = useRouter()
  const searchParams = useSearchParams()
  const [error, setError] = useState<string | null>(null)
  const sent = useRef(false)

  useEffect(() => {
    // A code works once: never send it twice
    if (sent.current) return
    sent.current = true

    const code = searchParams.get('code')
    const state = searchParams.get('state')
    if (!code || !state) {
      setError(
        searchParams.get('error') === 'access_denied'
          ? 'Access was not approved.'
          : 'The sign-in did not complete.'
      )
      return
    }

    apiClient.axios
      .post('/api/v1/mcp/oauth/complete', { code, state })
      .then(() => {
        toast.success('MCP server connected')
        router.replace('/mcp-servers')
      })
      .catch((err: any) => {
        setError(err?.response?.data?.detail || 'The sign-in did not complete.')
      })
  }, [router, searchParams])

  return (
    <div className="min-h-[60vh] flex items-center justify-center p-6">
      <div className="max-w-md text-center">
        {error ? (
          <>
            <h1 className="text-xl font-semibold text-ink">Could not connect</h1>
            <p className="mt-2 text-sm text-ink-soft">{error}</p>
            <button
              onClick={() => router.replace('/mcp-servers')}
              className="mt-5 rounded-lg bg-ink px-5 py-2.5 text-sm font-medium text-white hover:bg-ink/85"
            >
              Back to MCP servers
            </button>
          </>
        ) : (
          <p className="text-sm text-ink-soft">Connecting…</p>
        )}
      </div>
    </div>
  )
}

export default function MCPOAuthCallbackPage() {
  return (
    <Suspense fallback={null}>
      <MCPOAuthCallback />
    </Suspense>
  )
}
