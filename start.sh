#!/bin/sh
set -eu
cd "$(dirname "$0")"
export PATH="$PWD/.venv/bin:$PWD/.tools/bin:$PATH"
if [ -f RELEASE_META.json ]; then
  if [ ! -f frontend/dist/index.html ] || [ ! -x .venv/bin/python3 ]; then
    echo "Incomplete Neko Release: reinstall the archive with scripts/install.sh." >&2
    exit 1
  fi
  exec .venv/bin/python3 -m backend.ops.server_runner "$@"
fi
if [ -f frontend/dist/.neko-release-meta.json ] && [ -x frontend/dist/.neko-venv/bin/python ]; then
  exec frontend/dist/.neko-venv/bin/python -m backend.ops.server_runner "$@"
fi
if [ ! -f frontend/dist/index.html ] || [ frontend/index.html -nt frontend/dist/index.html ] || [ -n "$(find frontend/src -type f -newer frontend/dist/index.html -print -quit)" ]; then
  (cd frontend && npm ci && npm run build)
fi
exec python3 -m backend.ops.server_runner "$@"
