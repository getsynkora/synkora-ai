'use client'

// Message limits and abuse handling for the people who chat with the assistant. A limit of 0 is no limit.
export const NO_PROTECTION = {
  enabled: false,
  per_minute: 10,
  per_hour: 60,
  per_day: 200,
  per_conversation: 100,
  block_after: 3,
  handle_abuse: false,
  limit_message: '',
  conversation_message: '',
  blocked_message: '',
}

export type ChatProtection = typeof NO_PROTECTION

// The form for those limits. They are saved on the assistant, so they hold on every widget and channel.
export function ChatProtectionSettings({
  protection,
  setProtection,
}: {
  protection: ChatProtection
  setProtection: (value: ChatProtection) => void
}) {
  const limits: { key: 'per_minute' | 'per_hour' | 'per_day' | 'per_conversation' | 'block_after'; label: string; help: string }[] = [
    { key: 'per_minute', label: 'Messages per minute', help: 'Per person.' },
    { key: 'per_hour', label: 'Messages per hour', help: 'Per person.' },
    { key: 'per_day', label: 'Messages per day', help: 'Per person.' },
    { key: 'per_conversation', label: 'Messages per conversation', help: 'After this the person is asked to start a new chat. Not used on WhatsApp.' },
    { key: 'block_after', label: 'Block after this many limit hits in a day', help: 'Blocked for 1 hour, then 24 hours if it happens again within a week.' },
  ]
  const messages: { key: 'limit_message' | 'conversation_message' | 'blocked_message'; label: string; placeholder: string }[] = [
    { key: 'limit_message', label: 'Shown when a person is over a limit', placeholder: "You've sent a lot of messages in a short time. Please try again in a few minutes." },
    { key: 'conversation_message', label: 'Shown when a conversation is at its limit', placeholder: 'This conversation has reached its message limit. Please start a new chat to continue.' },
    { key: 'blocked_message', label: 'Shown to a blocked person', placeholder: "You can't send messages in this chat right now. If you need help, please contact support." },
  ]
  const toggle = (key: 'enabled' | 'handle_abuse', label: string, help: string) => (
    <label className="flex items-start gap-3 p-3 rounded-lg border border-line bg-white cursor-pointer">
      <input
        type="checkbox"
        checked={protection[key]}
        onChange={e => setProtection({ ...protection, [key]: e.target.checked })}
        className="mt-0.5 accent-danger"
      />
      <div>
        <p className="text-sm font-medium text-ink">{label}</p>
        <p className="text-xs text-ink-mute mt-0.5">{help}</p>
      </div>
    </label>
  )

  return (
    <div className="space-y-6">
      {toggle('enabled', 'Limit messages', 'A person over a limit gets a short notice and no reply until the limit resets. A limit of 0 is no limit.')}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        {limits.map(({ key, label, help }) => (
          <div key={key}>
            <label htmlFor={`protection-${key}`} className="block text-xs font-medium text-ink-soft mb-1">
              {label}
            </label>
            <input
              id={`protection-${key}`}
              type="number"
              min={0}
              value={protection[key]}
              disabled={!protection.enabled}
              onChange={e => setProtection({ ...protection, [key]: Math.max(0, Math.floor(Number(e.target.value) || 0)) })}
              className="w-full px-3 py-2 text-sm border border-taupe rounded-lg disabled:opacity-50"
            />
            <p className="mt-1 text-xs text-ink-mute">{help}</p>
          </div>
        ))}
      </div>

      {toggle('handle_abuse', 'Handle abusive language', 'The assistant warns once, then passes the chat to your team, marked "Abusive language" in the inbox. Nobody is blocked automatically for language.')}

      <div className="space-y-4">
        {messages.map(({ key, label, placeholder }) => (
          <div key={key}>
            <label htmlFor={`protection-${key}`} className="block text-xs font-medium text-ink-soft mb-1">
              {label}
            </label>
            <input
              id={`protection-${key}`}
              type="text"
              maxLength={500}
              value={protection[key]}
              placeholder={placeholder}
              onChange={e => setProtection({ ...protection, [key]: e.target.value })}
              className="w-full px-3 py-2 text-sm border border-taupe rounded-lg"
            />
          </div>
        ))}
        <p className="text-xs text-ink-mute">
          Leave a message empty to use the one shown in grey. Put your support phone or email in the blocked message so a person can still reach you.
        </p>
      </div>
    </div>
  )
}
