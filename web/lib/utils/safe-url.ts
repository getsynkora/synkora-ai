/**
 * URL safety helpers for values that come from query strings or LLM output.
 */

/**
 * Return `target` only if it is a same-origin in-app path, otherwise `fallback`.
 * Accepts relative paths ("/agents?x=1") and absolute URLs on the current origin
 * (returned as path + search + hash). Rejects protocol-relative ("//evil"),
 * backslash tricks ("/\evil"), control characters and any other scheme.
 */
export function safeRedirect(target: string | null | undefined, fallback: string): string {
  if (!target) return fallback
  if (/[\\\u0000-\u001f\u007f]/.test(target)) return fallback

  if (target.startsWith('/')) {
    return target.startsWith('//') ? fallback : target
  }

  // Absolute URL: allow only the current origin (e.g. extension-auth passes window.location.href)
  if (typeof window === 'undefined') return fallback
  try {
    const url = new URL(target)
    if (url.origin !== window.location.origin) return fallback
    const path = `${url.pathname}${url.search}${url.hash}`
    return path.startsWith('/') && !path.startsWith('//') ? path : fallback
  } catch {
    return fallback
  }
}

/**
 * Return `value` only if it is an absolute http(s) URL, otherwise null. Use before
 * window.open / iframe src / href with URLs that come from stored or tenant data, so
 * `javascript:` and `data:` URLs never run in the app origin.
 */
export function safeHttpUrl(value: string | null | undefined): string | null {
  if (!value) return null
  const trimmed = value.trim()
  if (/[\\\u0000-\u001f\u007f]/.test(trimmed)) return null
  try {
    const url = new URL(trimmed)
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.href : null
  } catch {
    return null
  }
}

function hostOf(value: string | undefined): string | null {
  if (!value) return null
  try {
    return new URL(value).host
  } catch {
    return null
  }
}

/**
 * Hosts whose images may be loaded automatically in chat: our API, the public
 * MinIO/S3 endpoint, and any extra storage/CDN hosts in NEXT_PUBLIC_TRUSTED_IMAGE_HOSTS
 * (comma-separated hosts, e.g. "my-bucket.s3.us-east-1.amazonaws.com,cdn.example.com").
 */
const TRUSTED_IMAGE_HOSTS = new Set(
  [
    hostOf(process.env.NEXT_PUBLIC_API_URL),
    hostOf(process.env.NEXT_PUBLIC_MINIO_PUBLIC_URL),
    ...(process.env.NEXT_PUBLIC_TRUSTED_IMAGE_HOSTS || '').split(',').map((h) => h.trim().toLowerCase()),
    process.env.NODE_ENV === 'development' ? 'localhost:9000' : null,
  ].filter((h): h is string => !!h)
)

/**
 * True if an image URL can be loaded without user interaction. Untrusted hosts must
 * be click-to-load so prompt-injected markdown can't exfiltrate data via the image URL.
 */
export function isTrustedImageUrl(src: string): boolean {
  if (!src) return false
  if (/^(data:image\/|blob:)/i.test(src)) return true
  if (typeof window === 'undefined') return false
  // Browsers read "/\\evil.com" and "/<TAB>/evil.com" as protocol-relative
  if (/[\\\u0000-\u001f\u007f]/.test(src)) return false
  try {
    const url = new URL(src, window.location.href)
    if (url.origin === window.location.origin) return true
    return (url.protocol === 'https:' || url.protocol === 'http:') && TRUSTED_IMAGE_HOSTS.has(url.host)
  } catch {
    return false
  }
}

/** Hostname to show on a click-to-load placeholder. */
export function imageHost(src: string): string {
  try {
    return new URL(src).host
  } catch {
    return src.slice(0, 60)
  }
}
