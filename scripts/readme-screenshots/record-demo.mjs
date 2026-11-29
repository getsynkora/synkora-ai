// Records the landing page demo video (web/public/demo_video.mp4): the landing page, the agents and a chat.
//
//   cd scripts/readme-screenshots && npm install
//   SYNKORA_EMAIL=… SYNKORA_PASSWORD='…' SYNKORA_AGENT=<agent slug> node record-demo.mjs
//
// Sign-in happens before recording starts, so credentials never appear on camera. The sidebar stays collapsed
// (expanded, it shows the account's email). The chat step sends one question, creating one conversation.
// Needs ffmpeg on PATH. Optional: SYNKORA_URL, OUT_FILE, CHROME_PATH, CHAT_QUESTION.
import { execFileSync } from 'node:child_process'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import puppeteer from 'puppeteer-core'

const here = dirname(fileURLToPath(import.meta.url))
const BASE = (process.env.SYNKORA_URL || 'https://synkora.ai').replace(/\/$/, '')
const OUT = resolve(process.env.OUT_FILE || resolve(here, '../../web/public/demo_video.mp4'))
const { SYNKORA_EMAIL: EMAIL, SYNKORA_PASSWORD: PASSWORD, SYNKORA_AGENT: AGENT } = process.env
const QUESTION = process.env.CHAT_QUESTION || 'What can you help me with?'
const CHROME = process.env.CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
if (!EMAIL || !PASSWORD || !AGENT) {
  console.error('Set SYNKORA_EMAIL, SYNKORA_PASSWORD and SYNKORA_AGENT.')
  process.exit(1)
}

const W = 1440
const H = 900
const wait = (ms) => new Promise((r) => setTimeout(r, ms))

const browser = await puppeteer.launch({
  executablePath: CHROME,
  headless: 'new',
  args: ['--hide-scrollbars'],
  defaultViewport: { width: W, height: H, deviceScaleFactor: 1 },
})
const page = await browser.newPage()

// Off camera: sign in, so the session is ready
await page.goto(`${BASE}/signin`, { waitUntil: 'networkidle2', timeout: 120000 })
await page.type('input[type="email"]', EMAIL)
await page.type('input[type="password"]', PASSWORD)
await Promise.all([
  page.waitForNavigation({ waitUntil: 'networkidle2', timeout: 120000 }).catch(() => {}),
  page.click('button[type="submit"]'),
])
if (new URL(page.url()).pathname.startsWith('/signin')) throw new Error('Sign-in failed')

// Open the landing page before recording, so the first frame is the page and not a blank tab
await page.goto(BASE + '/', { waitUntil: 'networkidle2', timeout: 120000 })
await page.evaluate(() => window.scrollTo(0, 0))
await page.reload({ waitUntil: 'networkidle2' })

const work = mkdtempSync(join(tmpdir(), 'synkora-demo-'))
const raw = join(work, 'raw.webm')
const recorder = await page.screencast({ path: raw })


async function glide(to, ms) {
  // an eased scroll the camera can follow
  await page.evaluate(
    async (target, duration) => {
      const start = window.scrollY
      const t0 = performance.now()
      await new Promise((done) => {
        const step = (now) => {
          const p = Math.min(1, (now - t0) / duration)
          const e = p < 0.5 ? 2 * p * p : 1 - Math.pow(-2 * p + 2, 2) / 2
          window.scrollTo(0, start + (target - start) * e)
          p < 1 ? requestAnimationFrame(step) : done()
        }
        requestAnimationFrame(step)
      })
    },
    to,
    ms
  )
}

// Scroll the landing page to a section by its heading, skipping the demo section (it plays the old video)
async function glideTo(selector, ms) {
  const y = await page.evaluate((sel) => {
    const el = sel.startsWith('text:')
      ? [...document.querySelectorAll('h2')].find((h) => h.textContent.includes(sel.slice(5)))
      : document.querySelector(sel)
    return el ? el.getBoundingClientRect().top + window.scrollY - 140 : null
  }, selector)
  if (y !== null) await glide(y, ms)
}

// Wait until nothing on screen says it is loading, so the camera never holds on a half-drawn page
async function settled() {
  await page
    .waitForFunction(() => !/Loading/.test(document.querySelector('main')?.innerText || document.body.innerText), {
      timeout: 6000,
      polling: 200,
    })
    .catch(() => {})
  await wait(400)
}

// Move like a person: click the sidebar link when there is one, else open the address
async function visit(path, hold) {
  const t0 = Date.now()
  const link = await page.$(`a[href="${path}"]`)
  if (link) {
    // Next.js routes on the client, so wait for the address to change rather than for a page load
    await link.click().catch(() => {})
    await page.waitForFunction((p) => location.pathname === p, { timeout: 3000 }, path).catch(() => {})
    await page.waitForNetworkIdle({ idleTime: 500, timeout: 2500 }).catch(() => {})
  }
  // a hidden or covered link does not navigate: open the address instead
  if (new URL(page.url()).pathname !== path) {
    // some pages keep a connection open (streams, polling), so do not wait for the network to go quiet
    await page.goto(BASE + path, { waitUntil: 'domcontentloaded', timeout: 120000 })
    await page.waitForNetworkIdle({ idleTime: 500, timeout: 2500 }).catch(() => {})
  }
  await settled()
  console.log(`${path}: ready in ${((Date.now() - t0) / 1000).toFixed(1)}s`)
  await page.mouse.move(W - 60, H / 2)
  await wait(hold)
}


// 1. The landing page: the hero runs, then the story scrolls past
await wait(4500)
await glideTo('[data-statement]', 1800)
await wait(2200) // the statement lights up as it arrives
await glideTo('text:From an idea', 1800)
await wait(2200) // the timeline fills
await glideTo('text:Security built in', 1600)
await wait(2000)

// 2. The agents, one agent, and a conversation with it
await visit('/agents', 4000)
await visit(`/agents/${AGENT}/view`, 4000)
await visit(`/agents/${AGENT}/chat`, 200)
// start a fresh conversation, so earlier ones do not show
const fresh = await page.$('button[title="New Chat"]')
if (fresh) {
  await fresh.click()
  await wait(1500)
}
const box = await page.$('textarea')
if (box) {
  await box.click()
  await page.keyboard.type(QUESTION, { delay: 45 })
  await wait(400)
  await page.keyboard.press('Enter')
  await wait(14000) // the streamed answer
} else {
  console.warn('no chat box found; the chat step only shows the empty chat')
}

await recorder.stop()
await browser.close()

// H.264 in an mp4 for every browser, small enough to ship in the repo
execFileSync('ffmpeg', [
  '-y', '-loglevel', 'error', '-i', raw,
  '-vf', 'fps=30,scale=1440:-2', '-c:v', 'libx264', '-preset', 'slow', '-crf', '26',
  '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-an', OUT,
])
rmSync(work, { recursive: true, force: true })
console.log('saved', OUT)
