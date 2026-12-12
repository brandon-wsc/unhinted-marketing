#!/bin/bash
# Claude Code's updatedInput replaces the whole tool_input object, so the
# rewritten command carries the untouched fields (description, timeout,
# run_in_background) along instead of dropping them.
# Pair permissionDecision "ask" with updatedInput so the rewritten command
# is shown for consent; with no decision, auto mode can deny a changed call.
#
# Devin CLI loads .claude/settings.json hooks natively (read_config_from)
# and names its shell tool "exec", which takes the devin output shape below.

set -u

input=$(cat)
command -v jq >/dev/null 2>&1 || exit 0

GH_PR_CREATE_INVOCATION_RE='(^|[;&|`$(])[[:space:]]*((env[[:space:]]+|[A-Za-z_][A-Za-z0-9_]*=[^[:space:]]*[[:space:]]+)*)gh[[:space:]]+pr[[:space:]]+create([^[:alnum:]_-]|$)'
WRAP_COMMAND='\1\2bash "$(git rev-parse --show-toplevel)/.agents/hooks/pr-gate-check.sh" gh pr create\4'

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
  printf '%s' "$cmd" | sed -E "s#$GH_PR_CREATE_INVOCATION_RE#$WRAP_COMMAND#g"
}

case "$harness" in
  antigravity)
    jq -n --arg c "$(rewrite_command)" \
      '{decision: "ask", reason: "PR gate: verifying comment-sicko and code-review stamps before gh pr create", overwrite: {CommandLine: $c}}'
    ;;
  devin)
    printf '%s' "$input" | jq -c --arg c "$(rewrite_command)" \
      '{hookSpecificOutput: {hookEventName: "PreToolUse", updatedInput: (.tool_input | .command = $c)}}'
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
