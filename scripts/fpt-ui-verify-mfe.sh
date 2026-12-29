#!/usr/bin/env bash
# Inspect the local image without starting it, rebuilding, or changing tags.
set -euo pipefail
IMAGE="$1"
HERE="$(cd "$(dirname "$0")" && pwd)"
ID="$(docker image inspect --format '{{.Id}}' "$IMAGE")"
TMP_DIR="$(mktemp -d)"
CID=""
cleanup_artifacts() {
  if [ -n "$CID" ]; then
    docker rm -f "$CID" >/dev/null 2>&1 || true
  fi
  rm -rf "$TMP_DIR"
}
trap cleanup_artifacts EXIT
CID="$(docker create "$ID")"
for app in authn learner-dashboard learning authoring; do
  docker cp "$CID:/openedx/dist/$app" "$TMP_DIR/$app"
done
python "$HERE/fpt-verify-mfe-assets.py" "$TMP_DIR" authn learner-dashboard learning authoring
require_js() {
  if ! grep -rFq --include='*.js' -- "$2" "$TMP_DIR/$1"; then
    echo "[fpt-ui-build] ERROR: $1 missing JS marker $2" >&2
    exit 1
  fi
}
require_js learner-dashboard 'Tiếp tục hành trình học tập'
require_js learning AI_MFE_REQUEST_RESIZE
require_js learning unit_reset_nonce
require_js learning 'quiz-session:'
echo "[fpt-ui-build] Compiled MFE branding + Unit Reset markers PASS $IMAGE $ID"
