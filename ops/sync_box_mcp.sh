#!/usr/bin/env bash
# Keep the box copies next to each other. The server tree is the source of truth.
# mcp_skv.py imports skv_auth from the same directory, so both files must move together.
# Run ON THE BOX: ./sync_box_mcp.sh [--check]   (needs /workspace/ssh.py + SKV_SSH_PASS)
# --check: only compare md5, exit 1 on mismatch. Default: pull server copies if different.
set -euo pipefail
CHECK=0
[[ "${1:-}" == "--check" ]] && CHECK=1

sync_one() {
  local BOX="$1" SRV="$2" S B
  S=$(echo "md5sum $SRV | cut -d' ' -f1" | python3 /workspace/ssh.py | head -1)
  if [[ -f "$BOX" ]]; then
    B=$(md5sum "$BOX" | cut -d' ' -f1)
  else
    B="missing"
  fi
  echo "server=$S box=$B file=$(basename "$BOX")"
  if [[ "$S" == "$B" ]]; then
    return 0
  fi
  if [[ "$CHECK" -eq 1 ]]; then
    echo "MISMATCH $(basename "$BOX")"
    exit 1
  fi
  if [[ -f "$BOX" ]]; then
    cp "$BOX" "$BOX.prev"
  fi
  echo "base64 -w0 $SRV" | python3 /workspace/ssh.py | head -1 | base64 -d > "$BOX.new"
  if [[ "$(md5sum "$BOX.new" | cut -d' ' -f1)" != "$S" ]]; then
    echo "download corrupt"
    rm -f "$BOX.new"
    exit 2
  fi
  mv "$BOX.new" "$BOX"
  echo "SYNCED $(basename "$BOX") -> restart the stdio connector (RestartMcpServers) to load it"
}

sync_one /home/box/skv-mcp/mcp_skv.py /root/skv-core/mcp/mcp_skv.py
sync_one /home/box/skv-mcp/skv_auth.py /root/skv-core/mcp/skv_auth.py
if [[ "$CHECK" -eq 1 ]]; then
  echo "IN SYNC"
fi
