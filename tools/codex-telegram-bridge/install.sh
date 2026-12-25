#!/usr/bin/env bash
set -euo pipefail

bridge_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
bridge_bin="${CODEX_TG_INSTALL_DIR:-$HOME/.local/bin}"
bridge_target="$bridge_bin/codex-tg"

/usr/bin/python3 - <<'PY'
import cryptography
import markdown_it
import gi
gi.require_version("Secret", "1")
from gi.repository import Secret
PY

mkdir -p -- "$bridge_bin"
if [[ -L "$bridge_target" ]] && [[ "$(readlink -f -- "$bridge_target")" == "$bridge_root/codex_tg.py" ]]; then
    printf 'codex-tg already installed in %s\n' "$bridge_bin"
    exit 0
fi
if [[ -e "$bridge_target" || -L "$bridge_target" ]]; then
    printf 'Existing command at %s; select CODEX_TG_INSTALL_DIR for this installation.\n' "$bridge_target" >&2
    exit 1
fi
ln -s -- "$bridge_root/codex_tg.py" "$bridge_target"
printf 'Installed codex-tg in %s\n' "$bridge_bin"
