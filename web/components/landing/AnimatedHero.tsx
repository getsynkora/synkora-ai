import Link from 'next/link'

const delay = (d: string) => ({ '--d': d }) as React.CSSProperties

// Channels on the left send messages through Synkora, which calls your data and tools on the right.
const channels = [
  { label: 'Slack', y: 110 },
  { label: 'WhatsApp', y: 220 },
  { label: 'Web widget', y: 330 },
]
const tools = [
  { label: 'Knowledge', y: 110 },
  { label: 'Your APIs', y: 220 },
  { label: 'MCP tools', y: 330 },
]
const inWires = ['M120 110H250', 'M120 220H250', 'M120 330H250']
const outWires = ['M350 220C400 220 410 110 480 110', 'M350 220H480', 'M350 220C400 220 410 330 480 330']

/** The gateway's hero: dark forest, lines that rise into place, and a diagram that keeps running. */
export default function AnimatedHero() {
  return (
    <section className="landing relative overflow-hidden bg-ink pb-[110px] pt-[150px] text-paper max-lg:pb-20 max-lg:pt-[130px]">
      <div className="mx-auto grid w-[min(1180px,calc(100%-48px))] items-center gap-6 max-lg:gap-14 lg:grid-cols-[1.05fr_1fr]">
        <div className="min-w-0">
          <h1
            className="font-display text-[clamp(40px,5.2vw,74px)] font-semibold leading-none tracking-[-0.025em]"
            aria-label="The enterprise AI platform your team controls."
            style={{ overflowWrap: 'break-word', minWidth: 0 }}
          >
            <span className="hero-line" aria-hidden="true"><span style={delay('0.1s')}>The enterprise</span></span>
            <span className="hero-line" aria-hidden="true"><span style={delay('0.2s')}>AI platform</span></span>
            <span className="hero-line" aria-hidden="true"><span style={delay('0.3s')} className="text-lime">your team</span></span>
            <span className="hero-line" aria-hidden="true"><span style={delay('0.4s')}>controls.</span></span>
          </h1>
          <p className="rise mt-7 max-w-[46ch] text-[19px] leading-relaxed text-paper-dim" style={delay('0.5s')}>
            Secure, auditable AI agents, on your infrastructure and under your rules.
          </p>
          <div className="rise mt-[34px] flex flex-wrap gap-3" style={delay('0.62s')}>
            <Link
              href="https://app.synkora.ai/signup"
              className="inline-flex items-center gap-2 rounded-full bg-lime px-[26px] py-[15px] text-base font-semibold text-ink transition-colors hover:bg-lime-hover"
            >
              Start building free
            </Link>
            <a
              href="mailto:enterprise@synkora.ai"
              className="inline-flex items-center gap-2 rounded-full border border-white/30 px-[26px] py-[15px] text-base font-semibold text-paper transition-colors hover:bg-white/10"
            >
              Talk to sales
            </a>
          </div>
        </div>

        <div className="rise relative min-w-0" style={delay('0.4s')}>
          <svg
            viewBox="0 0 600 440"
            className="block h-auto w-full overflow-visible"
            role="img"
            aria-label="Messages from Slack, WhatsApp and your web widget go through Synkora, which answers from your knowledge, APIs and MCP tools"
          >
            <g fill="none" className="stroke-clay" strokeWidth="1.5" strokeDasharray="4 7">
              {[...inWires, ...outWires].map((d) => <path key={d} d={d} />)}
            </g>
            <g className="fill-night stroke-clay" strokeWidth="1.5">
              {[...channels.map((c) => ({ x: 20, y: c.y })), ...tools.map((t) => ({ x: 480, y: t.y }))].map((n) => (
                <rect key={`${n.x}-${n.y}`} x={n.x} y={n.y - 28} width="100" height="56" rx="12" />
              ))}
            </g>
            <g fontFamily="ui-monospace, Menlo, monospace" fontSize="13" className="fill-leaf-wash" textAnchor="middle">
              {channels.map((c) => <text key={c.label} x="70" y={c.y + 5}>{c.label}</text>)}
              {tools.map((t) => <text key={t.label} x="530" y={t.y + 5}>{t.label}</text>)}
            </g>
            <rect className="hero-ring stroke-lime" x="240" y="150" width="120" height="140" rx="22" fill="none" strokeWidth="1.5" opacity=".5" />
            <rect className="fill-lime" x="250" y="160" width="100" height="120" rx="18" />
            <path className="fill-ink" d="M300 188l30 11v22c0 17-12 29-30 35-18-6-30-18-30-35v-22z" />
            <path className="stroke-lime" d="M287 222l9 9 18-20" fill="none" strokeWidth="5" strokeLinecap="round" strokeLinejoin="round" />
            <g className="fill-lime">
              {inWires.map((d, i) => (
                <circle key={d} className="packet" r="6" style={{ offsetPath: `path('${d}')`, ...delay(`${i * 0.55}s`) }} />
              ))}
            </g>
            <g className="fill-leaf-wash">
              {outWires.map((d, i) => (
                <circle key={d} className="packet" r="5" style={{ offsetPath: `path('${d}')`, ...delay(`${0.9 + i * 0.55}s`) }} />
              ))}
            </g>
          </svg>
          {[
            { text: 'Single sign-on with your identity provider', pos: 'left-[16%] top-0' },
            { text: 'Keys encrypted at rest', pos: 'bottom-[-3%] right-[4%]' },
            { text: 'Every action audited', pos: 'bottom-[-3%] left-[4%]' },
          ].map((chip) => (
            <span
              key={chip.text}
              className={`absolute ${chip.pos} hidden whitespace-nowrap rounded-full border border-lime/40 bg-ink px-3.5 py-2 text-[13px] font-medium text-leaf-wash sm:inline-block`}
            >
              {chip.text}
            </span>
          ))}
        </div>
      </div>
    </section>
  )
}
