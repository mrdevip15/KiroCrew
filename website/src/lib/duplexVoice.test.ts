/** The duplex provider's socket behind a hands-free capture, and how it falls back. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { beginVoiceSession, duplexLive, interruptDuplex, sayDuplex, setDuplexPicked, onProviderLost, useProviderEnd, voiceSessionSocket } from './duplexVoice'

const STT = 'ws://crew.test/api/ws/stt?endpoint=vad'
const LIVE = 'ws://crew.test/api/computer-use/desktop-agent/voice'

class FakeSocket {
  static CONNECTING = 0
  static OPEN = 1
  static CLOSED = 3
  static all: FakeSocket[] = []
  readyState = FakeSocket.CONNECTING
  onmessage: ((ev: MessageEvent) => void) | null = null
  onclose: ((ev: CloseEvent) => void) | null = null
  onerror: ((ev: Event) => void) | null = null
  sent: unknown[] = []
  constructor(public url: string) { FakeSocket.all.push(this) }
  send(data: unknown) { this.sent.push(typeof data === 'string' ? JSON.parse(data) : data) }
  close() { this.drop() }
  drop() {
    if (this.readyState === FakeSocket.CLOSED) return
    this.readyState = FakeSocket.CLOSED
    this.onclose?.(new CloseEvent('close'))
  }
  get(frame: object) { this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(frame) })) }
  ready() { this.readyState = FakeSocket.OPEN; this.get({ type: 'ready' }) }
}

const opened: WebSocket[] = []

/** A capture's socket with the provider picked, and the frames the capture got. */
function open() {
  setDuplexPicked(true)
  beginVoiceSession()
  const socket = voiceSessionSocket(STT)
  opened.push(socket)
  const got: { type: string; text?: string }[] = []
  const closed = vi.fn()
  socket.onmessage = ev => { got.push(JSON.parse(ev.data)) }
  socket.onclose = closed
  return { socket, provider: FakeSocket.all[0], got, closed }
}

const READING = { onAudio: () => {}, onSentence: () => {} }

const pcm = (n: number) => new Uint8Array([n, 0]).buffer

beforeEach(() => {
  FakeSocket.all = []
  vi.stubGlobal('WebSocket', FakeSocket)
})

afterEach(() => {
  // Every socket ends, so the next case starts with none live.
  act(() => { opened.splice(0).forEach(socket => socket.close()); setDuplexPicked(false); beginVoiceSession() })
  vi.unstubAllGlobals()
})

describe('which socket a hands-free capture gets', () => {
  it('is the speech-to-text one with no provider picked, and one picked later waits for the next session', () => {
    beginVoiceSession()
    setDuplexPicked(true)
    voiceSessionSocket(STT)
    beginVoiceSession()
    voiceSessionSocket(STT)
    expect(FakeSocket.all.map(s => s.url)).toEqual([STT, LIVE])
  })
})

describe('a sentence given to the provider', () => {
  it('answers done once read, tts when the gateway will not play it, and never without a live provider', async () => {
    expect(await sayDuplex('x', 'Early.', READING)).toBe('tts')
    const { provider } = open()
    provider.ready()
    const audio = vi.fn()
    const sentence = vi.fn()
    const reading = { onAudio: audio, onSentence: sentence }
    const first = sayDuplex('a', 'One.', reading)
    expect(provider.sent).toEqual([{ type: 'say', id: 'a', text: 'One.' }])
    provider.get({ type: 'sentence', id: 'a', text: 'One, cleaned.' })
    expect(sentence).toHaveBeenCalledWith('One, cleaned.')
    provider.get({ type: 'speech', id: 'other', audio: 'no' })
    provider.get({ type: 'speech', id: 'a', audio: 'wav', words: 'one' })
    provider.get({ type: 'said', id: 'a', reason: 'done' })
    expect(await first).toBe('done')
    expect(audio.mock.calls).toEqual([['wav', 'one']])
    const second = sayDuplex('b', 'Two.', reading)
    provider.get({ type: 'said', id: 'b', reason: 'fallback' })
    expect(await second).toBe('tts')
    expect(await sayDuplex('c', 'x'.repeat(2001), reading)).toBe('tts')
  })

  it('stops on an interrupt, which goes out only while one is open', async () => {
    const { provider } = open()
    provider.ready()
    expect(interruptDuplex()).toBeNull()
    const said = sayDuplex('a', 'One.', READING)
    expect(interruptDuplex()).toBe('a')
    expect(await said).toBe('cut')
    expect(provider.sent.at(-1)).toEqual({ type: 'interrupt' })
  })

  it('a sentence the provider stopped by itself is cut, and the reply goes on: its echo may be what it heard', async () => {
    const { provider } = open()
    provider.ready()
    const stop = vi.fn()
    window.addEventListener('voice-stop', stop, { once: true })
    const said = sayDuplex('a', 'One.', READING)
    provider.get({ type: 'said', id: 'a', reason: 'interrupted' })
    expect(await said).toBe('cut')
    expect(stop).not.toHaveBeenCalled()
    window.removeEventListener('voice-stop', stop)
  })
})

describe('a provider that ends by itself', () => {
  it.each([
    ['drops', 'failed', (s: FakeSocket) => s.drop()],
    ['fails', 'failed', (s: FakeSocket) => s.get({ type: 'error', code: 'duplex_failed' })],
    ['was changed by the owner', 'ended', (s: FakeSocket) => s.get({ type: 'error', code: 'duplex_provider_changed' })],
  ])('%s: the capture goes on over speech-to-text under the same capture, and says %s', async (_case, how, end) => {
    const { result } = renderHook(() => useProviderEnd())
    const lost = vi.fn()
    const off = onProviderLost(lost)
    const { socket, provider, got, closed } = open()
    provider.ready()
    provider.get({ type: 'partial', text: 'open the' })
    const heard = sayDuplex('a', 'One.', READING)
    provider.get({ type: 'speech', id: 'a', audio: 'wav' })
    act(() => end(provider))
    expect(await heard).toBe('cut')
    expect(await sayDuplex('b', 'Two.', READING)).toBe('tts')
    expect(duplexLive()).toBe(false)
    expect(result.current).toBe(how)
    expect(lost).toHaveBeenCalledTimes(1)
    off()
    expect(got.at(-1)).toEqual({ type: 'hold' })
    const stt = FakeSocket.all[1]
    expect(stt.url).toBe(STT)
    expect(socket.readyState).toBe(FakeSocket.CONNECTING)
    stt.ready()
    expect(got.at(-1)).toEqual({ type: 'ready' })
    socket.send(pcm(3))
    expect(stt.sent).toEqual([pcm(3)])
    stt.get({ type: 'partial', text: 'calendar' })
    expect(got.at(-1)).toEqual({ type: 'partial', text: 'calendar' })
    expect(closed).not.toHaveBeenCalled()
    // Not tried again in this session, and again in the next.
    voiceSessionSocket(STT)
    act(() => beginVoiceSession())
    voiceSessionSocket(STT)
    expect(FakeSocket.all.slice(2).map(s => s.url)).toEqual([STT, LIVE])
  })

  it('refused before it is ready: the capture waits for speech-to-text and never hears of it', async () => {
    const { socket, provider, got } = open()
    act(() => provider.drop())
    expect(socket.readyState).toBe(FakeSocket.CONNECTING)
    FakeSocket.all[1].ready()
    expect(got).toEqual([{ type: 'hold' }, { type: 'ready' }])
  })

  it('a sentence of which nothing was heard is read by text-to-speech', async () => {
    const { provider } = open()
    provider.ready()
    const said = sayDuplex('a', 'One.', READING)
    act(() => provider.drop())
    expect(await said).toBe('tts')
  })
})

it('an error that comes while the capture stops opens nothing new', () => {
  const { socket, provider, closed } = open()
  provider.ready()
  socket.send(JSON.stringify({ type: 'stop' }))
  provider.get({ type: 'error', code: 'duplex_failed' })
  expect(FakeSocket.all).toHaveLength(1)
  expect(closed).toHaveBeenCalledTimes(1)
})

it('the capture\'s own end is no fall back, stop frame or close', () => {
  const { socket, provider, closed } = open()
  provider.ready()
  socket.send(JSON.stringify({ type: 'stop' }))
  provider.drop()
  expect(closed).toHaveBeenCalledTimes(1)
  const second = voiceSessionSocket(STT)
  second.close()
  expect(FakeSocket.all.map(s => s.url)).toEqual([LIVE, LIVE])
  expect(duplexLive()).toBe(false)
})
