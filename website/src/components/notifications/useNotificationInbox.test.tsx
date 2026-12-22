/**
 * The bell's inbox with its real hook: a half-picked answer survives closing
 * and reopening the sheet, a follow-up row says its sentence once, and a note
 * cut from a live `[OPTIONS:]` reply is listed once with it and is never read by
 * the client when that item leaves: only the gateway's settle (its ack frame)
 * reads it. A `send_message` note names no reply, so it is a row of its own.
 */
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'
import { act, configure, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { useState } from 'react'
import { Provider } from 'react-redux'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { api } from '../../api/client'
import { sseConnected, sseSlots } from '../../store/dashboardSlice'
import { ackNotificationByTs, addNotification, unackNotificationByTs } from '../../store/notificationsSlice'
import * as transport from '../../chat-core/transport/sendTurn'
import { loadDrafts } from '../../utils/chatDrafts'
import type { ChatSlot, Notification } from '../../types'
import { createTestStore } from '../../test/helpers'
import { InboxWithCard } from './InboxWithCard.testHarness'
import { SMART_NOTIFICATION_CACHE_KEY } from '../../utils/smartNotification'
import { useNotificationInbox, WithNotificationInbox } from './useNotificationInbox'

vi.mock('../../pages/chat/useJevAutoSend', () => ({ useJevAutoSend: () => false }))

const QUESTION = { slot: 's1', ask_id: 'q1', questions: [{ question: 'Which scope?', options: [{ label: 'Backend' }, { label: 'Frontend' }] }] }
const OPTIONS_ROW: ChatSlot = { key: 's2', title: 'PR fix', messages: 3, running: false, has_options: true, options: ['Rerun', 'Leave it'], last_message: 'The Windows test timed out. Rerun or leave it?' }
const ASKS: Notification = { kind: 'agent', title: 'Rerun?', body: '1. Rerun\n2. Leave it', ts: '1700000000.1', inbox: 'waiting', asks_user: true, slot: 's2' }

function Harness() {
  const inbox = useNotificationInbox()
  const [shown, setShown] = useState(true)
  const noop = () => {}
  return <>
    <button type="button" onClick={() => setShown(v => !v)}>toggle sheet</button>
    {shown && <InboxWithCard inbox={inbox} onOpenChat={noop} onOpenUrl={noop} />}
  </>
}

function setup({ slots, notes = [], questions = [], inboxRead, summaries = false }: { slots: ChatSlot[]; notes?: Notification[]; questions?: unknown[]; inboxRead?: () => Promise<unknown>; summaries?: boolean }) {
  const read = vi.spyOn(api, 'notificationInbox').mockImplementation((inboxRead ?? (async () => ({ enabled: true, items: [] }))) as never)
  vi.spyOn(api, 'pendingQuestions').mockResolvedValue(Object.assign(questions, { resolved: {} }) as never)
  vi.spyOn(api, 'approvals').mockResolvedValue([])
  vi.spyOn(api, 'kirocrewConfig').mockResolvedValue({ session_summary: { enabled: summaries } } as never)
  const ack = vi.spyOn(api, 'ackNotification').mockResolvedValue(new Response('{}'))
  const store = createTestStore()
  store.dispatch(sseConnected())
  store.dispatch(sseSlots(slots))
  for (const n of notes) store.dispatch(addNotification(n))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><Provider store={store}><MemoryRouter>
    <Harness />
  </MemoryRouter></Provider></QueryClientProvider>)
  return { store, ack, read, client }
}

/** The list's rows, apart from any list the open card's own text draws. */
const rows = () => within(screen.getByRole('list', { name: 'Waiting on you' })).getAllByRole('listitem')

// What a card draws from the gateway waits on a chain: the config read settles, the live
// list builds, and only then is the inbox read asked for. A loaded worker needs longer
// than the default second for it.
configure({ asyncUtilTimeout: 5000 })

beforeEach(() => vi.restoreAllMocks())
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('useNotificationInbox', () => {
  it('keeps a half-picked answer across closing and reopening the sheet', async () => {
    setup({ slots: [{ key: 's1', title: 'Scope', messages: 1, running: false, needs_input: true }], questions: [QUESTION] })
    const frontend = await screen.findByRole('button', { name: 'Frontend' })
    fireEvent.click(frontend)
    expect(frontend).toHaveAttribute('aria-pressed', 'true')
    fireEvent.click(screen.getByRole('button', { name: 'toggle sheet' }))
    expect(screen.queryByRole('button', { name: 'Frontend' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'toggle sheet' }))
    expect(await screen.findByRole('button', { name: 'Frontend' })).toHaveAttribute('aria-pressed', 'true')
  })

  describe('a wait that ends while its card holds an unsent answer', () => {
    const CARD = { slot: 's1', card_id: 'c1', native: true, questions: [{ question: 'Which scope?', options: [{ label: 'Backend' }, { label: 'Frontend' }] }] }
    const asks: ChatSlot = { key: 's1', title: 'Scope', messages: 1, running: false, needs_input: true }
    /** The rows still on the list: one that is leaving is drawn until it has collapsed. */
    const listed = () => document.querySelectorAll('[data-inbox-item]:not([data-inbox-leaving])')
    const composer = () => (loadDrafts() as Record<string, string | undefined>).s1 ?? ''
    const type = async (text: string) => fireEvent.change(await screen.findByLabelText('Custom answer'), { target: { value: text } })
    /** The question is answered in its chat: the gateway no longer lists it. */
    const end = async (store: ReturnType<typeof setup>['store'], client: QueryClient) => {
      vi.spyOn(api, 'pendingQuestions').mockResolvedValue(Object.assign([], { resolved: {} }) as never)
      act(() => { store.dispatch(sseSlots([{ ...asks, needs_input: false, has_options: false }])) })
      await act(async () => { await client.invalidateQueries({ queryKey: ['command-center', 'questions'] }) })
    }
    beforeEach(() => localStorage.clear())
    afterEach(() => localStorage.clear())

    it('leaves the list, and a pick made on it goes with it', async () => {
      const { store, client } = setup({ slots: [asks], questions: [CARD] })
      fireEvent.click(await screen.findByRole('button', { name: 'Frontend' }))
      await end(store, client)
      await waitFor(() => expect(screen.queryByTestId('notification-inbox-card')).toBeNull())
      expect(listed()).toHaveLength(0)
      expect(composer()).toBe('')
      expect(screen.queryByText(/so your answers weren't sent/)).toBeNull()
    })

    it.each([
      ['a question card', { slots: [asks], questions: [CARD] }],
      ['a choice a reply offers', { slots: [{ ...OPTIONS_ROW, key: 's1' }] }],
    ])('puts the words typed on %s into the chat, and says so', async (_what, waits) => {
      const { store, client } = setup(waits)
      await type('Only the parser')
      await end(store, client)
      expect(await screen.findByText(/so your answers weren't sent/)).toBeInTheDocument()
      expect(composer()).toBe('Only the parser')
      expect(listed()).toHaveLength(0)
    })

    it('puts the whole answer back when its send was refused because the wait was over', async () => {
      vi.spyOn(transport, 'sendTurn').mockResolvedValue({ status: 'refused', body: { code: 'wait_over' }, reason: 'gateway text' } as never)
      const { store, client } = setup({ slots: [asks], questions: [CARD] })
      fireEvent.click(await screen.findByRole('button', { name: 'Frontend' }))
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Send answer/ })) })
      await end(store, client)
      expect(await screen.findByText(/so your answers weren't sent/)).toBeInTheDocument()
      expect(composer()).toBe('Frontend')
    })

    it('puts nothing back while the answer that ended it is still being sent', async () => {
      let sent: (receipt: unknown) => void = () => {}
      vi.spyOn(transport, 'sendTurn').mockImplementation(() => new Promise(resolve => { sent = resolve }) as never)
      vi.spyOn(api, 'dismissQuestionCard').mockResolvedValue({} as never)
      const { store, client } = setup({ slots: [asks], questions: [CARD] })
      await type('Only the parser')
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Send answer/ })) })
      // The answer's own row ends the wait before the send returns.
      await end(store, client)
      await act(async () => { sent({ status: 'dispatched', body: {} }) })
      expect(composer()).toBe('')
      expect(screen.queryByText(/so your answers weren't sent/)).toBeNull()
      expect(listed()).toHaveLength(0)
    })
  })

  it('a notice this tab made itself is taken off the list here, with nothing asked of the gateway', async () => {
    const own: Notification = { kind: 'agent', title: 'Could not start a session', body: 'The model is gone.', ts: '1700000000.7', priority: 'critical', _local: true }
    const { store, ack } = setup({ slots: [], notes: [own] })
    fireEvent.click(within(await screen.findByTestId('notification-inbox-card')).getByRole('button', { name: 'Mark read' }))
    expect(ack).not.toHaveBeenCalled()
    expect(store.getState().notifications.items).toEqual([])
  })

  it("titles a follow-up row with the reply, so the card's sentence shows once", async () => {
    setup({ slots: [OPTIONS_ROW] })
    expect((await screen.findAllByText('The Windows test timed out. Rerun or leave it?')).length).toBeGreaterThan(0)
    expect(within(screen.getByTestId('notification-inbox-card')).getAllByText('The session is waiting for your choice.')).toHaveLength(1)
  })

  it("joins the gateway's context onto the live item", async () => {
    setup({ slots: [OPTIONS_ROW], inboxRead: async () => ({ enabled: true, items: [
      { id: 'options:s2:', slot: 's2', brief: { reply: { text: 'Two ways to go.\n\nRerun, or leave it.', truncated: false } }, context: { request: { text: 'Make the CI green', truncated: false } } },
    ] }) })
    expect(await screen.findByText('Make the CI green')).toBeInTheDocument()
    expect(await screen.findByText('Rerun, or leave it.')).toBeInTheDocument()
  })

  it("a second wait in the same chat never shows the first wait's context", async () => {
    const CHANGE: ChatSlot = { key: 's3', title: 'Config', messages: 2, running: false, needs_full_chat: true, last_activity_ts: '2026-12-22T10:00:00' }
    const reply = (request: string) => ({ enabled: true, items: [{ id: 'chat:s3', slot: 's3', context: { request: { text: request, truncated: false } } }] })
    let second: (v: unknown) => void = () => {}
    const reads = [async () => reply('Raise the cache size'), () => new Promise(resolve => { second = resolve })]
    const { store } = setup({ slots: [CHANGE], inboxRead: () => (reads.shift() ?? reads[0])() as Promise<unknown> })
    expect(await screen.findByText('Raise the cache size')).toBeInTheDocument()
    // The first change card was resolved and the person asked for another: the same
    // chat waits again, with newer activity.
    act(() => { store.dispatch(sseSlots([{ ...CHANGE, last_activity_ts: '2026-12-22T10:05:00' }])) })
    await waitFor(() => expect(screen.queryByText('Raise the cache size')).toBeNull())
    act(() => second(reply('Turn the cache off')))
    expect(await screen.findByText('Turn the cache off')).toBeInTheDocument()
  })

  it('turning session summaries off drops the summary intent a brief already shows', async () => {
    let intent: string | null = 'Ship the release'
    const { client } = setup({ slots: [OPTIONS_ROW], summaries: true, inboxRead: async () => ({ enabled: true, items: [
      { id: 'options:s2:', slot: 's2', context: { ...(intent ? { intent: { initial_intent: { text: intent, truncated: false } } } : {}), request: { text: 'Make the CI green', truncated: false } } },
    ] }) })
    expect((await screen.findAllByText(/Ship the release/)).length).toBeGreaterThan(0)
    intent = null
    // Turned off in another tab: the config refresh is all this one hears.
    vi.spyOn(api, 'kirocrewConfig').mockResolvedValue({ session_summary: { enabled: false } } as never)
    await act(async () => { await client.invalidateQueries({ queryKey: ['kirocrewConfig'] }) })
    await waitFor(() => expect(screen.queryAllByText(/Ship the release/)).toHaveLength(0))
    expect((await screen.findAllByText(/Make the CI green/)).length).toBeGreaterThan(0)
  })

  it('a failed context read leaves the list and the answer working, with no notice of its own', async () => {
    const { read } = setup({ slots: [{ key: 's1', title: 'Scope', messages: 1, running: false, needs_input: true }], questions: [QUESTION],
      inboxRead: async () => { throw new Error('inbox read failed') } })
    const frontend = await screen.findByRole('button', { name: 'Frontend' })
    await waitFor(() => expect(read).toHaveBeenCalled())
    fireEvent.click(frontend)
    expect(frontend).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: /Send answer/ })).toBeEnabled()
    expect(screen.queryByRole('alert')).toBeNull()
    expect(screen.queryByTestId('notification-inbox-brief')).toBeNull()
  })

  it('a failed inbox read is retried on its own, so a recovered gateway still reaches the card', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let calls = 0
    const note: Notification = { kind: 'agent', title: 'Renew the cert', body: 'It expires Friday.', ts: '1700000000.9', inbox: 'waiting' }
    const { read } = setup({ slots: [], notes: [note],
      inboxRead: async () => { calls += 1; if (calls === 1) throw new Error('inbox read failed'); return { enabled: true, items: [] } } })
    await waitFor(() => expect(read).toHaveBeenCalledTimes(1))
    // Settled: nothing else asks again before the retry interval.
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    expect(read).toHaveBeenCalledTimes(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(26_000) })
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2))
  })

  it("lists a Bot's reply note once as its live choice, and leaves reading it to the gateway when the choice is answered", async () => {
    const row: ChatSlot = { ...OPTIONS_ROW, options_ts: '2026-12-22T07:37:41.768396+00:00' }
    const reply: Notification = { kind: 'agent', channel: 'system.member', title: 'notifbot', body: 'Rerun or leave it?\n[OPTIONS: Rerun | Leave it]',
      ts: '1700000000.2', inbox: 'waiting', slot: 's2', reply_ts: '2026-12-22T07:37:41.768396+00:00' }
    const { store, ack } = setup({ slots: [row], notes: [reply] })
    await screen.findAllByText('The Windows test timed out. Rerun or leave it?')
    expect(rows()).toHaveLength(1)
    act(() => { store.dispatch(sseSlots([{ ...row, running: true }])) })
    expect((await screen.findAllByText('notifbot')).length).toBeGreaterThan(0)
    expect(ack).not.toHaveBeenCalled()
    act(() => { store.dispatch(ackNotificationByTs(reply.ts)) })
    await waitFor(() => expect(screen.getByTestId('notification-inbox-empty')).toBeInTheDocument())
    expect(ack).not.toHaveBeenCalled()
  })

  it('lists an asks_user note beside the live choice, and leaves it unread when that choice is answered', async () => {
    const { store, ack } = setup({ slots: [OPTIONS_ROW], notes: [ASKS] })
    await screen.findAllByText('The Windows test timed out. Rerun or leave it?')
    expect(rows()).toHaveLength(2)
    act(() => { store.dispatch(sseSlots([{ ...OPTIONS_ROW, running: true }])) })
    await waitFor(() => expect(rows()).toHaveLength(1))
    expect((await screen.findAllByText('Rerun?')).length).toBeGreaterThan(0)
    expect(ack).not.toHaveBeenCalled()
  })

  it('a folded choice whose chat closes becomes the note on its own, unread, and the client sends no ack', async () => {
    const reply: Notification = { ...ASKS, asks_user: undefined, reply_ts: 'r1' }
    const { store, ack } = setup({ slots: [{ ...OPTIONS_ROW, options_ts: 'r1' }], notes: [reply] })
    await screen.findAllByText('The Windows test timed out. Rerun or leave it?')
    expect(rows()).toHaveLength(1)
    expect(screen.queryByText('Rerun?')).toBeNull()
    // The chat is closed without an answer: its live choice leaves the list.
    act(() => { store.dispatch(sseSlots([])) })
    expect((await screen.findAllByText('Rerun?')).length).toBeGreaterThan(0)
    // The live row collapses away; the note stays as the one row.
    await waitFor(() => expect(rows()).toHaveLength(1))
    expect(store.getState().notifications.items.find(n => n.ts === reply.ts)?.acked).toBeFalsy()
    expect(ack).not.toHaveBeenCalled()
  })

  it('a refused Mark read brings the note back with the reason', async () => {
    const lone: Notification = { kind: 'cron', title: 'Renew the cert', body: 'It expires Friday.', ts: '1700000000.9', inbox: 'waiting', slot: 's9' }
    const { ack } = setup({ slots: [], notes: [lone], inboxRead: async () => ({ enabled: true, items: [
      { id: `note:${lone.ts}`, slot: 's9', answer: [{ action: 'ack', method: 'POST', path: '/api/notifications/ack', body: { ts: lone.ts } }] },
    ] }) })
    ack.mockRejectedValueOnce(new Error('403'))
    const read = await within(screen.getByTestId('notification-inbox-card')).findByRole('button', { name: 'Mark read' })
    await act(async () => { fireEvent.click(read) })
    // It names the note: the card open by then can be another item's.
    expect(await screen.findByText("Couldn't take “Renew the cert” off the list. Try again.")).toBeInTheDocument()
    expect(screen.getAllByText('Renew the cert').length).toBeGreaterThan(0)
  })

  it('a refused Mark read opens nothing when the note is later read elsewhere', async () => {
    const at = (ts: string, title: string): Notification => ({ kind: 'cron', title, body: '', ts, inbox: 'waiting' })
    const [older, newer] = [at('1700000000.1', 'Renew the cert'), at('1700000000.2', 'Pay the invoice')]
    const { ack, store } = setup({ slots: [], notes: [older, newer], inboxRead: async () => ({ enabled: true, items: [older, newer].map(n => (
      { id: `note:${n.ts}`, slot: null, answer: [{ action: 'ack', method: 'POST', path: '/api/notifications/ack', body: { ts: n.ts } }] })) }) })
    ack.mockRejectedValueOnce(new Error('500'))
    const off = await within(screen.getByTestId('notification-inbox-card')).findByRole('button', { name: 'Mark read' })
    await act(async () => { fireEvent.click(off) })
    await screen.findByText(/Couldn't take .* off the list\. Try again\./)
    const refused = ack.mock.calls[0][0] as string
    // Open the refused note again, as it is back on the list, then read it from another window.
    if (!document.querySelector(`[data-inbox-item="note:${refused}"] [aria-expanded="true"]`)) {
      fireEvent.click(document.querySelector(`[data-inbox-item="note:${refused}"] [data-inbox-toggle]`)!)
    }
    act(() => { store.dispatch(ackNotificationByTs(refused)) })
    await waitFor(() => expect(rows()).toHaveLength(1))
    // Not this window's press, so no other request opens under the person's pointer.
    expect(screen.queryByTestId('notification-inbox-card')).toBeNull()
  })

  it('Done on a one-time reminder removes the note, as its answer says', async () => {
    const reminder: Notification = { kind: 'cron', channel: 'system.cron', one_shot: true, title: 'Call the bank', body: '', ts: '1700000000.8', inbox: 'waiting' }
    const remove = vi.spyOn(api, 'deleteNotification').mockResolvedValue(new Response('{}') as never)
    const { store, ack } = setup({ slots: [], notes: [reminder], inboxRead: async () => ({ enabled: true, items: [
      { id: `note:${reminder.ts}`, slot: null, answer: [{ action: 'dismiss', method: 'DELETE', path: '/api/notifications', body: { ts: reminder.ts } }] },
    ] }) })
    const done = await within(screen.getByTestId('notification-inbox-card')).findByRole('button', { name: 'Done' })
    await act(async () => { fireEvent.click(done) })
    await waitFor(() => expect(remove).toHaveBeenCalledWith(reminder.ts))
    expect(ack).not.toHaveBeenCalled()
    expect(store.getState().notifications.items).toEqual([])
  })

  it('a read answered before the gateway sees the setting on is asked again', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    let calls = 0
    const { read } = setup({ slots: [OPTIONS_ROW], inboxRead: async () => {
      calls += 1
      return calls === 1 ? { enabled: false, items: [] } : { enabled: true, items: [
        { id: 'options:s2:', slot: 's2', context: { request: { text: 'Make the CI green', truncated: false } } },
      ] }
    } })
    await waitFor(() => expect(read).toHaveBeenCalledTimes(1))
    await act(async () => { await vi.advanceTimersByTimeAsync(31_000) })
    expect(await screen.findByText('Make the CI green')).toBeInTheDocument()
  })

  it('an unsent answer is still there when the setting is turned off and on again', async () => {
    localStorage.setItem(SMART_NOTIFICATION_CACHE_KEY, '1')
    onTestFinished(() => localStorage.removeItem(SMART_NOTIFICATION_CACHE_KEY))
    let on = true
    vi.spyOn(api, 'kirocrewConfig').mockImplementation(async () => ({ dashboard: { smart_notification: on } }) as never)
    vi.spyOn(api, 'notificationInbox').mockResolvedValue({ enabled: true, items: [] })
    vi.spyOn(api, 'pendingQuestions').mockResolvedValue(Object.assign([QUESTION], { resolved: {} }) as never)
    vi.spyOn(api, 'approvals').mockResolvedValue([])
    const ring = vi.spyOn(api, 'notifications').mockResolvedValue({ notifications: [], unread: 0 } as never)
    const store = createTestStore()
    store.dispatch(sseConnected())
    store.dispatch(sseSlots([{ key: 's1', title: 'Scope', messages: 1, running: false, needs_input: true }]))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={client}><Provider store={store}><MemoryRouter>
      <WithNotificationInbox>{inbox => inbox ? <InboxWithCard inbox={inbox} /> : <p>every note</p>}</WithNotificationInbox>
    </MemoryRouter></Provider></QueryClientProvider>)
    fireEvent.click(await screen.findByRole('button', { name: 'Frontend' }))
    const flip = async (next: boolean) => { on = next; await act(async () => { await client.invalidateQueries({ queryKey: ['kirocrewConfig'] }) }) }
    await flip(false)
    expect(await screen.findByText('every note')).toBeInTheDocument()
    expect(ring).not.toHaveBeenCalled()
    await flip(true)
    expect(await screen.findByRole('button', { name: 'Frontend' })).toHaveAttribute('aria-pressed', 'true')
    // Turned on, the stored notes are read again: this tab may hold fewer than the gateway.
    await waitFor(() => expect(ring).toHaveBeenCalledTimes(1))
  })

  it("an unsent answer is still there in the phone chat page's own bell", async () => {
    localStorage.setItem(SMART_NOTIFICATION_CACHE_KEY, '1')
    onTestFinished(() => localStorage.removeItem(SMART_NOTIFICATION_CACHE_KEY))
    vi.spyOn(api, 'kirocrewConfig').mockResolvedValue({ dashboard: { smart_notification: true } } as never)
    vi.spyOn(api, 'notificationInbox').mockResolvedValue({ enabled: true, items: [] })
    vi.spyOn(api, 'pendingQuestions').mockResolvedValue(Object.assign([QUESTION], { resolved: {} }) as never)
    vi.spyOn(api, 'approvals').mockResolvedValue([])
    const store = createTestStore()
    store.dispatch(sseConnected())
    store.dispatch(sseSlots([{ key: 's1', title: 'Scope', messages: 1, running: false, needs_input: true }]))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    // The top bar draws one bell on the chat page and another everywhere else.
    const view = (where: string) => <QueryClientProvider client={client}><Provider store={store}><MemoryRouter>
      <WithNotificationInbox key={where}>{inbox => inbox && <InboxWithCard inbox={inbox} />}</WithNotificationInbox>
    </MemoryRouter></Provider></QueryClientProvider>
    const { rerender } = render(view('home'))
    fireEvent.click(await screen.findByRole('button', { name: 'Frontend' }))
    rerender(view('chat'))
    expect(await screen.findByRole('button', { name: 'Frontend' })).toHaveAttribute('aria-pressed', 'true')
  })

  it("an answer refused after the phone changed bells still goes back to the chat", async () => {
    localStorage.setItem(SMART_NOTIFICATION_CACHE_KEY, '1')
    onTestFinished(() => localStorage.clear())
    let sent: (receipt: unknown) => void = () => {}
    vi.spyOn(transport, 'sendTurn').mockImplementation(() => new Promise(resolve => { sent = resolve }) as never)
    vi.spyOn(api, 'kirocrewConfig').mockResolvedValue({ dashboard: { smart_notification: true } } as never)
    vi.spyOn(api, 'notificationInbox').mockResolvedValue({ enabled: true, items: [] })
    vi.spyOn(api, 'approvals').mockResolvedValue([])
    vi.spyOn(api, 'pendingQuestions').mockResolvedValue(Object.assign([], { resolved: {} }) as never)
    const row = { ...OPTIONS_ROW, key: 's1' }
    const store = createTestStore()
    store.dispatch(sseConnected())
    store.dispatch(sseSlots([row]))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const view = (where: string) => <QueryClientProvider client={client}><Provider store={store}><MemoryRouter>
      <WithNotificationInbox key={where}>{inbox => inbox && <InboxWithCard inbox={inbox} />}</WithNotificationInbox>
    </MemoryRouter></Provider></QueryClientProvider>
    const { rerender } = render(view('home'))
    fireEvent.change(await screen.findByRole('textbox'), { target: { value: 'Only the parser' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: /Send answer/ })) })
    rerender(view('chat'))
    // Another window's answer ended the wait, so this one is refused.
    act(() => { store.dispatch(sseSlots([{ ...row, has_options: false, options: [], running: true }])) })
    await act(async () => { sent({ status: 'refused', body: { code: 'wait_over' }, reason: 'gateway text' }) })
    expect(await screen.findByText(/so your answers weren't sent/)).toBeInTheDocument()
    expect((loadDrafts() as Record<string, string | undefined>).s1).toBe('Only the parser')
  })

  it("a note's Mark read waits for the gateway's read, and a failed read says why it is missing", async () => {
    const lone: Notification = { kind: 'cron', title: 'Renew the cert', body: 'It expires Friday.', ts: '1700000000.9', inbox: 'waiting', slot: 's9' }
    setup({ slots: [], notes: [lone], inboxRead: async () => { throw new Error('inbox read failed') } })
    expect(await screen.findByText("Couldn't check whether you can take this off the list. The button shows once that check works.")).toBeInTheDocument()
    expect(within(screen.getByTestId('notification-inbox-card')).queryByRole('button', { name: 'Mark read' })).toBeNull()
  })

  it("a note marked unread gets its buttons once the gateway has saved that", async () => {
    const note: Notification = { ...ASKS, title: 'Reminder', slot: undefined }
    // The first read is answered before the gateway saved the note as unread, so it leaves it out.
    let saved = false
    const { store, read } = setup({
      slots: [], notes: [{ ...note, acked: true }],
      inboxRead: async () => ({ enabled: true, items: saved ? [{ id: `note:${note.ts}`, note_ts: note.ts, kind: 'note', slot: '', answer: [{ action: 'ack' }] }] : [] }),
    })
    act(() => { store.dispatch(unackNotificationByTs(note.ts)) })
    await waitFor(() => expect(read).toHaveBeenCalledTimes(1))
    expect(await screen.findByRole('heading', { name: 'Reminder' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Mark read' })).toBeNull()
    saved = true
    act(() => { store.dispatch(unackNotificationByTs(note.ts)) })
    expect(await screen.findByRole('button', { name: 'Mark read' })).toBeInTheDocument()
  })

  it('a later choice in the same chat does not take the unsent pick made for the earlier one', async () => {
    const first: ChatSlot = { ...OPTIONS_ROW, options_ts: 'r1' }
    const { store } = setup({ slots: [first] })
    const rerun = await screen.findByRole('button', { name: 'Rerun' })
    fireEvent.click(rerun)
    expect(rerun).toHaveAttribute('aria-pressed', 'true')
    act(() => { store.dispatch(sseSlots([{ ...first, options_ts: 'r2' }])) })
    // The earlier choice is gone, and its card with it; the later one opens unpicked.
    await waitFor(() => expect(screen.queryByTestId('notification-inbox-card')).toBeNull())
    fireEvent.click(document.querySelector('[data-inbox-item*="r2"] [data-inbox-toggle]')!)
    expect(await screen.findByRole('button', { name: 'Rerun' })).toHaveAttribute('aria-pressed', 'false')
  })

  it('lists an asks_user note on its own when no live item offers its choices', async () => {
    const { ack } = setup({ slots: [{ ...OPTIONS_ROW, has_options: false, options: [] }], notes: [ASKS] })
    expect((await screen.findAllByText('Rerun?')).length).toBeGreaterThan(0)
    expect(ack).not.toHaveBeenCalled()
  })
})
