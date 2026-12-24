/** What the bell sheet tells the read rule it covers (lib/sheetCover.ts): a phone sheet until its
 *  slide-out ends, and nothing once its error card replaces it. */
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, render, waitFor } from '@testing-library/react'
import { Provider } from 'react-redux'
import { MemoryRouter } from 'react-router-dom'
import { createTestStore } from './helpers'
import { addNotification } from '../store/notificationsSlice'
import { LocalOverlayRoot } from '../components/overlayRoot'
import { NotificationSheet, useNotificationSheet } from '../shell/notifications/notificationSheet'
import { sheetCoversTranscript } from '../lib/sheetCover'
import type { Notification } from '../types'

const phone = vi.hoisted(() => ({ on: false }))
vi.mock('../hooks/useIsMobile', async orig => ({ ...(await orig<object>()), useIsMobile: () => phone.on }))
vi.mock('../components/notifications/NotificationDetailPanel', () => ({ default: () => { throw new Error('detail chunk failed') } }))

/** The real hook and sheet, as the shell header mounts them; `sheet()` reads the latest hook value. */
function setup() {
  const store = createTestStore()
  store.dispatch(addNotification({ kind: 'agent', ts: '1700000000.000001', title: 'Note', body: 'b', acked: false } as Notification))
  let latest: ReturnType<typeof useNotificationSheet> | null = null
  function Harness() { const s = useNotificationSheet(); latest = s; return <NotificationSheet sheet={s} /> }
  render(<Provider store={store}><MemoryRouter><LocalOverlayRoot hidden={false}><Harness /></LocalOverlayRoot></MemoryRouter></Provider>)
  return () => latest!
}

describe('the bell sheet as a cover of the transcript', () => {
  afterEach(() => { phone.on = false; vi.restoreAllMocks() })

  it('a phone sheet covers the transcript until its slide-out ends', async () => {
    phone.on = true
    const sheet = setup()
    act(() => { sheet().toggle() })
    expect(sheetCoversTranscript()).toBe(true)
    act(() => { sheet().closePanel() })
    expect(sheet().phase).toBe('closing')
    expect(sheetCoversTranscript()).toBe(true)
    await waitFor(() => expect(sheet().phase).toBe('closed'), { timeout: 3000 })
    expect(sheetCoversTranscript()).toBe(false)
  })

  it('the error card that replaces a failed detail card covers no transcript', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    const sheet = setup()
    act(() => { sheet().openPanelOn('1700000000.000001') })
    expect(sheet().selected).not.toBeNull()
    // The lazy detail module resolves, its render throws, and the error card's CoverRelease effect runs.
    await waitFor(() => expect(sheetCoversTranscript()).toBe(false), { timeout: 5000 })
  })
})
