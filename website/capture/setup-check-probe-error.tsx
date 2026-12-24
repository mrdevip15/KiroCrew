/**
 * Isolated capture entry for KiroPrerequisiteGate's probe diagnostic
 * (PR #9646): when the gateway's kiro-cli probe raises, the backend backstop
 * degrades it to a 200 not-ready body carrying `probe_error` / `probe_status`,
 * and the "Setup check unavailable" screen now names the failing probe and its
 * exit status instead of showing no reason at all.
 *
 * Mounts the REAL gate with the same providers the app gives it. The
 * `/api/kiro-prerequisite` response comes from the capture script's route
 * interception (gateway-free) — see scripts/capture-9646-closeout.mjs for the
 * status fixture. The children are a stand-in dashboard that must NOT render
 * (the gate blocks on the diagnostic).
 *
 * Theme comes from the query string: ?theme=dark|light
 *
 * ?scene=update|check-failed needs no script: it stubs the reads itself and shows
 * the end of the setup screen with an update waiting, or after a failed check.
 */
import { createRoot } from 'react-dom/client'
import { Provider } from 'react-redux'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

import KiroPrerequisiteGate from '../src/components/KiroPrerequisiteGate'
import { api } from '../src/api/client'
import { initI18n } from '../src/i18n/all'
import { store } from '../src/store'
import '../src/index.css'

const params = new URLSearchParams(location.search)
const theme = params.get('theme') || 'dark'
document.documentElement.setAttribute('data-theme', theme === 'light' ? 'kiro-light' : 'kiro-dark')

const scene = params.get('scene')
if (scene) {
  api.kiroPrerequisite = () => Promise.resolve({
    platform: 'Linux', installed: false, authenticated: false, ready: false, initial_setup_complete: false,
    setup_allowed: true, kiro_cli_unused: true, sandbox_backend_available: true,
  }) as unknown as ReturnType<typeof api.kiroPrerequisite>
  api.kirocrewConfig = () => Promise.resolve({ agent: { acp_backend: 'claude' } }) as ReturnType<typeof api.kirocrewConfig>
  api.acpBackends = () => Promise.resolve({
    backends: [{
      id: 'claude', policy_id: 'claude', selectable: true, independent_setup: true, installed: 'missing',
      missing_components: [], install_command: 'npm install -g @anthropic-ai/claude-code', restart_required: false,
    }],
  }) as unknown as ReturnType<typeof api.acpBackends>
  api.status = () => Promise.resolve(scene === 'check-failed'
    ? { update_check_status: 'failed' }
    : { update_available: true, update_latest_version: '9.9.9' }) as ReturnType<typeof api.status>
}

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })

initI18n('en')
createRoot(document.getElementById('root')!).render(
  <Provider store={store}>
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <div className="h-screen bg-bg text-text" data-capture-root>
          <KiroPrerequisiteGate>
            <div data-capture-dashboard>Dashboard loaded</div>
          </KiroPrerequisiteGate>
        </div>
      </MemoryRouter>
    </QueryClientProvider>
  </Provider>,
)
