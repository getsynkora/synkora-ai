import { describe, expect, it } from 'vitest'
import { buildPageCsp, createNonce } from './csp'

const base = { nonce: 'abc123', isDev: false, apiUrl: 'https://api.example.com' }

function directive(csp: string, name: string): string {
  return csp.split('; ').find((d) => d.startsWith(`${name} `) || d === name) || ''
}

describe('buildPageCsp', () => {
  it('lets inline scripts run only with the nonce', () => {
    const scripts = directive(buildPageCsp(base), 'script-src')
    expect(scripts).toContain("'nonce-abc123'")
    expect(scripts).not.toContain("'unsafe-inline'")
  })

  it('refuses inline event handlers, plugins and foreign base tags', () => {
    const csp = buildPageCsp(base)
    expect(directive(csp, 'script-src-attr')).toBe("script-src-attr 'none'")
    expect(directive(csp, 'object-src')).toBe("object-src 'none'")
    expect(directive(csp, 'base-uri')).toBe("base-uri 'self'")
  })

  it('forbids framing except where a page is allowed to be framed', () => {
    expect(buildPageCsp(base)).toContain("frame-ancestors 'none'")
    expect(buildPageCsp({ ...base, allowFraming: true })).not.toContain('frame-ancestors')
  })

  it('allows the API and its websocket for connections', () => {
    const connect = directive(buildPageCsp(base), 'connect-src')
    expect(connect).toContain('https://api.example.com')
    expect(connect).toContain('wss://api.example.com')
  })

  it('allows plain HTTP images and local storage only in development', () => {
    expect(directive(buildPageCsp(base), 'img-src')).not.toContain('http:')
    expect(buildPageCsp(base)).toContain('upgrade-insecure-requests')
    const dev = buildPageCsp({ ...base, isDev: true })
    expect(directive(dev, 'img-src')).toContain('http:')
    expect(dev).not.toContain('upgrade-insecure-requests')
  })
})

describe('createNonce', () => {
  it('is different on every call and long enough to be unguessable', () => {
    const a = createNonce()
    const b = createNonce()
    expect(a).not.toBe(b)
    expect(atob(a).length).toBeGreaterThanOrEqual(16)
  })
})
