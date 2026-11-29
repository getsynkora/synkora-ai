/**
 * The Synkora mark: an S drawn as one route between two nodes, the path an agent's work takes through Synkora.
 * It draws in currentColor, so it sits forest on a lime tile, lime on a forest tile, or forest on paper.
 */
export function SynkoraMark({ className = 'h-4 w-4', title }: { className?: string; title?: string }) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2.4}
      strokeLinecap="round"
      className={className}
      role={title ? 'img' : undefined}
      aria-label={title}
      aria-hidden={title ? undefined : true}
    >
      <path d="M14 7.5H10a2.5 2.5 0 0 0 0 5h4a2.5 2.5 0 0 1 0 5h-4" />
      <circle cx="18" cy="7.5" r="2.1" fill="currentColor" stroke="none" />
      <circle cx="6" cy="16.5" r="2.1" fill="currentColor" stroke="none" />
    </svg>
  )
}
