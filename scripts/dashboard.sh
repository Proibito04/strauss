#!/usr/bin/env bash
# Build the optional UI once, then serve it alongside the monitoring API.
set -eu
project_dir="$(cd "$(dirname "$0")/.." && pwd)"
cd "$project_dir"

case "${1:-start}" in
  setup)
    if command -v uv >/dev/null 2>&1; then
      if [ ! -x .venv/bin/python ]; then uv venv --python '>=3.12' .venv; fi
      uv pip install --offline --python .venv/bin/python -r requirements-dashboard.txt ||
        uv pip install --python .venv/bin/python -r requirements-dashboard.txt
    else
      if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi
      .venv/bin/python -m pip install --no-index -r requirements-dashboard.txt ||
        .venv/bin/python -m pip install -r requirements-dashboard.txt
    fi
    cd dashboard
    bun install --offline --frozen-lockfile || bun install --frozen-lockfile
    bun run build
    ;;
  start)
    if [ ! -x .venv/bin/python ] || [ ! -f dashboard/build/index.html ]; then
      echo 'Run bash scripts/dashboard.sh setup first.' >&2
      exit 1
    fi
    exec .venv/bin/python -m uvicorn src.dashboard_api:app --host 127.0.0.1 --port "${STRAUSS_PORT:-8765}" --no-access-log
    ;;
  *)
    echo 'Usage: bash scripts/dashboard.sh [setup|start]' >&2
    exit 2
    ;;
esac
