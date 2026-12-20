#!/bin/sh
set -eu
cd "$(dirname "$0")"
export PATH="$PWD/.venv/bin:$PWD/.tools/bin:$PATH"
if [ ! -f frontend/dist/index.html ] || [ frontend/index.html -nt frontend/dist/index.html ] || [ -n "$(find frontend/src -type f -newer frontend/dist/index.html -print -quit)" ]; then
  (cd frontend && npm ci && npm run build)
fi
exec python3 -m backend.ops.server_runner "$@"
