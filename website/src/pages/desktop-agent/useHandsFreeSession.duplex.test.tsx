/** The roll of a hands-free capture while a duplex provider reads a reply on that capture's socket. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { act } from '@testing-library/react'
import { disarmForSend, endHandsFreeSessionCase, flush, mount, openSession, resetHandsFreeSessionCase, startsPlaying, stopsPlaying } from '../../test/handsFreeSessionSetup'
import { ROLL_AFTER_MS, SOUND_WITHOUT_WORDS_MS } from './handsFree'

vi.mock('../../lib/duplexVoice', () => ({ beginVoiceSession: () => {}, duplexLive: () => true, onProviderLost: () => () => {} }))

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  resetHandsFreeSessionCase()
})
afterEach(() => {
  vi.useRealTimers()
  endHandsFreeSessionCase()
})

it('waits for the reply to end, so its voice does not change half way', async () => {
  const view = mount()
  await openSession(view)
  startsPlaying(view, 'One is done.')
  await act(async () => { vi.advanceTimersByTime(ROLL_AFTER_MS + SOUND_WITHOUT_WORDS_MS) })
  expect(disarmForSend).not.toHaveBeenCalled()
  stopsPlaying(view)
  await act(async () => { vi.advanceTimersByTime(SOUND_WITHOUT_WORDS_MS) })
  await flush()
  expect(disarmForSend).toHaveBeenCalledTimes(1)
})
