'use client'

import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { cn } from '@/lib/utils'
import { Attachment, FormDefinition, Message, SuggestionPrompt } from '../types'
import { ChatMessage } from './ChatMessage'
import {
  BarChart3,
  Building2,
  Car,
  CircleHelp,
  Coins,
  Lightbulb,
  LucideIcon,
  Map as MapIcon,
  MapPin,
  MessageSquare,
  Navigation,
  PenLine,
  Search,
  Settings,
  Sparkles,
  User,
  Users,
  Wallet,
} from 'lucide-react'
import { useTranslations } from 'next-intl'

interface ChatConfig {
  chat_title?: string
  chat_logo_url?: string
  chat_welcome_message?: string
  chat_placeholder?: string
  chat_primary_color?: string
  chat_background_color?: string
  chat_font_family?: string
}

interface ToolStatus {
  tool_name: string
  status: 'started' | 'completed' | 'error'
  description: string
  details?: {
    file_path?: string
    path?: string
    command?: string
    repo_url?: string
    url?: string
    branch?: string
  }
  duration_ms?: number
  input_tokens?: number
  output_tokens?: number
}

interface ChatMessagesProps {
  messages: Message[]
  isStreaming?: boolean
  onCopyMessage?: (content: string, messageId: string) => void
  onRetry?: (messageId: string) => void
  onDeleteMessage?: (messageId: string) => void
  thinkingStatus?: string
  toolStatus?: ToolStatus | null
  recentTools?: ToolStatus[]
  streamStartTime?: number | null
  className?: string
  suggestionPrompts?: SuggestionPrompt[]
  onSuggestionClick?: (prompt: string) => void
  onActionClick?: (text: string) => void
  chatConfig?: ChatConfig | null
  agentAvatar?: string
  userAvatar?: string
  userName?: string
  agentName?: string
  conversationId?: string
  onFormSubmit?: (form: FormDefinition, answers: Record<string, unknown>, attachments?: Attachment[]) => Promise<void> | void
  formSubmissionDisabled?: boolean
  onFeedback?: (messageId: string, rating: 1 | -1) => void
}

/**
 * ChatMessages - Scrollable container for displaying chat messages
 * Renders recent messages first, with older history loaded explicitly.
 *
 * Performance: Uses a `visibleCount` windowing approach (default 50 messages)
 * to limit DOM nodes. For conversations with hundreds of messages, consider
 * replacing this with `@tanstack/react-virtual` for true virtualization —
 * it would recycle DOM nodes as the user scrolls, reducing memory usage and
 * improving scroll performance in very long threads.
 */
export function ChatMessages({
  messages,
  isStreaming = false,
  onCopyMessage,
  onRetry,
  onDeleteMessage,
  thinkingStatus,
  toolStatus,
  recentTools = [],
  streamStartTime,
  className,
  suggestionPrompts = [],
  onSuggestionClick,
  onActionClick,
  chatConfig,
  agentAvatar,
  userAvatar,
  userName,
  agentName,
  conversationId,
  onFormSubmit,
  formSubmissionDisabled = false,
  onFeedback,
}: ChatMessagesProps) {
  const messagesEndRef = useRef<HTMLDivElement>(null)
  const containerRef = useRef<HTMLDivElement>(null)
  const shouldAutoScrollRef = useRef(true)
  const [visibleCount, setVisibleCount] = useState(50)
  const historyAnchorRef = useRef<{ height: number; top: number } | null>(null)
  const previousLengthRef = useRef(messages.length)
  const firstVisibleIndex = Math.max(0, messages.length - visibleCount)

  useEffect(() => {
    setVisibleCount(50)
    shouldAutoScrollRef.current = true
    historyAnchorRef.current = null
  }, [conversationId, agentName])

  useLayoutEffect(() => {
    const added = messages.length - previousLengthRef.current
    previousLengthRef.current = messages.length
    if (added > 0 && !shouldAutoScrollRef.current) {
      setVisibleCount(count => count + added)
    }
  }, [messages.length])

  useLayoutEffect(() => {
    const anchor = historyAnchorRef.current
    const container = containerRef.current
    if (anchor && container) {
      container.scrollTop = anchor.top + container.scrollHeight - anchor.height
      historyAnchorRef.current = null
    }
  }, [visibleCount])

  const showOlderMessages = () => {
    const container = containerRef.current
    if (container) {
      historyAnchorRef.current = { height: container.scrollHeight, top: container.scrollTop }
    }
    shouldAutoScrollRef.current = false
    setVisibleCount(count => count + 50)
  }

  // Auto-scroll to bottom when new messages arrive
  useEffect(() => {
    if (shouldAutoScrollRef.current) {
      scrollToBottom()
    }
  }, [messages])

  // Check if user has scrolled up
  const handleScroll = () => {
    if (!containerRef.current) return

    const { scrollTop, scrollHeight, clientHeight } = containerRef.current
    const isNearBottom = scrollHeight - scrollTop - clientHeight < 100

    shouldAutoScrollRef.current = isNearBottom
  }

  const scrollToBottom = (behavior: ScrollBehavior = 'smooth') => {
    messagesEndRef.current?.scrollIntoView({ behavior })
  }

  return (
    <div
      ref={containerRef}
      onScroll={handleScroll}
      className={cn(
        'flex-1 overflow-y-auto overflow-x-hidden px-3 py-3 sm:px-4 sm:py-4 lg:px-5',
        className
      )}
    >
      {messages.length === 0 ? (
        <EmptyState
          suggestionPrompts={suggestionPrompts}
          onSuggestionClick={onSuggestionClick}
          chatConfig={chatConfig}
        />
      ) : (
        <div className="mx-auto max-w-[68rem] space-y-5">
          {firstVisibleIndex > 0 && (
            <button type="button" onClick={showOlderMessages} className="mx-auto block rounded px-3 py-2 text-sm underline">
              Show earlier messages ({firstVisibleIndex})
            </button>
          )}
          {messages.slice(firstVisibleIndex).map((message, index) => {
            const isLastMessage = firstVisibleIndex + index === messages.length - 1
            const isStreamingMessage = isStreaming && isLastMessage

            return (
              <ChatMessage
                key={message.id}
                message={message}
                isStreaming={isStreamingMessage}
                thinkingStatus={isStreamingMessage ? thinkingStatus : undefined}
                toolStatus={isStreamingMessage ? toolStatus : undefined}
                recentTools={isStreamingMessage ? recentTools : []}
                streamStartTime={isStreamingMessage ? streamStartTime : undefined}
                onCopy={onCopyMessage}
                onRetry={onRetry}
                onDelete={onDeleteMessage}
                onActionClick={onActionClick}
                chatConfig={chatConfig}
                agentAvatar={agentAvatar}
                userAvatar={userAvatar}
                userName={userName}
                agentName={agentName}
                conversationId={conversationId}
                onFormSubmit={onFormSubmit}
                formSubmissionDisabled={formSubmissionDisabled}
                onFeedback={onFeedback}
              />
            )
          })}
          <div ref={messagesEndRef} />
        </div>
      )}
    </div>
  )
}

interface EmptyStateProps {
  suggestionPrompts?: SuggestionPrompt[]
  onSuggestionClick?: (prompt: string) => void
  chatConfig?: ChatConfig | null
}

function EmptyState({ suggestionPrompts = [], onSuggestionClick, chatConfig }: EmptyStateProps) {
  const t = useTranslations('chat.empty')
  const primaryColor = chatConfig?.chat_primary_color || '#0d9488'
  const welcomeMessage = chatConfig?.chat_welcome_message || 'Ask me anything! I\'m here to help you with information, analysis, and creative tasks.'
  const hasConfiguredPrompts = suggestionPrompts.length > 0

  const getIconComponent = (iconName?: string) => {
    if (!iconName) {
      return <Sparkles size={22} />
    }
    if (iconName.length <= 4 && /\p{Emoji}/u.test(iconName)) {
      return <span className="text-2xl">{iconName}</span>
    }
    // A name the chat does not know gets the default icon; printing the name put words like "wallet" in the card.
    const Icon = SUGGESTION_ICONS[iconName.toLowerCase()] ?? Sparkles
    return <Icon size={22} />
  }

  return (
    <div className="flex h-full flex-col items-center justify-center px-3 py-4 text-center sm:px-4 sm:py-6">
      {/* Hero Icon */}
      <div
        className="mb-3 flex h-12 w-12 items-center justify-center rounded-[1.1rem] border border-white/60 shadow-soft"
        style={{
          background: `linear-gradient(180deg, ${primaryColor}18, rgba(255,255,255,0.78))`
        }}
      >
        <Sparkles
          size={20}
          style={{ color: primaryColor }}
        />
      </div>

      {/* Bold Heading */}
      <h1 className="mb-1.5 text-[1.7rem] font-semibold tracking-[-0.05em] text-ink md:text-[2.1rem]">
        {t('title')}
      </h1>
      <p className="mb-4 max-w-[36rem] text-[0.92rem] leading-6 text-ink-mute md:text-[1rem] md:leading-7">
        {welcomeMessage}
      </p>

      {/* Suggestion Cards */}
      {hasConfiguredPrompts ? (
        <div className="grid w-full max-w-[42rem] grid-cols-1 gap-2.5 md:grid-cols-2">
          {suggestionPrompts.map((prompt, index) => (
            <button
              key={index}
              onClick={() => onSuggestionClick?.(prompt.prompt)}
              className="group flex items-start gap-2.5 rounded-[1.1rem] border border-black/10 bg-white p-3 text-left shadow-soft transition-[color,background-color,border-color,box-shadow,opacity,transform] duration-200 hover:-translate-y-0.5 hover:border-black/15 hover:shadow-soft"
            >
              <div
                className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[0.85rem] border border-white/70"
                style={{
                  background: `linear-gradient(135deg, ${primaryColor}18, ${primaryColor}08)`
                }}
              >
                <div style={{ color: primaryColor }}>
                  {getIconComponent(prompt.icon)}
                </div>
              </div>
              <div className="min-w-0 flex-1 pt-0.5">
                <div className="mb-0.5 text-[0.98rem] font-semibold tracking-[-0.03em] text-ink sm:text-[1.02rem]">
                  {prompt.title}
                </div>
                {prompt.description && (
                  <div className="text-[0.86rem] leading-5 text-ink-mute">
                    {prompt.description}
                  </div>
                )}
              </div>
            </button>
          ))}
        </div>
      ) : (
        <div className="grid w-full max-w-[42rem] grid-cols-1 gap-2.5 md:grid-cols-2">
          <SuggestionCard
            icon={Lightbulb}
            title={t('ideasTitle')}
            description={t('ideasBody')}
            onSuggestionClick={onSuggestionClick}
          />
          <SuggestionCard
            icon={BarChart3}
            title={t('analyzeTitle')}
            description={t('analyzeBody')}
            onSuggestionClick={onSuggestionClick}
          />
          <SuggestionCard
            icon={PenLine}
            title={t('writeTitle')}
            description={t('writeBody')}
            onSuggestionClick={onSuggestionClick}
          />
          <SuggestionCard
            icon={Search}
            title={t('researchTitle')}
            description={t('researchBody')}
            onSuggestionClick={onSuggestionClick}
          />
        </div>
      )}
    </div>
  )
}

// Icon names an agent's suggestion prompts may use: the widget's set (public/widget.js AI_ICON_PATHS and
// AI_ICON_ALIASES) plus the names this chat already knew.
export const SUGGESTION_ICONS: Record<string, LucideIcon> = {
  sparkles: Sparkles,
  message: MessageSquare,
  messagesquare: MessageSquare,
  lightbulb: Lightbulb,
  bulb: Lightbulb,
  settings: Settings,
  setup: Settings,
  search: Search,
  find: Search,
  chart: BarChart3,
  analyze: BarChart3,
  building: Building2,
  fleet: Building2,
  car: Car,
  vehicle: Car,
  coins: Coins,
  pricing: Coins,
  pin: MapPin,
  users: Users,
  team: Users,
  user: User,
  wallet: Wallet,
  payment: Wallet,
  navigation: Navigation,
  map: MapIcon,
  help: CircleHelp,
}

interface SuggestionCardProps {
  icon: LucideIcon
  title: string
  description?: string
  onSuggestionClick?: (prompt: string) => void
}

function SuggestionCard({ icon: Icon, title, description, onSuggestionClick }: SuggestionCardProps) {
  return (
    <button
      onClick={() => onSuggestionClick?.(title)}
      className="group flex items-start gap-2.5 rounded-[1.1rem] border border-black/10 bg-white p-3 text-left shadow-soft transition-[color,background-color,border-color,box-shadow,opacity,transform] duration-200 hover:-translate-y-0.5 hover:border-black/15 hover:shadow-soft"
    >
      <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[0.85rem] border border-white/70 bg-white text-[1.2rem]">
        <Icon className="h-5 w-5" aria-hidden="true" />
      </div>
      <div className="min-w-0 flex-1 pt-0.5">
        <div className="mb-0.5 text-[0.98rem] font-semibold tracking-[-0.03em] text-ink">{title}</div>
        {description && (
          <div className="text-[0.86rem] leading-5 text-ink-mute">{description}</div>
        )}
      </div>
    </button>
  )
}
