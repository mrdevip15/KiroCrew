/**
 * KiroPrerequisiteGate: the way from a setup screen to Settings, and the update
 * waiting there. The screen covers the whole app, so it carries both itself.
 */
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { useLocation } from 'react-router-dom'
import { beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'
import KiroPrerequisiteGate from '../components/KiroPrerequisiteGate'
import type { UpdateState } from '../hooks/useUpdateSubscription'
import { recallActivePane, rememberActivePane } from '../lib/activePaneMemory'
import { setDesktopUpdateAvailable } from '../store/dashboardSlice'
import { setActiveId } from '../store/instancesSlice'
import { createTestStore, renderWithProviders } from './helpers'

vi.mock('../api/client', async () => ({
  ApiError: (await import('../api/apiError')).ApiError,
  api: {
    kiroPrerequisite: vi.fn(),
    kirocrewConfig: vi.fn(),
    acpBackends: vi.fn(),
    kasBundleStatus: vi.fn(),
    status: vi.fn(),
    onboardingImportScan: vi.fn(),
  },
}))

vi.mock('../providers/adapters/acp', () => ({ clearCachedModels: vi.fn(), rereadModelsAfterSwitch: vi.fn() }))

import { api } from '../api/client'
import { FirstRunChapters, useFirstRunChapters } from '../shell/boot/firstRun'
import { status } from './KiroPrerequisiteGateTestUtils'

// Waits cover the chain: prerequisite status -> config and backends reads -> setup
// screen -> /api/status -> reminders config (read only once an update is due).
const WAIT = { timeout: 5_000 }
const noop = () => {}

/** The app behind the gate: where it opened, and the real first-run chapters, both still owed. */
function App() {
  const flags = { onboarded: false, importOnboarded: false, markOnboarded: noop }
  const firstRun = useFirstRunChapters({ ...flags, themeBootReady: true })
  return (
    <>
      <div data-testid="app-at">{useLocation().pathname}</div>
      <div data-testid="chapter">{String(firstRun.showAgentImport || firstRun.showOnboarding)}</div>
      <FirstRunChapters firstRun={firstRun} {...flags} markImportOnboarded={noop} />
    </>
  )
}

const render = (store = createTestStore()) =>
  renderWithProviders(<KiroPrerequisiteGate><App /></KiroPrerequisiteGate>, { store })
const openSettings = () => screen.findByRole('button', { name: 'Open Settings' }, WAIT)

describe('KiroPrerequisiteGate way to Settings', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    vi.mocked(api.kiroPrerequisite).mockResolvedValue(status())
    vi.mocked(api.kirocrewConfig).mockResolvedValue({ agent: { acp_backend: 'kiro' } })
    vi.mocked(api.acpBackends).mockResolvedValue({ backends: [] })
    vi.mocked(api.kasBundleStatus).mockResolvedValue({ engine_choice: 'engine' } as never)
    vi.mocked(api.status).mockResolvedValue({ version: '1.0.0', update_available: false, update_latest_version: '1.0.0' })
    vi.mocked(api.onboardingImportScan).mockResolvedValue({ sources: [], skipped: [], merge_only: true } as never)
  })

  it.each([
    { name: 'Set up Kiro', overrides: {} },
    { name: 'no Kiro CLI', overrides: { kiro_cli_unused: true } },
    { name: 'Kiro Agent', overrides: { kas_bundle_route: true, kiro_cli_unused: true } },
    { name: 'sandbox', overrides: { sandbox_unavailable: true, sandbox_failure_kind: 'no_backend' } },
    { name: 'outdated CLI, established install', overrides: { installed: true, acp_supported: false, initial_setup_complete: true } },
  ])('opens Agent Harness from the $name screen, with nothing over it', async ({ overrides }) => {
    vi.mocked(api.kiroPrerequisite).mockResolvedValue(status(overrides))
    render()

    fireEvent.click(await openSettings())

    expect(await screen.findByTestId('app-at')).toHaveTextContent('/settings/agent')
    expect(screen.getByTestId('app-at')).toBeVisible()
    expect(screen.getByTestId('chapter')).toHaveTextContent('false')
    expect(screen.queryByTestId('setup-settings-exit')).toBeNull()
  })

  it.each(['Open Settings', 'Open update settings'])('brings the local Crew forward on "%s"', async (name) => {
    vi.mocked(api.status).mockResolvedValue({ update_available: true })
    rememberActivePane('work-box')
    onTestFinished(() => rememberActivePane(null))
    const store = createTestStore()
    store.dispatch(setActiveId('work-box'))
    render(store)
    fireEvent.click(await screen.findByRole('button', { name }, WAIT))
    expect(await screen.findByTestId('app-at')).toBeVisible()
    expect(recallActivePane()).toBeNull()
    expect(store.getState().instances.activeId).toBeNull()
  })

  it('stops the setup polling once left, and probes again for a closed LTS gate', async () => {
    const { queryClient } = render()
    const refetch = () => act(() => queryClient.refetchQueries({ queryKey: ['kiro-prerequisite'] }))
    const interval = (key: string) => {
      const query = queryClient.getQueryCache().find({ queryKey: [key] })!
      const every = query.observers[0].options.refetchInterval
      return typeof every === 'function' ? every(query) : every
    }
    await openSettings()
    await waitFor(() => expect(interval('acpBackends')).toBe(30_000), WAIT)
    expect(interval('kiro-prerequisite')).toBe(5_000)

    fireEvent.click(await openSettings())
    await screen.findByTestId('app-at')
    expect([interval('kiro-prerequisite'), interval('acpBackends')]).toEqual([30_000, false])
    await refetch()
    expect(api.kiroPrerequisite).toHaveBeenLastCalledWith(false)

    vi.mocked(api.kiroPrerequisite).mockResolvedValue(status({ lts_login_required: true }))
    await refetch()
    expect(interval('kiro-prerequisite')).toBe(5_000)
    await refetch()
    expect(api.kiroPrerequisite).toHaveBeenLastCalledWith('auto')
  })

  it.each([
    { name: 'a teammate', overrides: { setup_allowed: false } },
    { name: 'a closed LTS gate', overrides: { lts_login_required: true } },
  ])('offers no way past the screen to $name', async ({ overrides }) => {
    vi.mocked(api.kiroPrerequisite).mockResolvedValue(status(overrides))
    render()

    await screen.findByRole('main', undefined, WAIT)
    await waitFor(() => expect(screen.queryByTestId('app-at')).toBeNull(), WAIT)
    expect(screen.queryByRole('button', { name: 'Open Settings' })).toBeNull()
    expect(api.status).not.toHaveBeenCalled()
  })

  it('names the waiting version and opens About for it', async () => {
    vi.mocked(api.status).mockResolvedValue({ update_available: true, update_latest_version: '9.9.9' })
    render()

    expect(await screen.findByTestId('setup-update-notice', undefined, WAIT)).toHaveTextContent('Kiro Crew 9.9.9 is available.')
    fireEvent.click(screen.getByRole('button', { name: 'Open update settings' }))

    expect(await screen.findByTestId('app-at')).toHaveTextContent('/settings/about')
  })

  it.each([
    { fields: { update_restart_ready: true }, line: 'Update ready' },
    { fields: { update_armed_version: '9.9.9' }, line: 'Update when I restart' },
    { fields: { update_available: true, version: '1.0.0', update_latest_version: '1.0.0' }, line: 'Update available' },
    { fields: { update_available: true, update_progress: { step: 'building', detail: '' } }, line: 'Installing update' },
    { fields: { update_available: true, update_progress: { step: 'failed', detail: '' } }, line: 'Update available' },
  ])('says "$line" as the top-bar pill does', async ({ fields, line }) => {
    vi.mocked(api.status).mockResolvedValue(fields)
    render()
    expect(await screen.findByTestId('setup-update-notice', undefined, WAIT)).toHaveTextContent(line)
  })

  it.each([
    { name: 'the status read failed', read: () => Promise.reject(new Error('unreachable')) },
    { name: 'the release check failed', read: () => Promise.resolve({ update_check_status: 'failed' as const }) },
  ])('says so when $name, and still opens Settings', async ({ read }) => {
    vi.mocked(api.status).mockImplementation(read)
    render()

    expect(await screen.findByTestId('setup-update-error', undefined, WAIT)).toHaveTextContent("Couldn't check for updates.")
    expect(screen.queryByTestId('setup-update-notice')).toBeNull()
    fireEvent.click(await openSettings())
    expect(await screen.findByTestId('app-at', undefined, WAIT)).toHaveTextContent('/settings/agent')
  })

  it("shows the desktop app's own update", async () => {
    const store = createTestStore()
    store.dispatch(setDesktopUpdateAvailable(true))
    render(store)
    expect(await screen.findByTestId('setup-update-notice', undefined, WAIT)).toHaveTextContent('Update available')
  })

  it('shows a desktop update still waiting for consent after a reload', async () => {
    vi.stubGlobal('updateAPI', { onState: () => noop, getInfo: async () => ({ lastState: { state: 'found', version: '9.9.9' } }) })
    onTestFinished(() => { vi.unstubAllGlobals() })
    render()
    expect(await screen.findByText('Kiro Crew 9.9.9 is available.', undefined, WAIT)).toBeVisible()
  })

  it("follows the desktop app's update from a failed check to install", async () => {
    let push: (state: UpdateState) => void = noop
    vi.stubGlobal('updateAPI', { onState: (cb: typeof push) => { push = cb; return noop } })
    onTestFinished(() => { vi.unstubAllGlobals() })
    render()
    await openSettings()
    act(() => push({ state: 'error', phase: 'check', version: '1.0.0' }))
    expect(await screen.findByTestId('setup-update-error', undefined, WAIT)).toHaveTextContent("Couldn't check for updates.")
    expect(screen.queryByTestId('setup-update-notice')).toBeNull()
    // A recheck's event names the running version, so the line then names none.
    for (const [state, line] of [['found', '9.9.9 is available'], ['checking', 'Update available'], ['downloading', 'Downloading'], ['downloaded', 'Update ready'], ['installing', 'Installing update']] as const) {
      act(() => push({ state, version: state === 'checking' ? '1.0.0' : '9.9.9' }))
      await waitFor(() => expect(screen.getByTestId('setup-update-notice')).toHaveTextContent(line), WAIT)
      expect(screen.queryByTestId('setup-update-error')).toBeNull()
    }
    // A later failed check is reported beside the update already found.
    act(() => push({ state: 'error', phase: 'check', version: '1.0.0' }))
    expect(await screen.findByTestId('setup-update-error', undefined, WAIT)).toHaveTextContent("Couldn't check for updates.")
    expect(screen.getByTestId('setup-update-notice')).toHaveTextContent('Update available')
  })

  it.each([
    { name: 'the next status read fails', next: () => Promise.reject(new Error('unreachable')), line: '9.9.9 is available' },
    { name: 'the release check fails with an update armed', next: () => Promise.resolve({ update_check_status: 'failed' as const, update_armed_version: '9.9.9' }), line: 'Update when I restart' },
  ])('keeps the update line and reports the failure when $name', async ({ next, line }) => {
    vi.mocked(api.status).mockResolvedValue({ update_available: true, update_latest_version: '9.9.9' })
    const { queryClient } = render()
    await screen.findByTestId('setup-update-notice', undefined, WAIT)

    vi.mocked(api.status).mockImplementation(next)
    await act(() => queryClient.refetchQueries({ queryKey: ['setup-update-status'] }))

    expect(await screen.findByTestId('setup-update-error', undefined, WAIT)).toHaveTextContent("Couldn't check for updates.")
    expect(screen.getByTestId('setup-update-notice')).toHaveTextContent(line)
  })

  it.each([{ required: false }, { required: true }])(
    'follows "Remind me about updates" when off (required: $required)', async ({ required }) => {
      vi.mocked(api.kirocrewConfig).mockResolvedValue({
        agent: { acp_backend: 'kiro' }, dashboard: { update_reminders: false },
      })
      vi.mocked(api.status).mockResolvedValue({ update_available: true, update_required: required })
      const { queryClient } = render()

      await openSettings()
      await waitFor(() => expect(queryClient.getQueryData(['setup-update-status'])).toBeDefined(), WAIT)
      await waitFor(() => expect(screen.queryAllByTestId('setup-update-notice')).toHaveLength(required ? 1 : 0), WAIT)
    },
  )
})
