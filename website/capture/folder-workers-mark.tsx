/**
 * Capture pages for a sidebar folder that holds a conductor's workers: the REAL
 * `ChatSidebar`, whose folder row reads "+1 in <conductor>" beside the count of the rows
 * it lists. The page's file name picks the state, since a capture route has no query:
 *   folder-workers-mark   the list at rest
 *   folder-workers-tip    subfolder contents counted, the mark hovered, its tip open
 *   folder-workers-board  board columns, with and without the conductor
 */
import './memoryStorage'
import { noteFeaturePreviewLockKnown } from '../src/utils/editionLocks'
import { MIN, at, localRow, mountLocalSidebar, prepareLocalSidebar } from './localSidebarFixture'

const tip = location.pathname.includes('folder-workers-tip')
const board = location.pathname.includes('folder-workers-board')

noteFeaturePreviewLockKnown()
prepareLocalSidebar(new URLSearchParams(location.search))
localStorage.setItem('mc-sidebar-lane', 'tree')
localStorage.setItem('mc-sidebar-width', board ? '900' : '420')
localStorage.setItem('mc-chat-config', JSON.stringify({ tagColumnsEnabled: board, countSubfolderContents: tip }))

const CONDUCTOR = 'kirocrew-conductor'
const worker = { key: 'c-worker', title: 'Benchmark the index', agent: 'kirocrew', status: 'working', group: 'working', last_activity: at(2 * MIN), ledger_item: '', created_by: 'c-root' }
const ANSWERS: Record<string, unknown> = {
  '/api/chat/folders': [
    { id: 'f-search', name: 'Embedding search', order: 0 },
    ...(tip ? [{ id: 'f-bench', name: 'Benchmarks', order: 0, parent_id: 'f-search' }] : []),
    { id: 'f-plain', name: 'Release notes', order: 1 },
  ],
  '/api/chat/tags': [{ id: 't-doing', name: 'Doing', color: '#3b82f6', order: 0, status: true }, { id: 't-review', name: 'Review', color: '#22c55e', order: 1, status: true }],
  '/api/chat/tag-columns': board ? [
    { id: 'col-doing', name: 'Doing', tag_ids: ['t-doing'], mode: 'any', order: 0 },
    { id: 'col-review', name: 'Review', tag_ids: ['t-review'], mode: 'any', order: 1 },
  ] : [],
  '/api/chat/slots/c-root/crew-workers': { root: 'c-root', workers: [worker] },
  '/api/instances': { active: false, instances: [], warm_set_cap: 0 },
}
// Every API read is answered here: with no gateway behind the page, one that reached
// the dev server's proxy would draw an error notice over the rows.
const inner = window.fetch.bind(window)
window.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
  const { pathname } = new URL(input instanceof Request ? input.url : input, location.href)
  return pathname.startsWith('/api/')
    ? Promise.resolve(new Response(JSON.stringify(ANSWERS[pathname] ?? {}), { status: 200, headers: { 'content-type': 'application/json' } }))
    : inner(input, init)
}) as typeof window.fetch

mountLocalSidebar([
  { ...localRow({ key: 'c-root', title: 'Ship embedding search', agent: CONDUCTOR, last_ts: at(3 * MIN), last_message: 'One worker running.' }), folder_id: 'f-search', crew_mode_root: true, tags: ['t-doing'] },
  { ...localRow({ key: 'c-worker', title: worker.title, created_by: 'c-root', last_ts: at(2 * MIN), last_message: 'Indexing.' }), folder_id: 'f-search', pinned: true, crew_root: 'c-root' },
  ...(tip ? [{ ...localRow({ key: 'c-worker2', title: 'Compare recall', created_by: 'c-root', last_ts: at(4 * MIN), last_message: 'Recall measured.' }), folder_id: 'f-bench', crew_root: 'c-root' }] : []),
  { ...localRow({ key: 'c-plain', title: 'Compare vector stores', last_ts: at(9 * MIN), last_message: 'Three candidates.' }), folder_id: 'f-search', tags: ['t-review'] },
  { ...localRow({ key: 'c-notes', title: 'Draft the notes', last_ts: at(20 * MIN), last_message: 'Draft is ready.' }), folder_id: 'f-plain', tags: ['t-review'] },
], ['kirocrew', CONDUCTOR])

if (tip) {
  const timer = setInterval(() => {
    const mark = document.querySelector<HTMLElement>('[data-testid="folder-workers-mark"]')
    if (!mark) return
    clearInterval(timer)
    mark.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }))
  }, 300)
}
