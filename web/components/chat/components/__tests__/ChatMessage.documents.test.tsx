import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { describe, expect, it, vi } from 'vitest'
import en from '../../../../messages/en.json'
import { ChatMessage } from '../ChatMessage'
import type { Message } from '../../types'

vi.mock('@/lib/api/client', () => ({ apiClient: {} }))
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }))

function show(content: string) {
  const message: Message = { id: '1', role: 'assistant', content, timestamp: new Date() }
  return render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ChatMessage message={message} />
    </NextIntlClientProvider>,
  )
}

describe('ChatMessage document links from model output', () => {
  it('shows a placeholder, not a frame, for a document URL on an outside host', async () => {
    const { container } = show('Your report: https://evil.example/a.pptx?d=secret-from-the-conversation')

    await waitFor(() => expect(screen.getByText('PowerPoint Presentation from evil.example')).toBeInTheDocument())
    expect(container.querySelector('iframe')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Show' }))

    expect(container.querySelector('iframe')?.getAttribute('src')).toContain('view.officeapps.live.com')
  })

  it('does not fetch a markdown URL on an outside host until asked', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('# hi'))
    show('Notes: https://evil.example/notes.md?d=secret')

    await waitFor(() => expect(screen.getByText('Markdown file from evil.example')).toBeInTheDocument())
    expect(fetchSpy).not.toHaveBeenCalled()
    fetchSpy.mockRestore()
  })
})
