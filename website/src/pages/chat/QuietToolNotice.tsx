import { useState } from 'react'
import { useAppSelector } from '../../store'
import { slotRowByKey } from '../../store/slotIndex'
import { useBrowserLiveInControl } from '../../hooks/useBrowserLive'
import { useSecondClock } from '../../hooks/useSecondClock'
import { i18nT } from '../../i18n/t'
import { mcpIdentityFromTitle } from '../../utils/toolCallTitle'

/** How long a running tool call may show nothing new before its row says so. */
export const QUIET_TOOL_MS = 120_000

/** Calls that print nothing while they work as they should. A sub-agent call's
 *  progress shows on the sub-agents' own cards; the names mirror
 *  `HARNESS_SUBAGENT_TOOLS` and `CORE_SUBAGENT_TOOLS` (acp/tool_silence.py). */
const SILENT_TOOLS = new Set(['invoke_sub_agent', 'use_subagent', 'subagent', 'agent_crew', 'spawn_run', 'spawn_continue', 'spawn_sub_agents', 'wait', 'ask_question'])

/** Whether silence says nothing about this call. claude and opencode title their
 *  own sub-agent call with its task, so only its `think` kind tells it apart;
 *  opencode fuses an MCP name as `kirocrew-core_<tool>`; a title may end in ` (mcp)`.
 *  Another server's same-named tool does not count; the harness's stamps win. */
export function isSilentCall(name: string, kind: string, mcpServer = '', toolName = ''): boolean {
  const title = name.trim().toLowerCase().replace(/\s*\([a-z0-9 ._-]+\)$/, '')
  const named = mcpIdentityFromTitle(title)
  const server = mcpServer || named?.server || 'kirocrew-core'
  const tool = mcpIdentityFromTitle(toolName)?.tool ?? (toolName || named?.tool || title.replace(/^kirocrew-core_/, ''))
  return kind === 'think' || (server === 'kirocrew-core' && SILENT_TOOLS.has(tool.toLowerCase()))
}

/** Says that a running call has shown nothing new for `QUIET_TOOL_MS`, counted
 *  from its start or, once it printed something, from its newest output. Off
 *  while the turn waits on the person, whose wait it is to end. */
export function QuietToolNotice({ slot, start, output, outputAt }: { slot: string | null; start: number; output: string; outputAt: number }) {
  // Output with no recorded time (a transcript read mid-call) counts from now.
  const [seen, setSeen] = useState(() => ({ output, at: Date.now() }))
  if (seen.output !== output) setSeen({ output, at: Date.now() })
  const since = Math.max(start, outputAt || (output ? seen.at : 0))
  const waitingOnUser = useAppSelector(s => {
    const row = slot ? slotRowByKey(s.dashboard.slots, slot) : undefined
    return !!row?.pending_approval || !!row?.needs_input
  })
  const browserInControl = useBrowserLiveInControl(slot)
  const quiet = useSecondClock(now => now - since >= QUIET_TOOL_MS)
  if (!quiet || waitingOnUser || browserInControl) return null
  return <span role="status" data-testid="tool-quiet">{i18nT('pages.chat.chatFooter.stalled')}</span>
}
