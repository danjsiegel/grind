#!/usr/bin/env bash
# install.sh — Install grind using uv (preferred) or pip fallback.
#
# Usage:
#   ./install.sh
#
# Modes:
#   uv tool install (default) — installs `grind` as a standalone tool available
#   anywhere on your PATH, no activation required. Requires uv >= 0.4.
#
#   pip install (fallback) — installs into a local .venv when uv is absent.
#
# Environment variables:
#   GRIND_INSTALL_MODE  force "uv" or "pip" regardless of auto-detection
#   GRIND_INSTALL_DIR   pip mode only: virtualenv directory (default: ~/.grind-venv)
#   GRIND_BIN_DIR       pip mode only: symlink directory (default: ~/.local/bin)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
if [ ! -f "$SCRIPT_DIR/pyproject.toml" ] || ! grep -q 'name = "grind"' "$SCRIPT_DIR/pyproject.toml" 2>/dev/null; then
    echo "error: run this script from the grind source directory." >&2
    exit 1
fi

# ── Mode detection ────────────────────────────────────────────────────────────
MODE="${GRIND_INSTALL_MODE:-}"
if [ -z "$MODE" ]; then
    if command -v uv > /dev/null 2>&1; then
        MODE="uv"
    else
        MODE="pip"
    fi
fi

# ── uv tool install (preferred) ───────────────────────────────────────────────
if [ "$MODE" = "uv" ]; then
    echo "Installing grind with uv ($(uv --version 2>/dev/null | head -1)) ..."
    uv tool install "$SCRIPT_DIR" --reinstall
    echo ""
    if uv tool run grind --version > /dev/null 2>&1; then
        echo "✓ grind installed: $(uv tool run grind --version)"
        echo ""
        echo "Run grind from anywhere:"
        echo "  grind --help"
        echo ""
        echo "Or without PATH changes:"
        echo "  uv tool run grind --help"
    else
        echo "warning: uv tool install completed but 'grind --version' did not respond." >&2
    fi
    exit 0
fi

# ── pip fallback ──────────────────────────────────────────────────────────────
GRIND_INSTALL_DIR="${GRIND_INSTALL_DIR:-$HOME/.grind-venv}"
GRIND_BIN_DIR="${GRIND_BIN_DIR:-$HOME/.local/bin}"

PYTHON=""
for candidate in python3.12 python3.11 python3; do
    if command -v "$candidate" > /dev/null 2>&1; then
        if "$candidate" -c "import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)" 2>/dev/null; then
            PYTHON="$candidate"
            break
        fi
    fi
done

if [ -z "$PYTHON" ]; then
    echo "error: Python 3.11+ is required. Install uv (https://docs.astral.sh/uv/) for the easiest path." >&2
    exit 1
fi

echo "Installing grind with pip (Python: $($PYTHON --version)) ..."
"$PYTHON" -m venv "$GRIND_INSTALL_DIR"
VENV_PIP="$GRIND_INSTALL_DIR/bin/pip"
VENV_GRIND="$GRIND_INSTALL_DIR/bin/grind"

"$VENV_PIP" install --quiet --upgrade pip
"$VENV_PIP" install --quiet "$SCRIPT_DIR"

mkdir -p "$GRIND_BIN_DIR"
LINK="$GRIND_BIN_DIR/grind"
ln -sf "$VENV_GRIND" "$LINK"

if "$LINK" --version > /dev/null 2>&1; then
    echo "✓ grind installed: $("$LINK" --version)"
fi

case ":${PATH}:" in
    *":$GRIND_BIN_DIR:"*) ;;
    *)
        echo ""
        echo "Add grind to your PATH:"
        echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
        ;;
esac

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
