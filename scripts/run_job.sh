#!/bin/zsh
# Scheduled entry point: crawl docs.avaloq.com and rebuild output/llms.txt.
# Exit codes: 0 ok, 1 error, 2 auth expired (re-run `python -m avaloqdoc login`).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
mkdir -p data/logs
exec "$ROOT/.venv/bin/python" -m avaloqdoc run "$@" >> data/logs/job.log 2>&1
