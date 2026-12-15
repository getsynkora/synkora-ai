import '../styles/globals.css'
import { connection } from 'next/server'
import { Toaster } from 'react-hot-toast'
import { SecurityInit } from '../components/common/SecurityInit'

export const metadata = {
  metadataBase: new URL(process.env.NEXT_PUBLIC_APP_URL || 'https://synkora.ai'),
  title: 'Synkora – Enterprise AI Agent Platform',
  description: 'The open-source enterprise AI agent platform with SAML/OIDC SSO, RBAC, audit logs, IP allowlist, and encryption key rotation. Self-host on your infrastructure, MIT licensed.',
  openGraph: {
    title: 'Synkora – Enterprise AI Agent Platform',
    description: 'The open-source enterprise AI agent platform with SAML/OIDC SSO, RBAC, audit logs, IP allowlist, and encryption key rotation. Self-host on your infrastructure, MIT licensed.',
    type: 'website',
    siteName: 'Synkora',
    images: [{ url: '/images/og-share-2026-11.png', width: 1200, height: 630, alt: 'Synkora – Enterprise AI Agent Platform' }],
  },
  twitter: {
    card: 'summary_large_image',
    title: 'Synkora – Enterprise AI Agent Platform',
    description: 'The open-source enterprise AI agent platform with SAML/OIDC SSO, RBAC, audit logs, IP allowlist, and encryption key rotation. Self-host on your infrastructure, MIT licensed.',
    images: ['/images/og-share-2026-11.png'],
  },
}

const jsonLd = {
  '@context': 'https://schema.org',
  '@type': 'SoftwareApplication',
  name: 'Synkora',
  applicationCategory: 'DeveloperApplication',
  operatingSystem: 'Web',
  description: 'Open-source enterprise AI agent platform with SAML/OIDC SSO, RBAC, audit logs, and full self-hosting. MIT licensed.',
  url: 'https://synkora.ai',
  softwareVersion: 'latest',
  license: 'https://opensource.org/licenses/MIT',
  offers: {
    '@type': 'Offer',
    price: '0',
    priceCurrency: 'USD',
    description: 'Free tier available. Self-hostable.',
  },
}

export default async function RootLayout({
  children,
}: {
  children: React.ReactNode
}) {
  // Render per request: the script nonce in the Content-Security-Policy is new for every
  // response, and a page built ahead of time would carry scripts without it.
  await connection()

  return (
    <html lang="en">
      <body className="font-sans" suppressHydrationWarning>
        <script
          type="application/ld+json"
          dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
        />
        <script
          type="application/ld+json"
          dangerouslySetInnerHTML={{ __html: JSON.stringify({
            '@context': 'https://schema.org',
            '@type': 'WebSite',
            name: 'Synkora',
            url: 'https://synkora.ai',
            potentialAction: {
              '@type': 'SearchAction',
              target: { '@type': 'EntryPoint', urlTemplate: 'https://synkora.ai/alternatives?q={search_term_string}' },
              'query-input': 'required name=search_term_string',
            },
          }) }}
        />
        <SecurityInit />
        {children}
        <Toaster 
          position="top-right"
          toastOptions={{
            // The gateway's toast: a pale sheet, a thin border in the toast's colour, a soft shadow
            style: {
              background: 'rgb(var(--cream))',
              color: 'rgb(var(--ink))',
              border: '1px solid rgb(var(--line))',
              padding: '16px 18px',
              borderRadius: '12px',
              fontWeight: '500',
              boxShadow: '0 18px 48px -12px rgb(var(--ink) / 0.3)',
            },
            success: {
              duration: 4000,
              style: { border: '1px solid rgb(var(--leaf))' },
              iconTheme: { primary: 'rgb(var(--leaf))', secondary: 'rgb(var(--cream))' },
            },
            error: {
              duration: 5000,
              style: { border: '1px solid rgb(var(--danger))' },
              iconTheme: { primary: 'rgb(var(--danger))', secondary: 'rgb(var(--cream))' },
            },
            loading: {
              iconTheme: { primary: 'rgb(var(--ink))', secondary: 'rgb(var(--lime))' },
            },
          }}
        />
      </body>
    </html>
  )
}
