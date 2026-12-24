/** The panel's voice session with a duplex provider: the session takes the picked one as it opens, and a line says when it stopped. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, screen, waitFor } from '@testing-library/react'
import { bridge, endDesktopAgentPageCase, fx, mount, ready, resetDesktopAgentPageCase, shortcut, state } from '../../test/desktopAgentPageSetup'
import { beginVoiceSession, setDuplexPicked, voiceSessionSocket } from '../../lib/duplexVoice'

const opened: { url: string; onclose: (() => void) | null; onmessage: ((ev: { data: string }) => void) | null; close: () => void }[] = []

beforeEach(() => {
  resetDesktopAgentPageCase()
  opened.length = 0
  vi.stubGlobal('WebSocket', class {
    onclose: (() => void) | null = null
    onmessage: ((ev: { data: string }) => void) | null = null
    constructor(public url: string) { opened.push(this) }
    close() {}
  })
})

afterEach(() => {
  endDesktopAgentPageCase()
  act(() => { setDuplexPicked(false); beginVoiceSession() })
  vi.unstubAllGlobals()
})

async function listen(duplex_voice: boolean) {
  mount(state('idle', { duplex_voice }))
  await ready()
  await waitFor(() => expect(bridge.onShortcut).toHaveBeenCalled())
  act(() => shortcut())
  await waitFor(() => expect(fx.startVoice).toHaveBeenCalled())
  voiceSessionSocket('ws://crew.test/api/ws/stt?endpoint=vad')
  return opened[0]
}

it.each([
  ['duplex_provider_changed', 'desktop-agent-voice-fell-back', 'status'],
  ['duplex_failed', 'desktop-agent-live-voice-failed', 'alert'],
])('%s: uses the picked provider, says how it went, and keeps the words with no end for a press', async (code, line, role) => {
  const socket = await listen(true)
  expect(socket.url).toBe('ws://crew.test/api/computer-use/desktop-agent/voice')
  expect(screen.queryByTestId(line)).toBeNull()
  act(() => fx.host?.setInput('Kiro, delete'))
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: 'error', code }) }))
  expect(await screen.findByTestId(line)).toHaveAttribute('role', role)
  expect(fx.sendTurn).not.toHaveBeenCalled()
  expect(fx.cutUtterance).toHaveBeenCalledTimes(1)
  expect(screen.getByText(/Kiro, delete/)).toBeVisible()
  expect(screen.getByTestId('desktop-agent-ghost')).toHaveAttribute('data-mood', 'listening')
})

it('with none picked the session is today\'s', async () => {
  expect((await listen(false)).url).toBe('ws://crew.test/api/ws/stt?endpoint=vad')
})
