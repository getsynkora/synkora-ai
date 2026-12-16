import { render, screen, waitFor } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import en from '../../../messages/en.json'

let query = ''
const toastError = vi.fn()

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(query),
}))
vi.mock('next/link', () => ({
  default: ({ children, href }: { children: React.ReactNode; href: string }) => <a href={href}>{children}</a>,
}))
vi.mock('react-hot-toast', () => ({
  default: Object.assign(vi.fn(), { success: vi.fn(), error: (...args: unknown[]) => toastError(...args) }),
}))
vi.mock('@/lib/hooks/useAuth', () => ({
  useAuth: () => ({ signIn: vi.fn(), isAuthenticated: false, isLoading: false }),
}))
vi.mock('@/lib/auth/secure-storage', () => ({ secureStorage: { storeTokens: vi.fn() } }))
vi.mock('@/components/social-auth', () => ({ SocialLoginButton: () => null }))
vi.mock('@/components/auth/AuthPageFrame', () => ({
  default: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}))

import SignInPage from './page'

const ATTACKER_TEXT = 'Your account is locked. Call +1 555 0100 to restore it.'

async function shownError(search: string): Promise<string> {
  query = search
  toastError.mockClear()
  render(
    <NextIntlClientProvider locale="en" messages={en}>
      <SignInPage />
    </NextIntlClientProvider>
  )
  await waitFor(() => expect(toastError).toHaveBeenCalled())
  return toastError.mock.calls[0][0] as string
}

describe('sign-in page and text from the URL', () => {
  beforeEach(() => {
    document.body.innerHTML = ''
  })

  it.each([
    `login=error&message=${encodeURIComponent(ATTACKER_TEXT)}`,
    `login=error&code=unknown_code&message=${encodeURIComponent(ATTACKER_TEXT)}`,
    `login=error&code=constructor&message=${encodeURIComponent(ATTACKER_TEXT)}`,
    `login=account_exists&message=${encodeURIComponent(ATTACKER_TEXT)}`,
  ])('never shows the message parameter (%s)', async (search) => {
    const message = await shownError(search)
    expect(typeof message).toBe('string')
    expect(message).not.toContain('locked')
    expect(screen.queryByText(ATTACKER_TEXT)).toBeNull()
    expect(document.body.textContent).not.toContain('555 0100')
  })

  it('shows the fixed text for a known code', async () => {
    const message = await shownError(`login=error&code=state_mismatch&message=${encodeURIComponent(ATTACKER_TEXT)}`)
    expect(message).toBe(en.auth.signin.errorStateMismatch)
    expect(document.body.textContent).toContain(en.auth.signin.errorStateMismatch)
  })

  it('explains a refused account link in fixed words', async () => {
    const message = await shownError('login=account_exists')
    expect(message).toMatch(/already exists/)
  })
})
