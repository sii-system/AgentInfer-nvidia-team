#!/usr/bin/env bash
set -euo pipefail

: "${ARTIFACTS_DIR:?submit this script through the team worker}"
printf '{"status":"ok","run_id":"%s"}\n' "$RUN_ID" > "$ARTIFACTS_DIR/result.json"
printf 'AgentInfer Team worker is ready.\n'
