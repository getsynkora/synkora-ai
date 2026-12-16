import { NextResponse } from 'next/server'
import type { NextRequest } from 'next/server'
import { buildPageCsp, createNonce } from '@/lib/security/csp'

const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:5001'
const APP_DOMAIN = process.env.NEXT_PUBLIC_APP_DOMAIN || ''
const isDevelopment = process.env.NODE_ENV === 'development'

// DNS hostname (labels of letters, digits and hyphens) with an optional port
const HOSTNAME_RE =
  /^(?=.{1,259}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*(:\d{1,5})?$/

/**
 * These headers are client-controlled unless a proxy overwrites them, so the value is only
 * used if it is a plain hostname: first entry of a comma list, lower-cased, no other characters.
 */
function cleanHost(value: string | null): string {
  const host = (value || '').split(',')[0].trim().toLowerCase()
  return HOSTNAME_RE.test(host) ? host : ''
}

/**
 * Continue to the page with a fresh script nonce. The policy goes on the request too:
 * Next.js reads the nonce from there and puts it on the scripts it renders.
 */
function nextWithCsp(request: NextRequest): NextResponse {
  const csp = buildPageCsp({
    nonce: createNonce(),
    isDev: isDevelopment,
    apiUrl: process.env.NEXT_PUBLIC_API_URL || '',
    allowFraming: request.nextUrl.pathname === '/extension-auth',
    logsUrl: process.env.NEXT_PUBLIC_LOGS_URL,
    sentryHost: process.env.NEXT_PUBLIC_SENTRY_HOST,
    minioPublicUrl: process.env.NEXT_PUBLIC_MINIO_PUBLIC_URL,
  })
  const requestHeaders = new Headers(request.headers)
  requestHeaders.set('Content-Security-Policy', csp)
  const response = NextResponse.next({ request: { headers: requestHeaders } })
  response.headers.set('Content-Security-Policy', csp)
  return response
}

export async function proxy(request: NextRequest) {
  // In Kubernetes/proxy environments, check X-Forwarded-Host first
  // This preserves the original domain name from the client
  const forwardedHost = cleanHost(request.headers.get('x-forwarded-host'))
  const originalHost = cleanHost(request.headers.get('x-original-host'))
  const hostHeader = cleanHost(request.headers.get('host'))
  
  // Prefer forwarded headers over direct host header (for proxy/ingress scenarios)
  const hostname = forwardedHost || originalHost || hostHeader
  const pathname = request.nextUrl.pathname
  
  // Handle /chat?agent_name=X redirect
  if (pathname === '/chat') {
    const agentName = request.nextUrl.searchParams.get('agent_name')
    
    if (agentName) {
      // Redirect to /agents/[agentName]/chat
      const url = new URL(`/agents/${encodeURIComponent(agentName)}/chat`, request.url)
      return NextResponse.redirect(url)
    }
  }
  
  // Skip domain resolution for raw IP addresses (K8s pod IPs, health probes, etc.)
  const isIpAddress = /^\d{1,3}(\.\d{1,3}){3}(:\d+)?$/.test(hostname)

  // Skip domain resolution if the request is for the main app domain
  const isAppDomain = APP_DOMAIN && (hostname === APP_DOMAIN || hostname.endsWith(`.${APP_DOMAIN}`))

  // Handle subdomain routing (e.g., product-owner.synkora.local)
  // Check if it's a subdomain (not localhost, not a bare IP, not the main app domain) and requesting root path
  if (pathname === '/' && !isAppDomain && !hostname.startsWith('localhost:') && hostname.includes('.') && !isIpAddress) {
    try {
      // Create abort controller for timeout
      const controller = new AbortController()
      const timeoutId = setTimeout(() => controller.abort(), 2000) // 2 second timeout
      
      // Resolve the domain via API
      const response = await fetch(`${API_URL}/api/domains/resolve?hostname=${encodeURIComponent(hostname)}`, {
        signal: controller.signal,
      })
      
      clearTimeout(timeoutId)
      
      if (response.ok) {
        const data = await response.json()
        
        if (data.agent_name) {
          // Redirect to agent chat page
          const url = new URL(`/agents/${encodeURIComponent(data.agent_name)}/chat`, request.url)
          return NextResponse.redirect(url)
        }
      }
    } catch (error) {
      // Silently fail - continue to default behavior if resolution fails
      // Only log in development mode
      if (isDevelopment) {
        console.debug('Domain resolution failed:', error)
      }
    }
  }
  
  return nextWithCsp(request)
}

export const config = {
  matcher: [
    // Every page. Not the API rewrite, build assets or files in /public (a path with an extension),
    // and not link prefetches, which fetch data rather than a document.
    {
      source: '/((?!api/|_next/static|_next/image|.*\\.[a-zA-Z0-9]+$).*)',
      missing: [
        { type: 'header', key: 'next-router-prefetch' },
        { type: 'header', key: 'purpose', value: 'prefetch' },
      ],
    },
  ],
}
