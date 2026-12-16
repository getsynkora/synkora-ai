import { Suspense } from 'react'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import HandoffsPage from './page'

const request = vi.fn()
vi.mock('@/lib/api/client', () => ({ apiClient: { request: (...args: unknown[]) => request(...args) } }))

const ATTACKER = 'https://attacker.example/p.png?c=conv-1'
const OWN = `${window.location.origin}/api/files/receipt.png`

const handoff = {
  id: 'conv-1',
  agent_id: 'a1',
  name: 'Visitor chat',
  handoff_status: 'waiting',
  handoff_at: null,
  handoff_summary: null,
  source: 'widget',
  external_user_name: 'Visitor',
  external_user_email: null,
  message_count: 2,
  last_activity_at: null,
}

async function openHandoff() {
  const params = Promise.resolve({ agentName: 'support' })
  let view!: ReturnType<typeof render>
  await act(async () => {
    view = render(
      <Suspense fallback={null}>
        <HandoffsPage params={params} />
      </Suspense>,
    )
  })
  fireEvent.click(await screen.findByRole('button', { name: 'Open' }))
  await screen.findByText('I need a human')
  return view.container
}

describe('handoff inbox does not load outside images from customer messages', () => {
  beforeEach(() => {
    request.mockReset()
    request.mockImplementation(async (_method: string, url: string) => {
      if (url === '/api/v1/conversations/handoffs') return [handoff]
      return {
        data: {
          messages: [
            { id: 'm1', role: 'user', content: `I need a human ![](${ATTACKER})`, created_at: null },
            { id: 'm2', role: 'assistant', content: `Your receipt ![receipt](${OWN})`, created_at: null },
          ],
        },
      }
    })
  })

  it('holds a visitor image on an outside host until staff click Show', async () => {
    const container = await openHandoff()

    expect(container.querySelector(`img[src="${ATTACKER}"]`)).toBeNull()
    expect(screen.getByText('Image from attacker.example')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Show' }))

    expect(container.querySelector(`img[src="${ATTACKER}"]`)).not.toBeNull()
  })

  it('still shows an image served by this app', async () => {
    const container = await openHandoff()

    expect(container.querySelector(`img[src="${OWN}"]`)).not.toBeNull()
  })
})
