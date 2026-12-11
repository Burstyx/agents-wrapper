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
    echo "✓ agwrap installed: $(command -v agwrap)"
else
    echo "✓ agwrap installed in ~/.local/bin/agwrap"
    echo "Add ~/.local/bin to your PATH (e.g. export PATH=\"\$HOME/.local/bin:\$PATH\") and restart your terminal."
fi
