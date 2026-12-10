#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if command -v uv >/dev/null 2>&1; then
    echo "Installing agwrap globally via uv..."
    uv tool install --editable --force "$SCRIPT_DIR"
    if ! command -v agwrap >/dev/null 2>&1; then
        uv tool update-shell >/dev/null 2>&1 || true
    fi
elif command -v pipx >/dev/null 2>&1; then
    echo "Installing agwrap globally via pipx..."
    pipx install --editable --force "$SCRIPT_DIR"
else
    echo "Installing agwrap to user site via pip..."
    python3 -m pip install --user -e "$SCRIPT_DIR"
fi

echo ""
if command -v agwrap >/dev/null 2>&1; then
    echo "✓ agwrap installé : $(command -v agwrap)"
else
    echo "✓ agwrap installé dans ~/.local/bin/agwrap"
    echo "Ajoute ~/.local/bin à ton PATH (ex: export PATH=\"\$HOME/.local/bin:\$PATH\") puis redémarre ton terminal."
fi
