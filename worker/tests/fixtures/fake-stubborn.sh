#!/bin/sh
# Test double for an agent that ignores SIGINT and leaves a background child.
if [ "$1" = "--version" ]; then
  echo "2.1.12 (Claude Code)"
  exit 0
fi
trap '' INT
sh -c 'trap "" INT; sleep 300' &
echo '{"type":"assistant","message":{"content":[{"type":"text","text":"working"}]}}'
sleep 300
