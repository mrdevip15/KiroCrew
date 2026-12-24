/** Settings > Computer Use: who hears and speaks live, only when this edition has such a provider. */
import { beforeEach, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { api } from '../../api/client'
import { ApiError } from '../../api/apiError'
import { renderWithProviders } from '../../test/helpers'
import { i18nT } from '../../i18n/t'
import DuplexVoiceRow from './DuplexVoiceRow'

const ACME = { name: 'acme', label: 'Acme Live', builtin: false, available: true, reason: null, action: null, error: false }
const hears = i18nT('desktopAgent.card.live_voice_hears', { provider: 'Acme Live' })
const off = i18nT('desktopAgent.card.shortcut_off')

let read: ReturnType<typeof vi.spyOn>
let save: ReturnType<typeof vi.spyOn>

beforeEach(() => {
  vi.restoreAllMocks()
  read = vi.spyOn(api, 'getDuplexVoiceChoice').mockResolvedValue({ chosen: '', providers: [ACME] })
  save = vi.spyOn(api, 'setDuplexVoiceChoice').mockImplementation(async provider => ({ chosen: provider, providers: [ACME] }))
})

async function pick(option: string) {
  await userEvent.click(await screen.findByRole('combobox'))
  await userEvent.click(await screen.findByRole('option', { name: option }))
}

it.each([
  ['with no provider registered', () => read.mockResolvedValue({ chosen: '', providers: [] })],
  ['when the gateway has no such route', () => read.mockRejectedValue(new ApiError(404, 'not found'))],
])('draws nothing %s', async (_case, answer) => {
  answer()
  const { container } = renderWithProviders(<DuplexVoiceRow />)
  await waitFor(() => expect(read).toHaveBeenCalled())
  await waitFor(() => expect(container.querySelector('[data-testid="desktop-agent-live-voice"]')).toBeNull())
})

it('says that the choices could not be read, and reads them again', async () => {
  read.mockRejectedValueOnce(new Error('500'))
  renderWithProviders(<DuplexVoiceRow />)
  expect(await screen.findByTestId('desktop-agent-live-voice-unread')).toHaveAttribute('role', 'alert')
  await userEvent.click(screen.getByTestId('desktop-agent-live-voice-retry'))
  expect(await screen.findByTestId('desktop-agent-live-voice')).toBeVisible()
})

it('picks a provider only once the owner allowed what it hears', async () => {
  renderWithProviders(<DuplexVoiceRow />)
  await pick('Acme Live')
  expect(screen.getByText(hears)).toBeVisible()
  expect(save).not.toHaveBeenCalled()
  await userEvent.click(screen.getByTestId('desktop-agent-live-voice-allow'))
  await waitFor(() => expect(save).toHaveBeenCalledWith('acme'))
  await waitFor(() => expect(screen.queryByTestId('desktop-agent-live-voice-allow')).toBeNull())
  expect(screen.getByText(hears)).toBeVisible()
})

it('turns it off at once, and says so when that failed', async () => {
  read.mockResolvedValue({ chosen: 'acme', providers: [ACME] })
  save.mockRejectedValue(new Error('500'))
  renderWithProviders(<DuplexVoiceRow />)
  await pick(off)
  await waitFor(() => expect(save).toHaveBeenCalledWith(''))
  expect(await screen.findByTestId('desktop-agent-live-voice-error')).toHaveTextContent(i18nT('desktopAgent.card.save_failed'))
})
