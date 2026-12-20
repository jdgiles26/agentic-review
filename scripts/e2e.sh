#!/usr/bin/env bash
# Build-free e2e runner: starts the API and the built UI, runs tests/e2e, stops both.
# Usage: scripts/e2e.sh            (expects `npm run build` already done in ui/)
# Env:   API_PORT (8000), UI_PORT (3100), PYTEST_ARGS, PLAYWRIGHT_CHROMIUM_EXECUTABLE
set -euo pipefail
cd "$(dirname "$0")/.."

API_PORT="${API_PORT:-8000}"
UI_PORT="${UI_PORT:-3100}"
WORK="$(mktemp -d)"
trap 'kill "${API_PID:-}" "${UI_PID:-}" 2>/dev/null || true; pkill -P "${UI_PID:-0}" 2>/dev/null || true; rm -rf "$WORK"' EXIT

env -u OPENAI_API_KEY -u GITHUB_TOKEN REVIEW_DB="$WORK/reviews.db" \
  python -m uvicorn api.main:app --port "$API_PORT" >"$WORK/api.log" 2>&1 &
API_PID=$!
(cd ui && exec env NEXT_TELEMETRY_DISABLED=1 node node_modules/next/dist/bin/next start -p "$UI_PORT" >"$WORK/ui.log" 2>&1) &
UI_PID=$!

ready=0
for _ in $(seq 1 120); do
  if curl -sf "http://localhost:$API_PORT/health" >/dev/null && curl -sf "http://localhost:$UI_PORT" >/dev/null; then
    ready=1
    break
  fi
  sleep 0.5
done
if [ "$ready" != 1 ]; then
  echo "API or UI did not become ready within 60s (did you run 'npm run build' in ui/?)"
  echo "--- api log"; tail -20 "$WORK/api.log"; echo "--- ui log"; tail -20 "$WORK/ui.log"
  exit 1
fi

E2E_UI_URL="http://localhost:$UI_PORT" python -m pytest tests/e2e -q ${PYTEST_ARGS:-} || {
  status=$?
  echo "--- api log"; tail -20 "$WORK/api.log"; echo "--- ui log"; tail -20 "$WORK/ui.log"
  exit $status
}
