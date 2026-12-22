#!/bin/sh
# Test double for the Claude Code CLI. Prints realistic stream-json lines and
# deliberately echoes its credential so tests can check redaction.
if [ "$1" = "--version" ]; then
  echo "2.1.12 (Claude Code)"
  exit 0
fi
echo '{"type":"system","subtype":"init","cwd":"/work","session_id":"s1","tools":["Read"],"model":"claude-opus-5-5","permissionMode":"dontAsk","apiKeySource":"ANTHROPIC_API_KEY"}'
printf '{"type":"assistant","message":{"content":[{"type":"text","text":"debug: my key is %s"}]}}\n' "$ANTHROPIC_API_KEY"
echo "leaked $ANTHROPIC_API_KEY" >&2
echo "edited by agent $ANTHROPIC_API_KEY" >> README.md
printf '{"type":"result","subtype":"success","is_error":false,"result":"Done. Key %s","total_cost_usd":0.02,"usage":{"input_tokens":10,"output_tokens":5}}\n' "$ANTHROPIC_API_KEY"
