#!/usr/bin/env bash
# Claude Code statusline wrapper for Agent Monitor.
#
# Claude Code passes a JSON object to the statusline command on every refresh; it includes
# `rate_limits` (5-hour and 7-day used percentage and reset time). This script saves that JSON to
# ~/.claude/usage/statusline.json, where Agent Monitor reads it, then hands it on unchanged to your
# real statusline command, if you give one as arguments. Example for ~/.claude/settings.json:
#
#   "statusLine": {"type": "command",
#                  "command": "bash /path/to/agent-monitor/scripts/statusline-capture.sh <your statusline command>"}
dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/usage"
mkdir -p "$dir"
input=$(cat)
printf '%s' "$input" > "$dir/statusline.json.tmp" && mv -f "$dir/statusline.json.tmp" "$dir/statusline.json"
if [ $# -gt 0 ]; then
  printf '%s' "$input" | "$@"
fi
