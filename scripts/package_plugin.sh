#!/usr/bin/env bash
# Package the WordPress CoDi gateway plugin into dist/wc-codi-pey-gateway.zip.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PLUGINS_PARENT="${REPO_ROOT}/wordpress-plugin"
PLUGIN_SLUG="wc-codi-pey-gateway"
PLUGIN_DIR="${PLUGINS_PARENT}/${PLUGIN_SLUG}"
DIST_DIR="${REPO_ROOT}/dist"
OUT_ZIP="${DIST_DIR}/${PLUGIN_SLUG}.zip"

if [[ ! -f "${PLUGIN_DIR}/${PLUGIN_SLUG}.php" ]]; then
  echo "Error: plugin entrypoint not found at ${PLUGIN_DIR}/${PLUGIN_SLUG}.php" >&2
  exit 1
fi

if ! command -v zip >/dev/null 2>&1; then
  echo "Error: 'zip' command is required to build the plugin archive." >&2
  exit 1
fi

mkdir -p "${DIST_DIR}"
rm -f "${OUT_ZIP}"

(
  cd "${PLUGINS_PARENT}"
  zip -rq "${OUT_ZIP}" "${PLUGIN_SLUG}" \
    -x "${PLUGIN_SLUG}/.*" \
    -x "*/.DS_Store" \
    -x "*/__MACOSX/*" \
    -x "*/__pycache__/*" \
    -x "*.pyc" \
    -x "*/.git/*"
)

echo "Built plugin archive: ${OUT_ZIP}"
if command -v unzip >/dev/null 2>&1; then
  unzip -l "${OUT_ZIP}"
fi
