/**
 * Content-Security-Policy for pages.
 *
 * Scripts run only when they carry the per-request nonce (Next.js adds it to its own
 * scripts) or come from this origin, so markup injected into a page cannot run script.
 */

function sources(...values: Array<string | false | undefined>): string {
  return values.filter(Boolean).join(' ')
}

export function createNonce(): string {
  const bytes = new Uint8Array(18)
  crypto.getRandomValues(bytes)
  let binary = ''
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary)
}

export interface CspOptions {
  nonce: string
  isDev: boolean
  apiUrl: string
  /** The extension sign-in page is opened by Chrome inside its own window, so it may be framed. */
  allowFraming?: boolean
  logsUrl?: string
  sentryHost?: string
  minioPublicUrl?: string
}

export function buildPageCsp(options: CspOptions): string {
  const { nonce, isDev, apiUrl } = options
  const minio = options.minioPublicUrl
  const directives = [
    "default-src 'self'",
    // No 'unsafe-inline': an inline script needs the nonce. Cloudflare adds its beacon at the edge.
    // React needs eval in development only; some bundled libraries still use it in production.
    sources(
      "script-src 'self'",
      `'nonce-${nonce}'`,
      "'unsafe-eval'",
      'https://static.cloudflareinsights.com',
      'https://synkora.ai'
    ),
    // Inline event handlers (onclick=...) are never allowed, with or without the nonce
    "script-src-attr 'none'",
    // Tailwind and styled components require unsafe-inline for styles
    "style-src 'self' 'unsafe-inline'",
    // Images from self, data URIs, blobs, and any HTTPS source (user avatars etc.);
    // in development also HTTP for local MinIO presigned URLs
    sources("img-src 'self' data: blob: https:", isDev && 'http:'),
    // Generated videos (S3 presigned URLs or provider CDN) play inline in chat
    sources("media-src 'self' blob: https:", isDev && 'http:'),
    "font-src 'self' data:",
    // Restrict where JS can make network requests
    sources(
      "connect-src 'self'",
      apiUrl,
      apiUrl.replace('http', 'ws'),
      // Widget API access, so the embedded widget.js works in any environment
      'https://api.synkora.ai',
      'wss://api.synkora.ai',
      'https://*.sentry.io',
      'https://ingest.sentry.io',
      'https://logs.synkora.ai',
      'https://cloudflareinsights.com',
      options.logsUrl,
      options.sentryHost,
      // S3/MinIO presigned URL uploads go directly from the browser
      isDev && 'http://localhost:9000',
      minio
    ),
    "worker-src 'self' blob:",
    // Document embedding, Office Online and video providers
    sources(
      "frame-src 'self'",
      apiUrl,
      'https://view.officeapps.live.com',
      'https://www.youtube.com',
      'https://www.youtube-nocookie.com',
      'https://player.vimeo.com',
      'https://*.amazonaws.com',
      isDev && 'http://localhost:9000',
      minio
    ),
    "object-src 'none'",
    !options.allowFraming && "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    !isDev && 'upgrade-insecure-requests',
  ]
  return directives.filter(Boolean).join('; ')
}
