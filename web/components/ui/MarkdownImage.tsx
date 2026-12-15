'use client'

import { useState } from 'react'
import { Image as ImageIcon } from 'lucide-react'
import { imageHost, isTrustedImageUrl } from '@/lib/utils/safe-url'

/**
 * `img` renderer for ReactMarkdown in views where staff read customer or model text.
 * Images from our own app, API and storage load straight away; an image on any other
 * host shows a placeholder and is fetched only after a click. Without this, a visitor's
 * `![](https://their-host/p.png)` would call their server as soon as staff open the
 * conversation, and a prompt-injected reply could send conversation data out in the URL.
 */
export function MarkdownImage({ src, alt }: { src?: unknown; alt?: string }) {
  const [revealed, setRevealed] = useState(false)
  if (!src || typeof src !== 'string') return null

  if (revealed || isTrustedImageUrl(src)) {
    return <img src={src} alt={alt || 'Image'} loading="lazy" className="max-w-full h-auto rounded-lg border border-line" />
  }

  return (
    <span className="inline-flex max-w-full items-center gap-2 rounded-lg border border-line bg-cream px-3 py-2 text-xs text-ink-soft">
      <ImageIcon size={14} className="flex-shrink-0 text-ash" />
      <span className="truncate">Image from {imageHost(src)}</span>
      <button type="button" onClick={() => setRevealed(true)} className="flex-shrink-0 font-medium underline">
        Show
      </button>
    </span>
  )
}
