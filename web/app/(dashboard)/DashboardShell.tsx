'use client'

import { useEffect, useState } from 'react'
import { useRouter, usePathname } from 'next/navigation'
import { Sidebar } from '@/components/layout/Sidebar'
import { Header } from '@/components/layout/Header'
import { useAuth } from '@/lib/hooks/useAuth'
import { useAuthStore } from '@/lib/store/authStore'
import { secureStorage } from '@/lib/auth/secure-storage'
import { useSyncAccountLanguage } from '@/components/i18n/useSyncAccountLanguage'
import { PlatformEngineerPanel } from '@/components/agents/platform-engineer/PlatformEngineerPanel'

/** Remove a `#saml_token=...` fragment from the address bar without reading the token. */
export function dropSamlTokenFragment(): boolean {
  if (!/[#&]saml_token=/.test(window.location.hash)) return false
  window.history.replaceState(null, '', window.location.pathname + window.location.search)
  return true
}

export function DashboardShell({
  children,
}: {
  children: React.ReactNode
}) {
  const { user, isLoading } = useAuth()
  useSyncAccountLanguage(user?.interface_language)
  const fetchUser = useAuthStore((state) => state.fetchUser)
  const router = useRouter()
  const pathname = usePathname()
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false)

  // Single session initialization point — runs once for the entire dashboard.
  // Keeping fetchUser() here (not in useAuth) prevents Header, Sidebar, and
  // other consumers from each firing a separate /me request on mount.
  useEffect(() => {
    if (typeof window !== 'undefined') {
      secureStorage.migrateFromLocalStorage()

      // SECURITY: a token in the URL fragment is never used as the session. Anyone can craft a
      // link with their own token in it, which would put this browser into their workspace.
      // A real SAML sign-in also sets the HttpOnly refresh cookie, which a link cannot do, and
      // fetchUser() opens the session from that cookie.
      dropSamlTokenFragment()

      fetchUser()
    }
     
  }, [])

  useEffect(() => {
    if (!isLoading && !user) {
      // Store the current path to redirect back after login
      const redirectUrl = encodeURIComponent(pathname)
      router.push(`/signin?redirect=${redirectUrl}`)
    }
  }, [user, isLoading, router, pathname])

  if (isLoading) {
    return (
      <div className="dashboard-app min-h-screen flex items-center justify-center">
        <div className="text-center">
          <div className="mx-auto h-12 w-12 motion-safe:animate-spin rounded-full border-b-2 border-ink"></div>
          <p className="mt-4 text-ink-soft">Loading…</p>
        </div>
      </div>
    )
  }

  if (!user) {
    return null
  }

  return (
    <div className="dashboard-app flex h-screen overflow-hidden">
      <Sidebar
        mobileOpen={mobileMenuOpen}
        onMobileClose={() => setMobileMenuOpen(false)}
      />
      <div className="flex-1 flex flex-col overflow-hidden min-w-0">
        <Header onMobileMenuToggle={() => setMobileMenuOpen(true)} />
        <main className="flex-1 overflow-y-auto">
          {children}
        </main>
      </div>
      <PlatformEngineerPanel />
    </div>
  )
}
