import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { ParticipantCard } from './ParticipantCard'

describe('ParticipantCard does not load outside images from model output', () => {
  it('holds an image on an outside host until Show is clicked', () => {
    const url = 'https://attacker.example/p.png?d=conversation-data'
    const { container } = render(
      <ParticipantCard agentName="Agent A" content={`My point ![](${url})`} round={1} color="#0d9488" side="left" />,
    )

    expect(container.querySelector(`img[src="${url}"]`)).toBeNull()
    expect(screen.getByText('Image from attacker.example')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Show' }))

    expect(container.querySelector(`img[src="${url}"]`)).not.toBeNull()
  })

  it('still shows an image served by this app', () => {
    const url = `${window.location.origin}/api/files/chart.png`
    const { container } = render(
      <ParticipantCard agentName="Agent A" content={`![chart](${url})`} round={1} color="#0d9488" side="left" />,
    )

    expect(container.querySelector(`img[src="${url}"]`)).not.toBeNull()
  })
})
