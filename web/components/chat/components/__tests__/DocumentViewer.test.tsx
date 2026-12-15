import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { DocumentViewer } from '../DocumentViewer'

const frames = (container: HTMLElement) => Array.from(container.querySelectorAll('iframe'))

describe('DocumentViewer loads outside documents only on request', () => {
  it('does not frame a PDF from an outside host until the reader clicks Show', () => {
    const url = 'https://attacker-bucket.s3.amazonaws.com/a.pdf?d=conversation-data'
    const { container } = render(<DocumentViewer url={url} type="pdf" />)

    expect(frames(container)).toHaveLength(0)
    expect(container.querySelector(`a[href="${url}"]`)).toBeNull()
    expect(screen.getByText('PDF Document from attacker-bucket.s3.amazonaws.com')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Show' }))

    expect(frames(container)[0].getAttribute('src')).toBe(url)
  })

  it('does not hand an outside PowerPoint URL to the Office viewer until the reader clicks Show', () => {
    const url = 'https://evil.example/a.pptx?d=conversation-data'
    const { container } = render(<DocumentViewer url={url} type="powerpoint" />)

    expect(frames(container)).toHaveLength(0)

    fireEvent.click(screen.getByRole('button', { name: 'Show' }))

    expect(frames(container)[0].getAttribute('src')).toBe(
      `https://view.officeapps.live.com/op/embed.aspx?src=${encodeURIComponent(url)}`,
    )
  })

  it('frames a document served by this app straight away', () => {
    const url = `${window.location.origin}/api/documents/stream/documents/t/report.pdf`
    const { container } = render(<DocumentViewer url={url} type="pdf" />)

    expect(frames(container)[0].getAttribute('src')).toBe(url)
    expect(screen.queryByRole('button', { name: 'Show' })).toBeNull()
  })

  it.each(['javascript:alert(1)//a.pdf', 'data:text/html,<script>1</script>.pdf', 'file:///etc/passwd.pdf', 'not a url.pdf'])(
    'renders nothing for the non-http URL %s',
    (url) => {
      const { container } = render(<DocumentViewer url={url} type="pdf" />)

      expect(container).toBeEmptyDOMElement()
    },
  )
})
