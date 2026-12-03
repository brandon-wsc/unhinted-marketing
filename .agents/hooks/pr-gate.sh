#!/bin/bash
# Wired from .agents/hooks.json (Antigravity PreToolUse run_command / PostToolUse invoke_subagent),
# .devin/hooks.v1.json (PreToolUse exec / PostToolUse run_subagent),
# and .cursor/hooks.json (beforeShellExecution / subagentStop). The payload
# shapes differ, so this script dispatches on which fields are present:
#
#   Antigravity PreToolUse   stdin has .hookEventName + .toolCall.args.CommandLine
#   Antigravity PostToolUse  stdin has .hookEventName + .toolCall.args.TypeName
#   Devin       PreToolUse   stdin has .hook_event_name + .tool_input.command
#   Devin       PostToolUse  stdin has .hook_event_name + .tool_input.profile
#   Cursor      shell        stdin has .command (top level)
#   Cursor      subagent     matcher in hooks.json already limits to comment-sicko

set -u

cd "${DEVIN_PROJECT_DIR:-.}" || exit 0

input=$(cat)

command -v jq >/dev/null 2>&1 || exit 0
GIT_DIR=$(git rev-parse --git-dir 2>/dev/null) || exit 0
SICKO_STAMP="$GIT_DIR/comment-sicko-stamp"
GATED_RE='(^|[;&|`$(])[[:space:]]*gh[[:space:]]+pr[[:space:]]+create'

stamp_sicko() {
  git rev-parse HEAD > "$SICKO_STAMP" 2>/dev/null
}

gate_reason() {
  for name in comment-sicko code-review; do
    stamp="$GIT_DIR/$name-stamp"
    if [ "$name" = comment-sicko ]; then
      run_hint="Sweep the diff first via .agents/skills/no-comments (spawn the comment-sicko subagent), then retry."
      rerun_hint="Re-run the no-comments sweep on the current diff, then retry."
    else
      run_hint="Review the diff first via .agents/skills/code-review, then retry."
      rerun_hint="Re-run the code-review pass on the current diff, then retry."
    fi
    if [ ! -f "$stamp" ]; then
      echo "$name has not run on this branch. $run_hint"
      return
    fi
    stamped=$(cat "$stamp")
    if ! git merge-base --is-ancestor "$stamped" HEAD 2>/dev/null; then
      echo "$name last stamped $stamped, which is not an ancestor of HEAD. $rerun_hint"
      return
    fi
  done
}

agy_event=$(printf '%s' "$input" | jq -r '.hookEventName // empty' 2>/dev/null)
event=$(printf '%s' "$input" | jq -r '.hook_event_name // empty' 2>/dev/null)

if [ -n "$agy_event" ]; then
  case "$agy_event" in
    PostToolUse)
      subagent_type=$(printf '%s' "$input" | jq -r '.toolCall.args.TypeName // empty')
      err=$(printf '%s' "$input" | jq -r '.error // empty')
      [ "$subagent_type" = "comment-sicko" ] && [ -z "$err" ] && stamp_sicko
      echo '{}'
      ;;
    PreToolUse)
      cmd=$(printf '%s' "$input" | jq -r '.toolCall.args.CommandLine // empty')
      printf '%s' "$cmd" | grep -qE "$GATED_RE" || exit 0
      reason=$(gate_reason)
      [ -n "$reason" ] && jq -n --arg r "$reason" '{decision: "deny", reason: $r}'
      ;;
  esac
elif [ -n "$event" ]; then
  case "$event" in
    PostToolUse)
      profile=$(printf '%s' "$input" | jq -r '.tool_input.profile // empty')
      success=$(printf '%s' "$input" | jq -r '.tool_response.success // false')
      [ "$profile" = "comment-sicko" ] && [ "$success" = "true" ] && stamp_sicko
      ;;
    PreToolUse)
      cmd=$(printf '%s' "$input" | jq -r '.tool_input.command // empty')
      printf '%s' "$cmd" | grep -qE "$GATED_RE" || exit 0
      reason=$(gate_reason)
      [ -n "$reason" ] && jq -n --arg r "$reason" '{decision: "block", reason: $r}'
      ;;
  esac
else
  cmd=$(printf '%s' "$input" | jq -r '.command // empty' 2>/dev/null)
  if [ -n "$cmd" ]; then
    printf '%s' "$cmd" | grep -qE "$GATED_RE" || exit 0
    reason=$(gate_reason)
    if [ -n "$reason" ]; then
      jq -n --arg r "$reason" '{permission: "deny", agent_message: $r, user_message: "Blocked: run the comment-sicko sweep and the code-review pass on the diff before creating the PR — see .agents/skills/open-pr."}'
    else
      echo '{"permission": "allow"}'
    fi
  elif printf '%s' "$input" | jq -e . >/dev/null 2>&1; then
    stamp_sicko
  fi
fi

exit 0
