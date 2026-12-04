'use client'

import { useEffect, useState, Suspense } from 'react'
import { useSearchParams, useRouter } from 'next/navigation'
import { secureStorage } from '@/lib/auth/secure-storage'
import AuthPageFrame from '@/components/auth/AuthPageFrame'
import { useTranslations } from 'next-intl'
import { SynkoraMark } from '@/components/brand/SynkoraMark'

type Status = 'loading' | 'consent' | 'authorizing' | 'success' | 'needs_login' | 'error'

/** Human-readable identity of the extension that will receive the auth code. */
function describeRedirect(redirectUri: string): string {
  try {
    const url = new URL(redirectUri)
    return url.host || url.href
  } catch {
    return redirectUri
  }
}

function ExtensionAuthContent() {
  const t = useTranslations('auth.extensionAuth')
  const searchParams = useSearchParams()
  const router = useRouter()
  const [status, setStatus] = useState<Status>('loading')
  const [error, setError] = useState('')

  const code_challenge = searchParams.get('code_challenge')
  const code_challenge_method = searchParams.get('code_challenge_method') ?? 'S256'
  const state = searchParams.get('state')
  const redirect_uri = searchParams.get('redirect_uri')

  useEffect(() => {
    if (!code_challenge || !state || !redirect_uri) {
      setError(t('invalidRequest'))
      setStatus('error')
      return
    }

    const token = secureStorage.getAccessToken()
    if (!token) {
      // Not logged in — send to signin with return URL
      const returnTo = encodeURIComponent(window.location.href)
      router.replace(`/signin?redirect=${returnTo}`)
      return
    }

    // Logged in — require explicit user consent before issuing a code
    setStatus('consent')
  }, [code_challenge, state, redirect_uri, router])

  const authorize = () => {
    const token = secureStorage.getAccessToken()
    if (!code_challenge || !state || !redirect_uri || !token) return

    // Call the API with Bearer token
    setStatus('authorizing')
    const apiUrl = process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:5001'
    const params = new URLSearchParams({ code_challenge, code_challenge_method, state, redirect_uri })

    fetch(`${apiUrl}/console/api/auth/extension/authorize?${params}`, {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then((r) => r.json())
      .then((data) => {
        if (!data.code) throw new Error(data.detail ?? t('failed'))
        setStatus('success')
        // Include api_url so the extension can call the API directly for token exchange
        const callbackParams = new URLSearchParams({
          code: data.code,
          state: data.state ?? state,
          api_url: apiUrl,
        })
        window.location.href = `${redirect_uri}?${callbackParams}`
      })
      .catch((err) => {
        setError(err instanceof Error ? err.message : t('failed'))
        setStatus('error')
      })
  }

  const cancel = () => router.replace('/agents')

  if (status === 'consent' && redirect_uri) {
    return (
      <div className="flex w-full flex-col items-center gap-4">
        <p className="text-center text-sm text-ink">
          An extension is requesting access to your Synkora account:
        </p>
        <p className="w-full break-all rounded-lg border border-line bg-cream px-3 py-2 text-center font-mono text-xs text-ink">
          {describeRedirect(redirect_uri)}
        </p>
        <p className="text-center text-xs text-ink-mute">
          Only authorize if you just started sign-in from this extension.
        </p>
        <div className="flex w-full gap-2">
          <button
            type="button"
            onClick={cancel}
            className="flex-1 rounded-lg border border-line px-3 py-2 text-sm font-medium text-ink hover:bg-sand"
          >
            Cancel
          </button>
          <button
            type="button"
            onClick={authorize}
            className="flex-1 rounded-lg bg-ink px-3 py-2 text-sm font-medium text-white hover:opacity-90"
          >
            Authorize
          </button>
        </div>
      </div>
    )
  }

  if (status === 'loading' || status === 'authorizing') {
    return (
      <div className="flex flex-col items-center gap-3">
        <div className="h-6 w-6 motion-safe:animate-spin rounded-full border-2 border-ink border-t-transparent" />
        <p className="text-sm text-ink-mute">
          {status === 'authorizing' ? t('authorizing') : t('loading')}
        </p>
      </div>
    )
  }

  if (status === 'success') {
    return (
      <div className="flex flex-col items-center gap-3">
        <div className="flex h-10 w-10 items-center justify-center rounded-full bg-leaf-wash">
          <svg aria-hidden="true" className="h-5 w-5 text-leaf" fill="none" viewBox="0 0 24 24" stroke="currentColor">
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M5 13l4 4L19 7" />
          </svg>
        </div>
        <p className="text-sm font-medium text-ink">{t('authorized')}</p>
      </div>
    )
  }

  return (
    <div className="flex flex-col items-center gap-3">
      <div className="w-10 h-10 rounded-full bg-sand-deep flex items-center justify-center">
        <svg aria-hidden="true" className="w-5 h-5 text-leaf" fill="none" viewBox="0 0 24 24" stroke="currentColor">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M6 18L18 6M6 6l12 12" />
        </svg>
      </div>
      <p className="text-sm font-medium text-ink">{t('failed')}</p>
      <p className="text-xs text-ink-mute text-center">{error}</p>
    </div>
  )
}

export default function ExtensionAuthPage() {
  return (
    <AuthPageFrame>
      <div className="flex min-h-[calc(100vh-10rem)] items-center justify-center px-4 py-8">
        <div className="flex w-80 flex-col items-center gap-6 rounded-[1.9rem] border border-black/10 bg-white p-8 shadow-soft">
          <div className="flex items-center gap-2">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-ink">
              <SynkoraMark className="h-5 w-5 text-lime" />
            </div>
            <span className="text-sm font-semibold text-ink">Synkora</span>
          </div>
          <div className="text-center">
            <p className="mb-1 text-sm font-medium text-ink">Connecting browser extension</p>
            <p className="text-xs text-ash">You will be redirected back after you authorize</p>
          </div>
          <Suspense fallback={<div className="h-6 w-6 motion-safe:animate-spin rounded-full border-2 border-ink border-t-transparent" />}>
            <ExtensionAuthContent />
          </Suspense>
        </div>
      </div>
    </AuthPageFrame>
  )
}
