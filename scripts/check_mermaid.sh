#!/usr/bin/env bash
# Render every ```mermaid block in the Markdown files so syntax errors fail CI.
# Requires: npx (Node 18+). Usage: scripts/check_mermaid.sh
set -euo pipefail
out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT
count=0
while IFS= read -r file; do
  awk -v dir="$out" -v base="$(echo "$file" | tr '/' '_')" '
    /^```mermaid[[:space:]]*$/ { inblock=1; n++; fname=sprintf("%s/%s_%d.mmd", dir, base, n); next }
    /^```[[:space:]]*$/ && inblock { inblock=0; close(fname); next }
    inblock { print > fname }
  ' "$file"
done < <(git ls-files '*.md')
echo '{"args":["--no-sandbox"]}' > "$out/puppeteer.json"
for f in "$out"/*.mmd; do
  [ -e "$f" ] || continue
  count=$((count + 1))
  echo "checking $(basename "$f")"
  npx --yes @mermaid-js/mermaid-cli@11 -q -p "$out/puppeteer.json" -i "$f" -o "${f%.mmd}.svg"
done
echo "rendered $count mermaid diagram(s)"
