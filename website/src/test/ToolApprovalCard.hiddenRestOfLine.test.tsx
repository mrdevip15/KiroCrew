/**
 * The approval card's warning that a credential was masked together with the
 * rest of its line: shown when the command box or the call's input holds that
 * tag, so a person never allows a call without knowing part of it is hidden,
 * and never for the tag that masks the value alone.
 */
import { describe, it, expect, vi } from 'vitest'
import { screen } from '@testing-library/react'
import { renderWithProviders, createTestStore } from './helpers'
import ChatInput from '../components/ChatInput'
import { defaultProps, stateWithApproval } from './approvalCardFixtures'

vi.mock("@radix-ui/react-dropdown-menu", async () => await import("./__mocks__/@radix-ui/react-dropdown-menu"))

const AFTER = '[REDACTED: credential and text after it]'
const warning = () => screen.queryByTestId('approval-hidden-rest-of-line')

function stateWith(meta: Record<string, unknown>) {
  const state = stateWithApproval()
  Object.assign(state.chat!.messages[1].meta!, meta)
  return state
}

describe('the approval card warning for a line hidden after a credential', () => {
  it('shows under a shell command that holds the tag', () => {
    const command = `$env:API_KEY = '${AFTER}`
    renderWithProviders(<ChatInput {...defaultProps} />, {
      store: createTestStore(stateWith({ full_command: command, tool_input: JSON.stringify({ command }) })),
    })
    expect(warning()?.textContent).toBe('A credential and the rest of its line are hidden, so this may run more than is shown.')
  })

  it('shows for a tool call whose input holds the tag', () => {
    renderWithProviders(<ChatInput {...defaultProps} />, {
      store: createTestStore(stateWith({
        is_shell: '', tool_kind: 'other', tool_name: 'run_script', mcp_server: 'scripts',
        full_command: undefined, base_command: undefined,
        tool_input: JSON.stringify({ script: `$env:API_KEY = '${AFTER}` }),
      })),
    })
    expect(warning()).not.toBeNull()
  })

  it('stays away when only the value is masked', () => {
    const command = "$env:API_KEY = '[REDACTED: credential]'; Remove-Item -Recurse -Force ./build"
    renderWithProviders(<ChatInput {...defaultProps} />, {
      store: createTestStore(stateWith({ full_command: command, tool_input: JSON.stringify({ command }) })),
    })
    expect(warning()).toBeNull()
    expect(screen.getByTestId('approval-command').textContent).toContain('Remove-Item -Recurse -Force ./build')
  })
})
