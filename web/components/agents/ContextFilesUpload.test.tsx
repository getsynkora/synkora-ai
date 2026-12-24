import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const request = vi.fn()
const axiosGet = vi.fn()
const toastError = vi.fn()

// The real helper, on a stand-in for the HTTP client, so the reply's shape is the server's
vi.mock('@/lib/api/http', () => ({ apiClient: { axios: { get: (...args: unknown[]) => axiosGet(...args) } } }))
vi.mock('@/lib/api/client', async () => {
  const agents = await vi.importActual<typeof import('@/lib/api/agents')>('@/lib/api/agents')
  return {
    apiClient: {
      request: (...args: unknown[]) => request(...args),
      downloadAgentContextFile: agents.downloadAgentContextFile,
    },
  }
})
vi.mock('react-hot-toast', () => ({ default: { success: vi.fn(), error: (...args: unknown[]) => toastError(...args) } }))
vi.mock('./SkillEditor', () => ({ default: () => null }))

import ContextFilesUpload from './ContextFilesUpload'

const FILE = {
  id: 'f1',
  filename: 'guide.md',
  file_type: 'text/markdown',
  file_size: 1200,
  extraction_status: 'COMPLETED',
  created_at: '2026-01-01T00:00:00Z',
}

describe('context file download', () => {
  const open = vi.fn()

  beforeEach(() => {
    request.mockReset().mockResolvedValue({ success: true, data: { files: [FILE] } })
    axiosGet.mockReset()
    toastError.mockReset()
    open.mockReset()
    vi.stubGlobal('open', open)
  })

  it('opens the link the server returns inside the reply data', async () => {
    axiosGet.mockResolvedValue({
      data: { success: true, message: 'Download URL generated', data: { download_url: 'https://files.test/signed', filename: 'guide.md' } },
    })
    render(<ContextFilesUpload agentName="helper" />)

    fireEvent.click(await screen.findByTitle('Download'))

    await waitFor(() => expect(open).toHaveBeenCalledWith('https://files.test/signed', '_blank', 'noopener,noreferrer'))
    expect(axiosGet).toHaveBeenCalledWith('/api/v1/agents/context-files/f1/download')
    expect(toastError).not.toHaveBeenCalled()
  })

  it('says the download failed instead of opening an empty tab', async () => {
    axiosGet.mockResolvedValue({ data: { success: true, data: {} } })
    render(<ContextFilesUpload agentName="helper" />)

    fireEvent.click(await screen.findByTitle('Download'))

    await waitFor(() => expect(toastError).toHaveBeenCalledWith('Failed to download file'))
    expect(open).not.toHaveBeenCalled()
  })
})
