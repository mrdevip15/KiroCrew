/**
 * The desktop agent panel's voice session over a duplex provider: one socket that
 * carries the microphone out and the reply's audio back.
 *
 * `voiceSessionSocket` stands where the speech-to-text socket stands, so the capture
 * does not know which one it has. When the provider's socket ends by itself, this one
 * goes on over the speech-to-text address under the same capture. The hands-free session
 * takes the words of an utterance with no end yet (`onProviderLost`), so they never join
 * the next one. The capture is told to `hold`: it keeps its audio, as it does before its
 * first `ready`, until the new recognizer is. The provider is then not tried again in this
 * voice session.
 *
 * Module state, as in `autoSpeakSlots.ts`: only the panel's document opens a hands-free
 * session, so in every other window nothing here is ever live.
 */
import { useSyncExternalStore } from 'react'

const DUPLEX_PATH = '/api/computer-use/desktop-agent/voice'
/** The gateway's `MAX_SAY_CHARS`: a longer sentence goes to text-to-speech. */
const MAX_SAY_CHARS = 2000

/** The gateway's codes for an end that is no failure: the owner changed the choice or
 *  what it needs, or the session reached its longest time. */
const EXPECTED_ENDS: ReadonlySet<unknown> = new Set(['duplex_provider_changed', 'duplex_max_duration'])

/** `done`: it was read. `cut`: it was stopped, or ended with some of it heard, so nothing
 *  reads it again. `tts`: nothing of it was heard, and text-to-speech reads it. */
export type SaidHow = 'done' | 'cut' | 'tts'

export interface Reading {
  /** What the gateway has read in the sentence's place: markup out, secrets masked. */
  onSentence: (text: string) => void
  /** One WAV piece, and with the first one the words the provider really says. */
  onAudio: (wavBase64: string, words?: string) => void
}

/** How this voice session's provider went: by itself (`failed`) or as expected (`ended`). */
export type ProviderEnd = 'failed' | 'ended'

interface Asked {
  id: string
  heard: boolean
  reading: Reading
  settle: (how: SaidHow) => void
}

/** The panel's newest State: the owner picked a provider this edition has. */
let picked = false
/** This voice session uses it: `picked` when the session opened, until it fails. */
let inUse = false
let providerEnd: ProviderEnd | null = null
let live: DuplexSocket | null = null
const listeners = new Set<() => void>()

const lost = new Set<() => void>()

function setProviderEnd(next: ProviderEnd | null): void {
  if (providerEnd === next) return
  providerEnd = next
  listeners.forEach(tell => tell())
}

/** Hear that the provider went in the middle of a capture, before speech-to-text says
 *  anything; returns the unsubscribe. */
export function onProviderLost(listener: () => void): () => void {
  lost.add(listener)
  return () => { lost.delete(listener) }
}

function setLive(next: DuplexSocket | null): void {
  live = next
}

export function setDuplexPicked(next: boolean): void {
  picked = next
}

/** A hands-free session opened: a provider picked by now is its provider. */
export function beginVoiceSession(): void {
  inUse = picked
  setProviderEnd(null)
}

/** How this voice session's provider went, or null while it has not. */
export function useProviderEnd(): ProviderEnd | null {
  return useSyncExternalStore(
    tell => {
      listeners.add(tell)
      return () => { listeners.delete(tell) }
    },
    () => providerEnd,
  )
}

/** Whether a provider holds the voice session now. */
export function duplexLive(): boolean {
  return live !== null
}

/** The socket of a hands-free capture: the provider's while one is in use, else the
 *  speech-to-text one at *sttUrl*. */
export function voiceSessionSocket(sttUrl: string): WebSocket {
  if (!inUse) return new WebSocket(sttUrl)
  // It has every member the capture uses of a WebSocket, and no other.
  return new DuplexSocket(sttUrl) as unknown as WebSocket
}

/** Have the provider read *text*, one sentence at a time, and answer what became of it. */
export function sayDuplex(id: string, text: string, reading: Reading): Promise<SaidHow> {
  return live && text.length <= MAX_SAY_CHARS ? live.say(id, text, reading) : Promise.resolve('tts')
}

/** Stop the sentence the provider reads now, if any, and answer its id. */
export function interruptDuplex(): string | null {
  return live?.interrupt() ?? null
}

class DuplexSocket {
  binaryType: BinaryType = 'arraybuffer'
  onmessage: ((ev: MessageEvent) => void) | null = null
  onclose: ((ev: CloseEvent) => void) | null = null
  onerror: ((ev: Event) => void) | null = null

  private ws: WebSocket
  /** The provider's socket carries this session; false once it fell back. */
  private duplex = true
  private ending = false
  private asked: Asked | null = null

  constructor(private sttUrl: string) {
    const url = new URL(sttUrl)
    url.pathname = url.pathname.replace('/api/ws/stt', DUPLEX_PATH)
    url.search = ''
    this.ws = this.open(url.href)
  }

  get readyState(): number {
    return this.ws.readyState
  }

  send(data: string | ArrayBuffer): void {
    if (typeof data === 'string') { // only the capture's stop frame is text
      this.ending = true
      this.release()
    }
    this.ws.send(data)
  }

  close(): void {
    this.ending = true
    this.release()
    this.ws.close()
  }

  say(id: string, text: string, reading: Reading): Promise<SaidHow> {
    return new Promise(resolve => {
      this.asked = { id, heard: false, reading, settle: resolve }
      this.ws.send(JSON.stringify({ type: 'say', id, text }))
    })
  }

  interrupt(): string | null {
    const id = this.asked?.id ?? null
    if (id === null) return null
    this.settle('cut')
    if (this.ws.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify({ type: 'interrupt' }))
    return id
  }

  private open(url: string): WebSocket {
    const ws = new WebSocket(url)
    ws.binaryType = 'arraybuffer'
    ws.onmessage = ev => { if (this.ws === ws) this.receive(ev) }
    ws.onclose = ev => {
      if (this.ws !== ws) return
      if (this.duplex && !this.ending) this.fallBack('failed')
      else {
        this.release()
        this.onclose?.(ev)
      }
    }
    // A provider's socket that fails closes too, and that is handled there.
    ws.onerror = ev => { if (this.ws === ws && !this.duplex) this.onerror?.(ev) }
    return ws
  }

  private receive(ev: MessageEvent): void {
    if (typeof ev.data !== 'string') return
    let frame: { type?: unknown; id?: unknown; audio?: unknown; text?: unknown; reason?: unknown; words?: unknown; code?: unknown }
    try { frame = JSON.parse(ev.data) } catch { return }
    if (!this.duplex) {
      this.onmessage?.(ev)
      return
    }
    switch (frame.type) {
      case 'sentence':
        if (this.asked && frame.id === this.asked.id && typeof frame.text === 'string') this.asked.reading.onSentence(frame.text)
        return
      case 'speech':
        if (this.asked && frame.id === this.asked.id && typeof frame.audio === 'string') {
          this.asked.heard = true
          this.asked.reading.onAudio(frame.audio, typeof frame.words === 'string' ? frame.words : undefined)
        }
        return
      case 'said':
        if (!this.asked || frame.id !== this.asked.id) return
        this.settle(frame.reason === 'done' ? 'done' : frame.reason === 'interrupted' ? 'cut' : 'tts')
        return
      case 'error':
        // A capture that is ending has sent its stop: nothing new opens for it.
        if (this.ending) this.ws.close()
        else this.fallBack(EXPECTED_ENDS.has(frame.code) ? 'ended' : 'failed')
        return
      case 'ready':
        setLive(this)
        break
    }
    this.onmessage?.(ev)
  }

  /** The provider's socket ended by itself: go on over speech-to-text. */
  private fallBack(how: ProviderEnd): void {
    const ended = this.ws
    this.duplex = false
    inUse = false
    this.ws = this.open(this.sttUrl)
    ended.close()
    this.release()
    lost.forEach(tell => tell())
    this.onmessage?.(new MessageEvent('message', { data: JSON.stringify({ type: 'hold' }) }))
    setProviderEnd(how)
  }

  /** No sentence is with the provider any more. */
  private release(): void {
    if (live === this) setLive(null)
    this.settle(this.asked?.heard ? 'cut' : 'tts')
  }

  private settle(how: SaidHow): void {
    const asked = this.asked
    this.asked = null
    asked?.settle(how)
  }
}
