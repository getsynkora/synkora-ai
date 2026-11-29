'use client'

import { useLayoutEffect } from 'react'

/**
 * The landing page's scroll motion, after the MCP gateway: sections rise in as they arrive, the statement lights up
 * word by word as it scrolls past, and the steps' line fills as you read. Nothing is hidden until this runs, and none
 * of it runs for people who ask for reduced motion.
 */
export default function LandingMotion() {
  // Layout effect: this runs before the browser paints, so nothing already on screen is hidden and shown again
  useLayoutEffect(() => {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    const root = document.documentElement

    // Anything already in view (a reload part-way down the page) stays shown instead of blinking out and back
    document.querySelectorAll('.rv').forEach((el) => {
      const r = el.getBoundingClientRect()
      if (r.top < window.innerHeight && r.bottom > 0) el.classList.add('in')
    })
    root.classList.add('js-motion')

    const reveal = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            entry.target.classList.add('in')
            reveal.unobserve(entry.target)
          }
        }
      },
      { rootMargin: '0px 0px -12% 0px' }
    )
    document.querySelectorAll('.rv').forEach((el) => reveal.observe(el))

    const statement = document.querySelector<HTMLElement>('[data-statement]')
    let words: HTMLSpanElement[] = []
    if (statement && !statement.dataset.split) {
      const text = statement.textContent || ''
      statement.dataset.split = 'true'
      statement.setAttribute('aria-label', text)
      statement.textContent = ''
      words = text.split(' ').map((word, i, all) => {
        const span = document.createElement('span')
        span.className = 'statement-word'
        span.setAttribute('aria-hidden', 'true')
        span.textContent = word + (i < all.length - 1 ? ' ' : '')
        statement.append(span)
        return span
      })
    }
    const timeline = document.querySelector<HTMLElement>('[data-timeline]')

    // 0 when the element's top reaches `start` of the viewport, 1 when its bottom reaches `end`
    const progress = (el: HTMLElement, start: number, end: number) => {
      const r = el.getBoundingClientRect()
      const h = window.innerHeight
      const from = h * start
      const to = h * end - r.height
      return Math.min(1, Math.max(0, (from - r.top) / (from - to || 1)))
    }

    let frame = 0
    const update = () => {
      frame = 0
      if (statement && words.length) {
        const lit = progress(statement, 0.82, 0.45) * words.length
        words.forEach((w, i) => {
          w.style.opacity = String(Math.min(1, Math.max(0.16, lit - i + 0.16)))
        })
      }
      if (timeline) timeline.style.setProperty('--fill', String(progress(timeline, 0.7, 0.6)))
    }
    const onScroll = () => {
      if (!frame) frame = requestAnimationFrame(update)
    }
    update()
    window.addEventListener('scroll', onScroll, { passive: true })
    window.addEventListener('resize', onScroll)

    return () => {
      reveal.disconnect()
      window.removeEventListener('scroll', onScroll)
      window.removeEventListener('resize', onScroll)
      if (frame) cancelAnimationFrame(frame)
      root.classList.remove('js-motion')
    }
  }, [])

  return null
}
