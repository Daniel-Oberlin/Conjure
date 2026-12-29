#!/usr/bin/env bash
# Conjure on a new machine (docs/specs/install.md §2). From a checkout:
#
#     git clone <conjure repo> && cd Conjure && scripts/bootstrap.sh [install options]
#
# Installs uv if it is missing (it brings its own Python, pinned in .python-version), then hands over to
# `python -m conjure.install`, which does the rest and is safe to rerun. Options pass through, e.g.
#     scripts/bootstrap.sh --system --extras voice,embed,dev --config-repo <your config repo>
set -euo pipefail
cd "$(dirname "$0")/.."

case "$(uname -s)" in
  Linux|Darwin) ;;
  *) echo "!! Conjure supports Linux and macOS only." >&2; exit 1 ;;
esac

if ! command -v uv >/dev/null 2>&1 && [ ! -x "$HOME/.local/bin/uv" ]; then
  echo "==> Installing uv (https://docs.astral.sh/uv/) into ~/.local/bin"
  if command -v curl >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- https://astral.sh/uv/install.sh | sh
  else
    echo "!! need curl or wget to install uv" >&2; exit 1
  fi
fi
UV="$(command -v uv || echo "$HOME/.local/bin/uv")"

# A first sync with no extras makes the venv, so `conjure.install` has a Python to run in; it then syncs
# again with this machine's extras.
if [ ! -x .venv/bin/python ]; then
  echo "==> Creating .venv with uv (Python $(cat .python-version))"
  "$UV" sync --locked --managed-python     # uv's own CPython: the same build on every machine, not a distro or conda one
fi
exec .venv/bin/python -m conjure.install "$@"
