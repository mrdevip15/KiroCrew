/** A hands-free capture whose duplex provider goes while speech-to-text still loads: it keeps
 *  its audio as before its first `ready`, and at a minute it stops and drains, losing nothing. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'

vi.mock('../hooks/mic', async importOriginal => ({
  ...await importOriginal<typeof import('../hooks/mic')>(),
  acquireMicStream: async () => ({ getAudioTracks: () => [{ label: 'Mic', enabled: true }], getTracks: () => [{ stop() {} }] }),
  createLevelMeter: () => () => {},
  activeDeviceId: () => 'dev-1',
}))

class Socket {
  static OPEN = 1
  static all: Socket[] = []
  readyState = 1
  sent: unknown[] = []
  onmessage: ((e: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  constructor(public url: string) { Socket.all.push(this) }
  send(data: unknown) { this.sent.push(data) }
  close() { if (this.readyState !== 3) { this.readyState = 3; this.onclose?.() } }
  frame(type: string) { this.onmessage?.({ data: JSON.stringify({ type }) }) }
  get bytes() { return this.sent.reduce<number>((n, d) => n + (d instanceof ArrayBuffer ? d.byteLength : 0), 0) }
}

let port: { onmessage: ((e: { data: ArrayBuffer }) => void) | null }

beforeEach(() => {
  Socket.all = []
  vi.stubGlobal('WebSocket', Socket)
  vi.stubGlobal('AudioContext', class {
    state = 'running'
    destination = {}
    audioWorklet = { addModule: async () => {} }
    createMediaStreamSource() { return { connect() {}, disconnect() {} } }
    close() { return Promise.resolve() }
  })
  vi.stubGlobal('AudioWorkletNode', class { port = (port = { onmessage: null }); connect() {} disconnect() {} })
  vi.stubGlobal('navigator', Object.assign(Object.create(navigator), { mediaDevices: { getUserMedia: () => {} } }))
  vi.resetModules()
})

afterEach(() => {
  vi.unstubAllGlobals()
})

it('keeps a minute of audio while the recognizer loads, stops, and sends all of it with the stop', async () => {
  // `streamingSupported` is read as the module loads, after the stubs above.
  const { useStreamingStt } = await import('../hooks/useStreamingStt')
  const duplex = await import('../lib/duplexVoice')
  duplex.setDuplexPicked(true)
  duplex.beginVoiceSession()
  const onStopped = vi.fn()
  const { result, unmount } = renderHook(() => useStreamingStt({ onPartial: vi.fn(), onFinal: vi.fn(), onStopped }))
  await act(async () => { await result.current.start({ endpoint: 'vad' }) })
  const [provider] = Socket.all
  await act(async () => { provider.frame('ready') })
  const speak = (seconds: number) => act(() => { while (seconds-- > 0) port.onmessage?.({ data: new ArrayBuffer(32000) }) })
  speak(2)
  expect(provider.bytes).toBe(64000)
  await act(async () => { provider.close() })
  const stt = Socket.all[1]
  speak(59)
  expect(result.current.recording).toBe(true)
  speak(1)
  expect(result.current.recording).toBe(false)
  expect(onStopped).toHaveBeenCalledTimes(1)
  await act(async () => { stt.frame('ready') })
  expect(stt.bytes).toBe(60 * 32000)
  expect(stt.sent.at(-1)).toBe(JSON.stringify({ type: 'stop' }))
  unmount()
})
