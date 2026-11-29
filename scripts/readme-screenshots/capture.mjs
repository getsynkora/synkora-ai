// Retakes the README screenshots (web/public/images/screenshot-*.png) from a running Synkora.
//
//   cd scripts/readme-screenshots && npm install
//   SYNKORA_EMAIL=you@example.com SYNKORA_PASSWORD='…' SYNKORA_AGENT=<agent slug> npm run capture
//
// Optional: SYNKORA_URL (default https://synkora.ai), OUT_DIR (default web/public/images),
// CHROME_PATH (default: Google Chrome on macOS). Sign in with an account that has real agents and activity:
// the screenshots show whatever that account sees. The password is read from the environment and never written.
import { mkdirSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import puppeteer from 'puppeteer-core'

const here = dirname(fileURLToPath(import.meta.url))
const BASE = (process.env.SYNKORA_URL || 'https://synkora.ai').replace(/\/$/, '')
const OUT = resolve(process.env.OUT_DIR || resolve(here, '../../web/public/images'))
const EMAIL = process.env.SYNKORA_EMAIL
const PASSWORD = process.env.SYNKORA_PASSWORD
const AGENT = process.env.SYNKORA_AGENT
const CHROME = process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'

if (!EMAIL || !PASSWORD || !AGENT) {
  console.error('Set SYNKORA_EMAIL, SYNKORA_PASSWORD and SYNKORA_AGENT (the slug of an agent to show).')
  process.exit(1)
}

// file name in web/public/images -> what it shows
const SHOTS = [
  { file: 'screenshot-hero.png', path: '/', signedIn: false },
  { file: 'screenshot-overview.png', path: '/how-it-works', signedIn: false },
  { file: 'screenshot-dashboard-full.png', path: '/dashboard', sidebarOpen: true },
  { file: 'screenshot-dashboard.png', path: '/dashboard' },
  { file: 'screenshot-agents.png', path: '/agents' },
  { file: 'screenshot-agent-detail.png', path: `/agents/${AGENT}/view` },
  { file: 'screenshot-agent-chat.png', path: `/agents/${AGENT}/chat` },
  { file: 'screenshot-autonomous-mode.png', path: `/agents/${AGENT}/autonomous` },
  { file: 'screenshot-platform-engineer.png', path: '/platform-engineer' },
]

const settle = (ms) => new Promise((r) => setTimeout(r, ms))

mkdirSync(OUT, { recursive: true })
const browser = await puppeteer.launch({
  executablePath: CHROME,
  headless: 'new',
  args: ['--hide-scrollbars', '--force-prefers-reduced-motion'],
  defaultViewport: { width: 1600, height: 960, deviceScaleFactor: 2 },
})
const page = await browser.newPage()

async function signIn() {
  await page.goto(`${BASE}/signin`, { waitUntil: 'networkidle2', timeout: 120000 })
  await page.type('input[type="email"]', EMAIL)
  await page.type('input[type="password"]', PASSWORD)
  await Promise.all([
    page.waitForNavigation({ waitUntil: 'networkidle2', timeout: 120000 }).catch(() => {}),
    page.click('button[type="submit"]'),
  ])
  if (new URL(page.url()).pathname.startsWith('/signin')) throw new Error('Sign-in failed: check the email and password')
}

let failed = 0
for (const shot of SHOTS.filter((s) => s.signedIn === false)) {
  await page.goto(BASE + shot.path, { waitUntil: 'networkidle2', timeout: 120000 })
  await settle(2500)
  await page.screenshot({ path: resolve(OUT, shot.file) })
  console.log('saved', shot.file)
}

await signIn()
for (const shot of SHOTS.filter((s) => s.signedIn !== false)) {
  await page.goto(BASE + shot.path, { waitUntil: 'networkidle2', timeout: 120000 })
  if (new URL(page.url()).pathname.startsWith('/signin')) {
    await signIn()
    await page.goto(BASE + shot.path, { waitUntil: 'networkidle2', timeout: 120000 })
  }
  await settle(2500)
  if (new URL(page.url()).pathname !== shot.path) {
    console.error(`skipped ${shot.file}: ${shot.path} opened ${page.url()}`)
    failed++
    continue
  }
  if (shot.sidebarOpen) {
    await page.hover('div.h-screen.flex.flex-col.bg-ink').catch(() => {})
    await settle(800)
  } else {
    await page.mouse.move(1500, 600)
    await settle(500)
  }
  await page.screenshot({ path: resolve(OUT, shot.file) })
  console.log('saved', shot.file)
}

await browser.close()
console.log(failed ? `${failed} screenshot(s) skipped` : `all ${SHOTS.length} screenshots saved in ${OUT}`)
process.exit(failed ? 1 : 0)
