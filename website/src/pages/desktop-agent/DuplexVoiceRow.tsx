import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { SettingsSelect } from '../../components/settings'
import { Btn } from '../../components/ui'
import ErrorNotice from '../../components/ErrorNotice'
import SpeechProviderNotice from '../../components/SpeechProviderNotice'
import { api } from '../../api/client'
import { isNotFoundError } from '../../api/apiError'
import { parseSpeechProviders, speechProviderNotice } from '../../lib/speechProviders'
import { i18nT } from '../../i18n/t'

const CHOICE_QUERY_KEY = ['duplex-voice-choice'] as const

/** Who hears and speaks live in the panel's voice session; nothing when this edition has no
 *  such provider. One is picked only once the owner allows what the line under it says. */
export default function DuplexVoiceRow() {
  const queryClient = useQueryClient()
  const { data, error, refetch, isFetching } = useQuery({ queryKey: CHOICE_QUERY_KEY, queryFn: () => api.getDuplexVoiceChoice() })
  /** The provider picked in the list and not allowed yet. */
  const [asking, setAsking] = useState('')
  const save = useMutation({
    mutationFn: (name: string) => api.setDuplexVoiceChoice(name),
    onSuccess: next => {
      setAsking('')
      queryClient.setQueryData(CHOICE_QUERY_KEY, next)
    },
  })
  const providers = parseSpeechProviders(data?.providers)
  // A gateway without the route has no provider either.
  if (!data && error && !isNotFoundError(error)) {
    return (
      <div className="flex flex-wrap items-center gap-2 py-1.5">
        {/* No hand-off: the limit fields under More on this page hold drafts that commit on blur. */}
        <ErrorNotice variant="inline" message={i18nT('desktopAgent.card.live_voice_unread')} testId="desktop-agent-live-voice-unread" className="min-w-0" />
        <Btn onClick={() => { void refetch() }} disabled={isFetching} busy={isFetching} data-testid="desktop-agent-live-voice-retry">
          {i18nT('pages.settings.computerUsePanel.retry')}
        </Btn>
      </div>
    )
  }
  if (!data || !providers) return null
  const shown = asking || data.chosen
  const named = providers.find(p => p.name === shown)
  const notice = speechProviderNotice(providers, shown)
  const pick = (name: string) => {
    save.reset()
    if (name && name !== data.chosen) setAsking(name)
    else {
      setAsking('')
      if (name !== data.chosen) save.mutate(name)
    }
  }
  return (
    <div data-testid="desktop-agent-live-voice">
      {/* no-config-key: keystone duplex_voice_choice.json, not a config path */}
      <SettingsSelect
        label={i18nT('desktopAgent.card.live_voice')}
        value={named ? shown : ''}
        options={['', ...providers.map(p => p.name)]}
        optionLabels={[i18nT('desktopAgent.card.shortcut_off'), ...providers.map(p => p.label || p.name)]}
        onChange={pick}
        disabled={save.isPending}
      />
      {named && (
        <div className="flex items-center justify-between gap-2 pb-1.5 text-[12px] text-muted">
          <span data-testid="desktop-agent-live-voice-notice">{i18nT('desktopAgent.card.live_voice_hears', { provider: named.label || named.name })}</span>
          {asking && (
            <Btn onClick={() => save.mutate(asking)} disabled={save.isPending} busy={save.isPending} data-testid="desktop-agent-live-voice-allow">
              {i18nT('desktopAgent.card.allow')}
            </Btn>
          )}
        </div>
      )}
      {/* No hand-off on either: the limit fields under More on this page hold drafts that commit on blur. */}
      {notice && <SpeechProviderNotice entry={notice} testId="desktop-agent-live-voice-status" askAgent={false} />}
      <ErrorNotice variant="inline" message={save.isError ? i18nT('desktopAgent.card.save_failed') : null} testId="desktop-agent-live-voice-error" className="pb-1" />
    </div>
  )
}
