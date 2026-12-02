'use client'

import { useCallback, useEffect, useState } from 'react'
import toast from 'react-hot-toast'
import { extractErrorMessage } from '@/lib/api/error'
import { platformPublicAgentsApi, type PlatformPublicAgent } from '@/lib/api/platform-public-agents'

/**
 * Platform admins: choose which public agents appear on the home page and in Browse. A workspace making an agent
 * public no longer lists it by itself; approving or removing a listing leaves the agent itself as it is.
 */
export default function PlatformPublicAgents() {
  const [agents, setAgents] = useState<PlatformPublicAgent[]>([])
  const [loading, setLoading] = useState(true)
  const [savingId, setSavingId] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      setAgents(await platformPublicAgentsApi.list())
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Could not load public agents'))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    load()
  }, [load])

  const toggle = async (agent: PlatformPublicAgent) => {
    const approving = !agent.listing_approved
    const question = approving
      ? `Show "${agent.name}" on the home page and in Browse?`
      : `Take "${agent.name}" off the home page and Browse? It stays public and keeps working for its workspace.`
    if (!window.confirm(question)) return
    setSavingId(agent.id)
    try {
      const updated = await platformPublicAgentsApi.setApproved(agent.id, approving)
      setAgents((rows) => rows.map((row) => (row.id === updated.id ? updated : row)))
      toast.success(approving ? 'Agent is listed' : 'Agent is no longer listed')
    } catch (err) {
      toast.error(extractErrorMessage(err, 'Could not save'))
    } finally {
      setSavingId(null)
    }
  }

  const waiting = agents.filter((agent) => !agent.listing_approved).length

  return (
    <section className="mt-10 bg-white shadow rounded-lg p-6">
      <h2 className="text-xl font-semibold text-ink mb-2">Public agents</h2>
      <p className="text-sm text-ink-soft mb-6">
        A public agent appears on the home page and in Browse only after you list it here. Listing or unlisting
        doesn&apos;t change the agent: it stays public and keeps working for its workspace.
        {waiting > 0 && ` ${waiting} waiting for review.`}
      </p>

      {loading ? (
        <p className="text-sm text-ink-mute">Loading…</p>
      ) : agents.length === 0 ? (
        <p className="text-sm text-ink-mute">No agent is public yet.</p>
      ) : (
        <ul className="divide-y divide-line border border-line rounded-lg">
          {agents.map((agent) => (
            <li key={agent.id} className="flex flex-wrap items-start justify-between gap-3 px-4 py-4">
              <div className="min-w-0 flex-1">
                <p className="font-medium text-ink truncate">
                  {agent.name}
                  {agent.category && <span className="ml-2 text-xs text-ink-mute">{agent.category}</span>}
                </p>
                <p className="text-sm text-ink-soft line-clamp-2">{agent.description || 'No description'}</p>
                <p className="mt-1 text-xs text-ink-mute">
                  {agent.workspace_name || 'Unknown workspace'} · {agent.usage_count} uses · made{' '}
                  {new Date(agent.created_at).toLocaleDateString()}
                </p>
              </div>
              <button
                type="button"
                role="switch"
                aria-checked={agent.listing_approved}
                aria-label={`List ${agent.name} on the home page and in Browse`}
                disabled={savingId === agent.id}
                onClick={() => toggle(agent)}
                className={`px-3 py-1.5 rounded-lg text-sm font-medium border transition-colors disabled:opacity-50 ${
                  agent.listing_approved
                    ? 'bg-leaf-wash text-forest border-leaf'
                    : 'bg-white text-ink-soft border-taupe hover:bg-sand'
                }`}
              >
                {agent.listing_approved ? 'Listed' : 'Not listed'}
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
