#!/usr/bin/env bash
# templates-io.sh — Machine-readable templates for the Mac GUI.
#
# Thin wrapper around: python -m anonymizer.templates_io
#
# Usage:
#   templates-io.sh list
#   templates-io.sh get ID
#   templates-io.sh save ID --allow-from F --deny-from F
#   templates-io.sh fork ID
#   templates-io.sh new "Title"
#   templates-io.sh delete ID
#   templates-io.sh set-enabled id1,id2
#   templates-io.sh print-enabled

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/anonymizer"
export ANONYMIZER_CONFIG="${ANONYMIZER_CONFIG:-$CONFIG_DIR/config.yaml}"

# shellcheck source=resolve-python.sh
source "$HERE/resolve-python.sh"

py=$(find_anonymizer_python anonymizer.templates_io) || exit 2
mkdir -p "$(dirname "$ANONYMIZER_CONFIG")"
exec "$py" -m anonymizer.templates_io "$@"
