#!/usr/bin/env bash
set -uo pipefail

BIN="${1:-./isatomic}"
ITERS="${2:-1000000}"
MODES_CSV="${3:-rw}"

if [[ ! -x "$BIN" ]]; then
  echo "ERROR: isatomic binary not executable: $BIN" >&2
  exit 2
fi

echo "=== META_START ==="
echo "KERNEL=$(uname -srm)"
if [[ -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  echo "OS=${PRETTY_NAME:-unknown}"
fi
echo "--- LSCPU ---"
lscpu
echo "=== META_END ==="

IFS=',' read -ra MODES <<< "$MODES_CSV"
for mode in "${MODES[@]}"; do
  rc=0
  echo "=== MODE_START mode=${mode} ==="
  "$BIN" -j -t all -m "$mode" -i "$ITERS" || rc=$?
  echo "=== MODE_END mode=${mode} exit_code=${rc} ==="
done
