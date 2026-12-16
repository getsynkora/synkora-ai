import { fireEvent, render, screen } from '@testing-library/react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { describe, expect, it } from 'vitest'
import { MarkdownImage } from './MarkdownImage'

const md = (content: string) =>
  render(
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={{ img: MarkdownImage }}>
      {content}
    </ReactMarkdown>,
  )

describe('MarkdownImage holds outside images until the reader asks', () => {
  it('does not fetch an image from an outside host until Show is clicked', () => {
    const url = 'https://attacker.example/p.png?c=conversation-data'
    const { container } = md(`hello ![x](${url})`)

    expect(container.querySelector('img')).toBeNull()
    expect(screen.getByText('Image from attacker.example')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Show' }))

    expect(container.querySelector('img')?.getAttribute('src')).toBe(url)
  })

  it.each(['//attacker.example/p.png', 'http://attacker.example/p.png'])('holds %s too', (url) => {
    const { container } = md(`![](${url})`)

    expect(container.querySelector('img')).toBeNull()
  })

  it('loads an image served by this app straight away', () => {
    const url = `${window.location.origin}/api/files/chart.png`
    const { container } = md(`![chart](${url})`)

    expect(container.querySelector('img')?.getAttribute('src')).toBe(url)
    expect(screen.queryByRole('button', { name: 'Show' })).toBeNull()
  })
})
