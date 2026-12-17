import { render, screen } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { describe, expect, it, vi } from 'vitest'
import en from '../../../../messages/en.json'
import { ChatMessages, SUGGESTION_ICONS } from '../ChatMessages'

vi.mock('@/lib/api/client', () => ({ apiClient: {} }))
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }))

function renderPrompts(icons: (string | undefined)[]) {
  const prompts = icons.map((icon, i) => ({ title: `Prompt ${i}`, prompt: `Ask ${i}`, icon }))
  return render(
    <NextIntlClientProvider locale="en" messages={en}>
      <ChatMessages messages={[]} suggestionPrompts={prompts} />
    </NextIntlClientProvider>,
  )
}

describe('suggestion card icons', () => {
  it('knows every icon name the widget documents', () => {
    const documented = 'settings search chart building car coins pin map users user wallet navigation help'
    for (const name of documented.split(' ')) expect(SUGGESTION_ICONS[name], name).toBeDefined()
  })

  it('draws an icon for a named icon and never prints the name', () => {
    const { container } = renderPrompts(['wallet', 'coins', 'help', 'no-such-icon'])
    for (const name of ['wallet', 'coins', 'help', 'no-such-icon']) expect(screen.queryByText(name)).toBeNull()
    expect(container.querySelectorAll('button svg').length).toBe(4)
  })

  it('still shows an emoji as itself', () => {
    renderPrompts(['🚲'])
    expect(screen.getByText('🚲')).toBeTruthy()
  })
})
