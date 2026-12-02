/**
 * Public agent listings, for platform admins: a public agent shows on the home page and in Browse only once approved
 * here. Approving or removing a listing doesn't change the agent itself; it stays public either way.
 */

import { apiClient } from './client'

export interface PlatformPublicAgent {
  id: string
  name: string
  slug: string | null
  category: string | null
  description: string | null
  workspace_id: string
  workspace_name: string | null
  listing_approved: boolean
  usage_count: number
  created_at: string
}

export const platformPublicAgentsApi = {
  // Every public agent, those waiting for approval first
  list: async (): Promise<PlatformPublicAgent[]> =>
    apiClient.request('GET', '/api/v1/platform-settings/public-agents'),

  setApproved: async (id: string, approved: boolean): Promise<PlatformPublicAgent> =>
    apiClient.request('PATCH', `/api/v1/platform-settings/public-agents/${id}`, { approved }),
}
