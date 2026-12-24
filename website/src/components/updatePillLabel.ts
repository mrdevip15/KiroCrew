import type { UpdateState } from '../hooks/useUpdateSubscription'
import { i18nT } from '../i18n/t'
import type { StatusData } from '../types'

/** An install's progress ends with `done`, `failed` or `error`; `restarting` belongs to a restart. */
export const isInstallStep = (step?: string) =>
  !!step && !['done', 'failed', 'error', 'restarting'].includes(step)

/**
 * The step a waiting update is at, or null while it is only available. One source
 * for the top-bar pill and the setup screen. Apart from UpdatePill.tsx, whose
 * chunk loads lazily, because the setup screen is in the entry bundle.
 */
export function updateStepLabel(
  status: StatusData | null | undefined, desktop: UpdateState | null | undefined, installing: boolean,
): string | null {
  if (desktop?.state === 'downloading') {
    return typeof desktop.percent === 'number'
      ? i18nT('components.updatePill.downloading_percent', { percent: Math.round(desktop.percent) })
      : i18nT('components.updatePill.downloading')
  }
  // The desktop app's quit-time install: the app is about to quit for it.
  if (desktop?.state === 'installing') return i18nT('components.updatePill.installing')
  if (desktop?.state === 'downloaded' || status?.update_restart_ready === true) return i18nT('components.updatePill.update_ready')
  // The gateway is building the update beside the running one, until it is installed or fails.
  if (installing) return i18nT('components.updatePill.installing')
  return status?.update_armed_version ? i18nT('components.updatePill.update_when_i_restart') : null
}
