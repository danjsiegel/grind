#!/usr/bin/env bash
# install.sh — Install grind into a local virtualenv and make it available on PATH.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/your-org/grind/main/install.sh | sh
# Or from a local checkout:
#   ./install.sh
#
# Environment variables:
#   GRIND_INSTALL_DIR  — directory for the virtualenv (default: ~/.grind-venv)
#   GRIND_BIN_DIR      — directory to symlink the `grind` binary into (default: ~/.local/bin)

set -euo pipefail

GRIND_INSTALL_DIR="${GRIND_INSTALL_DIR:-$HOME/.grind-venv}"
GRIND_BIN_DIR="${GRIND_BIN_DIR:-$HOME/.local/bin}"

# ── 1. Find Python ───────────────────────────────────────────────────────────
PYTHON=""
for candidate in python3.12 python3.11 python3; do
    if command -v "$candidate" > /dev/null 2>&1; then
        version=$("$candidate" -c "import sys; print(sys.version_info[:2])")
        if "$candidate" -c "import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)" 2>/dev/null; then
            PYTHON="$candidate"
            break
        fi
    fi
done

if [ -z "$PYTHON" ]; then
    echo "error: Python 3.11 or later is required." >&2
    echo "       Install it from https://python.org and try again." >&2
    exit 1
fi

echo "Using Python: $($PYTHON --version)"

# ── 2. Determine source path ─────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
if [ -f "$SCRIPT_DIR/pyproject.toml" ] && grep -q 'name = "grind"' "$SCRIPT_DIR/pyproject.toml" 2>/dev/null; then
    GRIND_SRC="$SCRIPT_DIR"
else
    echo "error: run this script from the grind source directory," >&2
    echo "       or use the one-line install command from the README." >&2
    exit 1
fi

# ── 3. Create virtualenv ─────────────────────────────────────────────────────
echo "Creating virtualenv at $GRIND_INSTALL_DIR ..."
"$PYTHON" -m venv "$GRIND_INSTALL_DIR"
VENV_PIP="$GRIND_INSTALL_DIR/bin/pip"
VENV_GRIND="$GRIND_INSTALL_DIR/bin/grind"

# ── 4. Install grind ─────────────────────────────────────────────────────────
echo "Installing grind from $GRIND_SRC ..."
"$VENV_PIP" install --quiet --upgrade pip
"$VENV_PIP" install --quiet "$GRIND_SRC"

# ── 5. Symlink binary ────────────────────────────────────────────────────────
mkdir -p "$GRIND_BIN_DIR"
LINK="$GRIND_BIN_DIR/grind"
ln -sf "$VENV_GRIND" "$LINK"
echo "Symlinked: $LINK -> $VENV_GRIND"

# ── 6. Verify ────────────────────────────────────────────────────────────────
if "$LINK" --version > /dev/null 2>&1; then
    echo ""
    echo "✓ grind installed successfully: $("$LINK" --version)"
    echo ""
else
    echo "warning: installation completed but 'grind --version' did not respond." >&2
fi

# ── 7. PATH hint ─────────────────────────────────────────────────────────────
case ":${PATH}:" in
    *":$GRIND_BIN_DIR:"*)
        echo "grind is ready to use."
        ;;
    *)
        echo "Add grind to your PATH by adding this line to your shell profile:"
        echo ""
        echo "    export PATH=\"\$HOME/.local/bin:\$PATH\""
        echo ""
        echo "Then run: source ~/.zshrc  (or ~/.bashrc, etc.)"
        ;;
esac
