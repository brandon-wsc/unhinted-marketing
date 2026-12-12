#!/bin/bash
# A hook payload carries no cwd, so the hook cannot tell which worktree
# `gh pr create` targets — resolving `git rev-parse` here (even relative
# to DEVIN_PROJECT_DIR) always sees the main checkout. Instead of
# checking in the wrong tree, the Devin and Claude Code paths rewrite the
# command via `updatedInput`: the `gh pr create` token is wrapped in
# .agents/hooks/pr-gate-check.sh, which runs inside the agent's shell
# and verifies stamps against the real worktree's HEAD before exec'ing
# the wrapped command. Cursor's beforeShellExecution cannot rewrite
# input, so that path runs the shared check from the hook's own cwd —
# correct when the workspace root is the working tree, stale when a
# session rooted elsewhere drives commands in a worktree.
#
# Claude Code (v2.0.10+) rewrites through hookSpecificOutput.updatedInput,
# which replaces the whole tool_input object — the untouched fields
# (description, timeout, run_in_background) ride along so the rewritten
# call survives input validation. A Bash matcher also fires for Monitor
# shell commands in Claude Code, where updatedInput has no effect.
# The claude branch pairs permissionDecision "ask" with updatedInput so
# the rewritten command is shown for consent (a combination the hooks
# reference documents since v2.1.0 — code.claude.com/docs/en/hooks);
# with no decision, auto mode denies a hook-changed call.
#
# Devin CLI loads .claude/settings.json hooks natively — read_config_from.
# claude, default on since v2026.3.20-2 (docs.devin.ai/cli/reference/
# configuration/read-config-from) — and reports its shell tool as "exec",
# which takes the devin output shape below.
#
# Stamps are written by the skills in the agent's own cwd — open-pr
# stamps after the comment-sicko sweep, code-review stamps itself —
# never here: a PostToolUse hook only sees DEVIN_PROJECT_DIR and would
# stamp the wrong tree's HEAD.

set -u

input=$(cat)

GH_PR_CREATE_INVOCATION_RE='(^|[;&|`$(])[[:space:]]*gh[[:space:]]+pr[[:space:]]+create([^[:alnum:]_-]|$)'
WRAP_TO='\1 bash "$(git rev-parse --show-toplevel)/.agents/hooks/pr-gate-check.sh" gh pr create\2'

antigravity_event=$(printf '%s' "$input" | jq -r '.hookEventName // empty' 2>/dev/null)
hook_event=$(printf '%s' "$input" | jq -r '.hook_event_name // empty' 2>/dev/null)

if [ -n "$antigravity_event" ]; then
  [ "$antigravity_event" = "PreToolUse" ] || exit 0
  harness="antigravity"
  cmd=$(printf '%s' "$input" | jq -r '.toolCall.args.CommandLine // empty')
elif [ -n "$hook_event" ]; then
  [ "$hook_event" = "PreToolUse" ] || exit 0
  shell_tool=$(printf '%s' "$input" | jq -r '.tool_name // empty' 2>/dev/null)
  if [ "$shell_tool" = "Bash" ]; then
    harness="claude"
  elif [ -n "$shell_tool" ] && [ "$shell_tool" != "exec" ]; then
    # Claude Code fires a Bash-matcher hook on other shell-bearing tools
    # (Monitor) where updatedInput has no effect — nothing to gate.
    exit 0
  else
    harness="devin"
  fi
  cmd=$(printf '%s' "$input" | jq -r '.tool_input.command // empty')
else
  harness="cursor"
  cmd=$(printf '%s' "$input" | jq -r '.command // empty' 2>/dev/null)
fi

[ -n "$cmd" ] || exit 0
printf '%s' "$cmd" | grep -qE "$GH_PR_CREATE_INVOCATION_RE" || exit 0

rewrite_command() {
  printf '%s' "$cmd" | sed -E "s#$GH_PR_CREATE_INVOCATION_RE#$WRAP_TO#g"
}

case "$harness" in
  antigravity)
    jq -n --arg c "$(rewrite_command)" \
      '{decision: "ask", reason: "PR gate: verifying comment-sicko and code-review stamps before gh pr create", overwrite: {CommandLine: $c}}'
    ;;
  devin)
    jq -n --arg c "$(rewrite_command)" \
      '{hookSpecificOutput: {hookEventName: "PreToolUse", updatedInput: {command: $c}}}'
    ;;
  claude)
    printf '%s' "$input" | jq -c --arg c "$(rewrite_command)" \
      '{hookSpecificOutput: {hookEventName: "PreToolUse", permissionDecision: "ask", updatedInput: (.tool_input | .command = $c)}}'
    ;;
  cursor)
    cd "${DEVIN_PROJECT_DIR:-.}" || exit 0
    reason=$(bash .agents/hooks/pr-gate-check.sh 2>&1) || {
      jq -n --arg r "$reason" \
        '{permission: "deny", agent_message: $r, user_message: "Blocked: run the comment-sicko sweep and the code-review pass on the diff before creating the PR — see .agents/skills/open-pr."}'
      exit 0
    }
    echo '{"permission": "allow"}'
    ;;
esac

exit 0
