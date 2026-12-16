import { render, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const storeTokens = vi.fn()
const fetchUser = vi.fn()

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => '/agents',
}))
vi.mock('@/components/layout/Sidebar', () => ({ Sidebar: () => null }))
vi.mock('@/components/layout/Header', () => ({ Header: () => null }))
vi.mock('@/components/agents/platform-engineer/PlatformEngineerPanel', () => ({ PlatformEngineerPanel: () => null }))
vi.mock('@/components/i18n/useSyncAccountLanguage', () => ({ useSyncAccountLanguage: () => undefined }))
vi.mock('@/lib/hooks/useAuth', () => ({ useAuth: () => ({ user: { id: 'u1' }, isLoading: false }) }))
vi.mock('@/lib/store/authStore', () => ({
  useAuthStore: (select: (state: { fetchUser: () => void }) => unknown) => select({ fetchUser }),
}))
vi.mock('@/lib/auth/secure-storage', () => ({
  secureStorage: {
    migrateFromLocalStorage: vi.fn(),
    storeTokens: (...args: unknown[]) => storeTokens(...args),
  },
}))

import { DashboardShell, dropSamlTokenFragment } from './DashboardShell'

describe('DashboardShell and a token in the URL fragment', () => {
  beforeEach(() => {
    storeTokens.mockClear()
    fetchUser.mockClear()
    window.history.replaceState(null, '', '/agents?tab=1')
  })

  it('never adopts a token from a crafted link as the session', async () => {
    window.history.replaceState(null, '', '/agents?tab=1#saml_token=attacker.jwt.value')

    render(<DashboardShell>content</DashboardShell>)

    await waitFor(() => expect(fetchUser).toHaveBeenCalledTimes(1))
    expect(storeTokens).not.toHaveBeenCalled()
    // the token is also removed from the address bar
    expect(window.location.hash).toBe('')
    expect(window.location.pathname + window.location.search).toBe('/agents?tab=1')
  })

  it('still opens the session (from the refresh cookie) on a normal visit', async () => {
    render(<DashboardShell>content</DashboardShell>)
    await waitFor(() => expect(fetchUser).toHaveBeenCalledTimes(1))
    expect(storeTokens).not.toHaveBeenCalled()
  })

  it('leaves other fragments alone', () => {
    window.history.replaceState(null, '', '/agents#section-2')
    expect(dropSamlTokenFragment()).toBe(false)
    expect(window.location.hash).toBe('#section-2')
  })
})
