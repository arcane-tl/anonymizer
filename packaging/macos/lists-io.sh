#!/usr/bin/env bash
# lists-io.sh — Load/save legacy allowlist & denylist (config.yaml).
#
# Optional CLI helper around: python -m anonymizer.lists_io
# Not bundled in Anonymizer.app (Templates UI uses templates-io.sh).
# User config: ~/.config/anonymizer/config.yaml (ANONYMIZER_CONFIG override)
#
# Usage:
#   lists-io.sh print
#   lists-io.sh save --allow-from FILE --deny-from FILE

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/anonymizer"
export ANONYMIZER_CONFIG="${ANONYMIZER_CONFIG:-$CONFIG_DIR/config.yaml}"

# shellcheck source=resolve-python.sh
source "$HERE/resolve-python.sh"

py=$(find_anonymizer_python anonymizer.lists_io) || exit 2
mkdir -p "$(dirname "$ANONYMIZER_CONFIG")"
exec "$py" -m anonymizer.lists_io "$@"
