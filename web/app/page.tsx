import AnimatedNav from '@/components/landing/AnimatedNav'
import AnimatedHero from '@/components/landing/AnimatedHero'
import AnimatedFeatures from '@/components/landing/AnimatedFeatures'
import LandingDemoSection from '@/components/landing/LandingDemoSection'
import LandingMotion from '@/components/landing/LandingMotion'
import AgentsSectionClient from '@/components/landing/AgentsSectionClient'
import PricingPreviewClient from '@/components/landing/PricingPreviewClient'
import CTASectionClient from '@/components/landing/CTASectionClient'
import CountdownPage from '@/components/CountdownPage'
import Link from 'next/link'
import { ShieldCheck, Lock, Users, UserCheck, Server, FileSearch, KeyRound, Fingerprint } from 'lucide-react'

const COMING_SOON = process.env.NEXT_PUBLIC_COMING_SOON === 'true'

import { formatStars } from '@/lib/utils/formatStars'

async function getGitHubStars(): Promise<number | null> {
  try {
    const res = await fetch('https://api.github.com/repos/getsynkora/synkora-ai', {
      next: { revalidate: 3600 },
      headers: { Accept: 'application/vnd.github+json' },
    })
    if (!res.ok) return null
    const data = await res.json()
    return data.stargazers_count ?? null
  } catch {
    return null
  }
}

const integrations = [
  'Slack', 'WhatsApp', 'Microsoft Teams', 'Telegram', 'Discord', 'Gmail', 'Google Drive', 'Notion', 'Jira', 'GitHub',
  'PostgreSQL', 'MCP servers', 'REST API',
]

const steps = [
  {
    title: 'Create an agent',
    desc: 'Define its personality, LLM provider and tools in the web UI or through the API.',
    checks: ['any LLM provider', 'your own keys', 'tools chosen'],
  },
  {
    title: 'Connect your knowledge and tools',
    desc: 'Add knowledge bases, database connections and integrations, so it answers from your data.',
    checks: ['knowledge bases', 'databases', 'integrations'],
  },
  {
    title: 'Test it in the playground',
    desc: 'Talk to the agent and iterate with real-time feedback before anyone else sees it.',
    checks: ['live playground', 'real-time feedback'],
  },
  {
    title: 'Deploy where people already are',
    desc: 'Ship it to Slack, WhatsApp, Teams, a web widget or the REST API.',
    checks: ['Slack', 'WhatsApp', 'Teams', 'web widget', 'REST API'],
  },
]

const security = [
  { icon: UserCheck, title: 'SAML and OIDC single sign-on', desc: 'Sign in with Okta, Azure AD, Google Workspace, or any SAML 2.0 or OIDC provider. Each workspace is kept separate.', big: true },
  { icon: Users, title: 'Roles and permissions', desc: 'Owner, Admin, Editor and custom roles, with overrides per resource.' },
  { icon: FileSearch, title: 'Audit logs', desc: 'A chain-hashed record of every action, exportable to CSV or JSON.' },
  { icon: Fingerprint, title: 'MFA enforcement', desc: 'TOTP two-factor sign-in, enforced across the workspace, with recovery codes.' },
  { icon: Server, title: 'IP allowlisting', desc: 'Keep the console to approved address ranges.' },
  { icon: KeyRound, title: 'Encryption key rotation', desc: 'Rotate keys across every encrypted field with a dry-run first and no downtime.' },
  { icon: Lock, title: 'RS256 and ES256 tokens', desc: 'Asymmetric JWT signing with a JWKS endpoint, so keys rotate without redeploying clients.' },
  { icon: ShieldCheck, title: 'Secret scanning', desc: 'Leaked API keys and credentials in agent inputs are caught, with policies you configure.', wide: true },
]

export default async function LandingPage() {
  const stars = await getGitHubStars()

  if (COMING_SOON) {
    return <CountdownPage />
  }

  return (
    <div className="landing min-h-screen bg-paper text-ink">
      <LandingMotion />
      <AnimatedNav />
      <AnimatedHero />

      <div className="ticker overflow-hidden whitespace-nowrap bg-lime py-[18px] text-[22px] font-semibold tracking-[-0.02em] text-ink max-sm:text-lg" aria-hidden="true">
        <div className="ticker-track">
          {[...integrations, ...integrations].map((name, i) => (
            <span key={i} className="inline-flex items-center gap-9">
              {name}
              <i className="h-2.5 w-2.5 flex-none rounded-full bg-ink" />
            </span>
          ))}
        </div>
      </div>

      <section className="py-[140px] max-lg:py-24">
        <div className="mx-auto w-[min(1180px,calc(100%-48px))]">
          <p data-statement className="max-w-[24em] font-display text-[clamp(26px,3.6vw,46px)] font-medium leading-[1.22] tracking-[-0.03em]">
            AI agents can now answer customers, search your documents and act in your tools. Every one of them touches your data. Synkora runs them in one place: it knows who is asking, decides what each agent may do, keeps your keys encrypted, and records everything that happened.
          </p>
          <div className="mt-[90px] grid border-t border-line sm:grid-cols-2 lg:grid-cols-5">
            {[
              { k: 'MIT', v: 'Open source license' },
              { k: 'SOC 2', v: 'Ready architecture' },
              { k: 'SAML', v: 'and OIDC single sign-on' },
              { k: 'BYOK', v: 'Bring your own LLM keys' },
            ].map((fact, i) => (
              <div key={fact.k} className={`rv py-[30px] pr-8 ${i ? 'lg:border-l lg:border-line lg:pl-8' : ''}`} style={{ '--d': `${i * 0.08}s` } as React.CSSProperties}>
                <b className="font-display text-3xl tracking-[-0.03em]">{fact.k}</b>
                <p className="mt-2.5 text-[15.5px] text-ink-soft">{fact.v}</p>
              </div>
            ))}
            <a
              href="https://github.com/getsynkora/synkora-ai"
              target="_blank"
              rel="noopener noreferrer"
              className="rv group py-[30px] pr-8 lg:border-l lg:border-line lg:pl-8"
              style={{ '--d': '0.32s' } as React.CSSProperties}
            >
              <b className="font-display text-3xl tracking-[-0.03em]">{stars !== null ? formatStars(stars) : 'GitHub'}</b>
              <p className="mt-2.5 text-[15.5px] text-ink-soft underline decoration-lime decoration-2 underline-offset-4 group-hover:text-ink">
                Stars on GitHub
              </p>
            </a>
          </div>
        </div>
      </section>

      <LandingDemoSection />

      <AnimatedFeatures />

      <section className="border-y border-line bg-cream py-[130px] max-lg:py-24">
        <div className="mx-auto w-[min(1180px,calc(100%-48px))]">
          <h2 className="rv max-w-[16em] font-display text-[clamp(32px,4.6vw,60px)] font-semibold leading-[1.05] tracking-[-0.025em]">
            From an idea to a deployed agent, in four steps.
          </h2>
          <div className="relative mt-20 pl-[90px] max-lg:pl-16">
            <div className="absolute bottom-2.5 left-[27px] top-2.5 w-0.5 bg-line max-lg:left-[22px]" aria-hidden="true">
              <span data-timeline className="timeline-fill block h-full w-full bg-lime" />
            </div>
            {steps.map((step, i) => (
              <article key={step.title} className="relative grid items-center gap-10 pb-14 pt-9 max-lg:gap-[22px] lg:grid-cols-[1.1fr_1fr]">
                <div className="absolute -left-[90px] top-[38px] grid h-14 w-14 place-items-center rounded-full bg-ink font-mono text-[15px] font-bold text-lime max-lg:-left-16 max-lg:h-[46px] max-lg:w-[46px]">
                  {String(i + 1).padStart(2, '0')}
                </div>
                <div className="rv">
                  <h3 className="font-display text-[clamp(24px,2.8vw,34px)] font-semibold leading-[1.15] tracking-[-0.03em]">{step.title}</h3>
                  <p className="mt-3.5 max-w-[46ch] text-ink-soft">{step.desc}</p>
                </div>
                <div className="rv flex flex-wrap gap-2.5" style={{ '--d': '0.12s' } as React.CSSProperties}>
                  {step.checks.map((c) => (
                    <span key={c} className="inline-flex items-center rounded-full border border-line bg-paper px-3.5 py-2 text-[13px] font-medium">
                      {c}
                    </span>
                  ))}
                </div>
              </article>
            ))}
          </div>
          <Link href="/how-it-works" className="inline-flex items-center gap-2 font-semibold underline decoration-lime decoration-2 underline-offset-4">
            See the full walkthrough
          </Link>
        </div>
      </section>

      <section className="bg-ink py-[140px] text-paper max-lg:py-24">
        <div className="mx-auto w-[min(1180px,calc(100%-48px))]">
          <div className="max-w-[760px]">
            <h2 className="rv font-display text-[clamp(32px,4.6vw,60px)] font-semibold leading-[1.05] tracking-[-0.025em]">
              Security built in, not bolted on.
            </h2>
            <p className="rv mt-[18px] max-w-[54ch] text-lg text-paper-dim">
              Every control your security team will ask for, available out of the box.
            </p>
          </div>
          <div className="mt-[70px] grid gap-[18px] sm:grid-cols-2 lg:grid-cols-4">
            {security.map((item, i) => (
              <article
                key={item.title}
                className={`rv rounded-3xl border border-white/10 p-[30px] transition-colors hover:border-lime ${
                  item.big
                    ? 'flex min-h-[380px] flex-col justify-end bg-bark sm:col-span-2 lg:row-span-2'
                    : item.wide
                      ? 'bg-night sm:col-span-2 lg:col-span-4'
                      : 'bg-night'
                }`}
                style={{ '--d': `${(i % 4) * 0.06}s` } as React.CSSProperties}
              >
                {!item.big && <item.icon className="mb-3 h-6 w-6 text-lime" strokeWidth={1.6} aria-hidden="true" />}
                <h3 className={`font-display font-semibold tracking-[-0.02em] ${item.big ? 'text-[34px] leading-[1.1]' : 'text-[21px]'}`}>{item.title}</h3>
                <p className="mt-3 text-[15.5px] text-blush">{item.desc}</p>
              </article>
            ))}
          </div>
          <a href="/docs/security" className="mt-12 inline-flex items-center gap-2 font-semibold text-leaf-wash underline decoration-lime decoration-2 underline-offset-4 hover:text-paper">
            Security documentation
          </a>
        </div>
      </section>

      <section className="py-[130px] max-lg:py-24">
        <div className="mx-auto grid w-[min(1180px,calc(100%-48px))] items-center gap-12 lg:grid-cols-[minmax(0,5fr)_minmax(0,7fr)]">
          <div className="rv">
            <h2 className="font-display text-[clamp(30px,3.4vw,46px)] font-semibold leading-[1.05] tracking-[-0.025em]">
              Your infrastructure. Your data. Your rules.
            </h2>
            <p className="mt-5 text-ink-soft">
              Run Synkora on your own servers with Docker. No data leaves your environment. Use your own PostgreSQL, Redis and S3-compatible storage. MIT licensed, with no usage fees and no phone-home.
            </p>
            <div className="mt-8 flex flex-wrap gap-3">
              <a href="/docs" className="inline-flex items-center gap-2 rounded-full bg-ink px-[18px] py-2.5 text-sm font-semibold text-paper transition-colors hover:bg-bark">
                Self-host docs
              </a>
              <a
                href="https://github.com/getsynkora/synkora-ai"
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-2 rounded-full border border-taupe px-[18px] py-2.5 text-sm font-semibold transition-colors hover:bg-sand"
              >
                View on GitHub
              </a>
            </div>
          </div>
          <pre className="rv m-0 overflow-x-auto rounded-2xl bg-ink p-6 font-mono text-[13px] leading-[1.7] text-leaf-wash" style={{ '--d': '0.1s' } as React.CSSProperties}>
            <code>{`# Clone the repository
git clone https://github.com/getsynkora/synkora-ai
cd synkora-ai

# Copy the environment file and start
cp .env.example .env
docker-compose up -d

`}<span className="text-lime">✓</span>{` Running at http://localhost:3005`}</code>
          </pre>
        </div>
      </section>

      <AgentsSectionClient />

      <section className="border-y border-line bg-cream py-[130px] max-lg:py-24">
        <div className="mx-auto w-[min(1180px,calc(100%-48px))]">
          <div className="rv max-w-[760px]">
            <h2 className="font-display text-[clamp(32px,4.6vw,60px)] font-semibold leading-[1.05] tracking-[-0.025em]">Platform, not a framework.</h2>
            <p className="mt-[18px] max-w-[54ch] text-lg text-ink-soft">
              Frameworks give you building blocks. Synkora gives you the whole platform: deployed, monitored and ready to use.
            </p>
          </div>

          <div className="mt-14 grid gap-6 md:grid-cols-3">
            {[
              {
                name: 'LangChain / CrewAI',
                tag: 'Framework',
                points: ['Python code only', 'No web UI', 'No deployment infrastructure', 'No multi-tenancy', 'No SSO or audit logs', 'You build everything yourself'],
              },
              {
                name: 'Synkora',
                tag: 'Platform',
                points: ['Web UI and REST API', 'Multi-tenant workspaces', 'Deploy to 6+ channels', 'SAML / OIDC SSO and RBAC', 'Audit logs and IP allowlist', 'Self-host or cloud, MIT license'],
                cta: 'Get started free',
              },
              {
                name: 'Flowise',
                tag: 'Visual builder',
                points: ['Drag-and-drop UI', 'Single-user, local-first', 'Good for prototyping', 'Not built for production teams', 'No SSO or audit logs', 'No multi-tenancy'],
              },
            ].map((col, i) => (
              <div
                key={col.name}
                className={`rv rounded-[20px] border p-7 ${col.cta ? 'border-ink bg-ink text-paper' : 'border-line bg-paper'}`}
                style={{ '--d': `${i * 0.08}s` } as React.CSSProperties}
              >
                <div className="mb-5 flex items-center justify-between gap-3">
                  <h3 className="font-display text-xl font-semibold tracking-[-0.02em]">{col.name}</h3>
                  <span className={`rounded-full px-2.5 py-1 text-xs font-semibold ${col.cta ? 'bg-lime text-ink' : 'bg-leaf-wash text-ink'}`}>
                    {col.tag}
                  </span>
                </div>
                <ul className="mb-6 space-y-2.5">
                  {col.points.map((p) => (
                    <li key={p} className={`flex items-start gap-2.5 text-[15px] ${col.cta ? 'text-paper-dim' : 'text-ink-soft'}`}>
                      <span className={`mt-[7px] h-2 w-2 flex-none rounded-full ${col.cta ? 'bg-lime' : 'bg-taupe'}`} aria-hidden="true" />
                      {p}
                    </li>
                  ))}
                </ul>
                {col.cta && (
                  <Link
                    href="https://app.synkora.ai/signup"
                    className="block w-full rounded-full bg-lime px-4 py-3 text-center text-sm font-semibold text-ink transition-colors hover:bg-lime-hover"
                  >
                    {col.cta}
                  </Link>
                )}
              </div>
            ))}
          </div>

          <Link href="/alternatives" className="mt-10 inline-flex items-center gap-2 text-sm font-semibold underline decoration-lime decoration-2 underline-offset-4">
            See detailed comparisons
          </Link>
        </div>
      </section>

      <PricingPreviewClient />
      <CTASectionClient stars={stars} />
    </div>
  )
}
