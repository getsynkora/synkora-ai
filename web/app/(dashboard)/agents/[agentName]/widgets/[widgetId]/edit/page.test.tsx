import { act, fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import EditWidgetPage from './page'

// The widget page's Protection section: allowed domains, request rate limit and the assistant's message limits.
const api = {
  getWidget: vi.fn(),
  getWidgetRoutes: vi.fn(),
  getAgents: vi.fn(),
  updateWidget: vi.fn(),
  request: vi.fn(),
}
vi.mock('@/lib/api/client', () => ({ apiClient: new Proxy({}, { get: (_t, name: string) => (api as any)[name] }) }))
vi.mock('next/navigation', () => ({
  useParams: () => ({ agentName: 'support', widgetId: 'w1' }),
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
}))
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: vi.fn() } }))

const widget = {
  widget_id: 'w1',
  widget_name: 'Rider help',
  agent_id: 'a1',
  agent_name: 'Support',
  allowed_domains: ['app.example.com'],
  rate_limit: 250,
  is_active: true,
  identity_verification_required: false,
  enable_agent_routing: false,
  mobile_allowed: false,
  theme_config: {},
}

async function open() {
  let view!: ReturnType<typeof render>
  await act(async () => {
    view = render(<EditWidgetPage />)
  })
  await screen.findByDisplayValue('Rider help')
  return view
}

describe('widget edit page: Protection', () => {
  beforeEach(() => {
    Object.values(api).forEach(fn => fn.mockReset())
    api.getWidget.mockResolvedValue(widget)
    api.getWidgetRoutes.mockResolvedValue([])
    api.getAgents.mockResolvedValue([])
    api.updateWidget.mockResolvedValue({})
    api.request.mockImplementation(async (method: string) =>
      method === 'GET' ? { data: { enabled: true, per_hour: 40, handle_abuse: true } } : {}
    )
  })

  it('shows the domains, the rate limit and the message limits together', async () => {
    await open()

    expect(screen.getByRole('heading', { name: 'Protection' })).toBeTruthy()
    expect(screen.getByDisplayValue('app.example.com')).toBeTruthy()
    expect(screen.getByDisplayValue('250')).toBeTruthy()
    expect((screen.getByLabelText('Messages per hour') as HTMLInputElement).value).toBe('40')
    expect(api.request).toHaveBeenCalledWith('GET', '/api/v1/agents/a1/chat-protection')
  })

  it('saves the widget and the message limits', async () => {
    const view = await open()

    fireEvent.change(screen.getByLabelText('Messages per hour'), { target: { value: '25' } })
    await act(async () => {
      fireEvent.submit(view.container.querySelector('form')!)
    })

    expect(api.updateWidget).toHaveBeenCalledWith(
      'w1',
      expect.objectContaining({ allowed_domains: ['app.example.com'], rate_limit: 250 })
    )
    expect(api.request).toHaveBeenCalledWith(
      'PUT',
      '/api/v1/agents/a1/chat-protection',
      expect.objectContaining({ enabled: true, per_hour: 25, handle_abuse: true })
    )
  })

  it('leaves the message limits alone for someone who may not read them', async () => {
    api.request.mockRejectedValue(new Error('403'))
    const view = await open()

    expect(screen.getByText('Only an admin can see and change these limits.')).toBeTruthy()
    await act(async () => {
      fireEvent.submit(view.container.querySelector('form')!)
    })

    expect(api.updateWidget).toHaveBeenCalled()
    expect(api.request).not.toHaveBeenCalledWith('PUT', expect.anything(), expect.anything())
  })
})

describe('widget edit page: pictures on a message', () => {
  beforeEach(() => {
    Object.values(api).forEach(fn => fn.mockReset())
    api.getWidgetRoutes.mockResolvedValue([])
    api.getAgents.mockResolvedValue([])
    api.updateWidget.mockResolvedValue({})
    api.request.mockResolvedValue({ data: { enabled: false, per_hour: 40, handle_abuse: true } })
  })

  it('is off until it is ticked, and is saved with the assistant settings', async () => {
    api.getWidget.mockResolvedValue({ ...widget, theme_config: { layout: 'assistant' } })
    const view = await open()

    const pictures = screen.getByLabelText(/Let users send pictures/) as HTMLInputElement
    expect(pictures.checked).toBe(false)
    fireEvent.click(pictures)
    await act(async () => {
      fireEvent.submit(view.container.querySelector('form')!)
    })

    const saved = api.updateWidget.mock.calls[0][1]
    expect(saved.theme_config.allow_pictures).toBe(true)
  })

  it('shows what was saved', async () => {
    api.getWidget.mockResolvedValue({ ...widget, theme_config: { layout: 'assistant', allow_pictures: true } })
    await open()

    expect((screen.getByLabelText(/Let users send pictures/) as HTMLInputElement).checked).toBe(true)
  })

  it('is not offered outside the assistant layout', async () => {
    api.getWidget.mockResolvedValue(widget)
    await open()

    expect(screen.queryByLabelText(/Let users send pictures/)).toBeNull()
  })
})

