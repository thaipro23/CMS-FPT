#!/usr/bin/env bash
# Prepare the isolated Tutor build environment only. Never launch or migrate here.
set -Eeuo pipefail
umask 077
fail() { printf '[Verawood] %s\n' "$*" >&2; exit 1; }
: "${VIRTUAL_ENV:?Activate a dedicated Tutor 22 virtualenv}"
: "${TUTOR_ROOT:?Set TUTOR_ROOT to the isolated UAT configuration directory}"
: "${TUTOR_PLUGINS_ROOT:?Set a separate UAT Tutor plugin directory}"
: "${FPT_LEARNING_REPO:?Set the path to the Verawood frontend-app-learning checkout}"
repo="$(git rev-parse --show-toplevel)"
[[ "$(realpath "$(tutor config printroot)")" == "$(realpath "$TUTOR_ROOT")" ]] || fail "Unexpected Tutor config root"
[[ "$(realpath "$(tutor plugins printroot)")" == "$(realpath "$TUTOR_PLUGINS_ROOT")" ]] || fail "Unexpected Tutor plugin root"
if [[ -e "$TUTOR_ROOT/env/version" ]] && ! grep -q '^22\.' "$TUTOR_ROOT/env/version"; then
  fail "Do not overwrite the old Tutor environment. Use a separate build root."
fi
[[ "$(basename "$repo")" == edx-platform ]] || fail "Clone this branch into a directory named edx-platform"
[[ -f "$TUTOR_ROOT/config.yml" ]] || fail "Missing UAT config.yml"
[[ "${FPT_UI_ALLOW_UNTESTED_BASELINE:-0}" == 0 && "${FPT_UI_SKIP_LEARNING_GUARD:-0}" == 0 ]] || fail "Bypassing upgrade checks is not supported"
git -C "$repo" merge-base --is-ancestor af61671aa41e3f4365be9b1121433ed32a9a4c04 HEAD || fail "Missing Verawood security fixes or incomplete history"
git -C "$repo" diff --quiet HEAD -- || fail "Commit local changes before building"
[[ "$(git -C "$FPT_LEARNING_REPO" rev-parse 'HEAD^{tree}')" == "bdf635d0209cefec26979568db419063eb78fe2c" ]] || fail "Wrong Learning version"
git -C "$FPT_LEARNING_REPO" diff --quiet HEAD -- || fail "Learning source has local changes"
python - <<'PY'
from importlib.metadata import version
from pathlib import Path
import os, sys, yaml
if Path(sys.prefix).resolve() != Path(os.environ['VIRTUAL_ENV']).resolve():
    raise SystemExit('Wrong virtualenv')
for package, expected in [('tutor','22.0.5'), ('tutor-mfe','22.1.2'), ('tutor-indigo','22.1.0')]:
    if version(package) != expected:
        raise SystemExit(f'{package} must be {expected}')
cfg = yaml.safe_load((Path(os.environ['TUTOR_ROOT'])/'config.yml').read_text())
if not cfg.get('FPT_MINIO_ENABLED') or not cfg.get('FPT_REPORT_PROXY_ENABLED', True):
    raise SystemExit('Use the FPT UAT config with MinIO and report proxy enabled')
if not cfg.get('FPT_MINIO_ENDPOINT'):
    raise SystemExit('Set the UAT MinIO endpoint before rendering')
PY
backup="$(mktemp "$TUTOR_ROOT/config.yml.before-verawood.XXXXXXXX")"
cat "$TUTOR_ROOT/config.yml" > "$backup"
printf 'Config backup: %s\n' "$backup"
mkdir -p "$TUTOR_PLUGINS_ROOT"
for plugin in fpt_external_minio fpt_haproxy_ingress; do
  dest="$TUTOR_PLUGINS_ROOT/$plugin.py"
  if [[ -e "$dest" && ! -L "$dest" ]]; then
    fail "Use an isolated plugin directory. Existing file: $dest"
  fi
  ln -sfn "$repo/tutor-plugins/$plugin.py" "$dest"
done
tutor plugins enable mfe indigo fpt_external_minio fpt_haproxy_ingress
tutor config save --set OPENEDX_COMMON_VERSION=release/verawood.2 \
  --set EDX_PLATFORM_VERSION=af61671aa41e3f4365be9b1121433ed32a9a4c04 \
  --set EDX_PLATFORM_REPOSITORY=https://github.com/openedx/openedx-platform.git \
  --set MFE_COMMON_VERSION=release/verawood.2
bash "$repo/scripts/fpt-ui-setup.sh"
printf '%s\n' 'Build configuration rendered. Build both images next. No deployment or migration performed.'
