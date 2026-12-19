#!/usr/bin/env bash
# resolve-python.sh — Locate a Python that can import an anonymizer module.
#
# Sourced by templates-io.sh and lists-io.sh. macOS /bin/bash is 3.2:
# no mapfile, no [[ -v ]], no associative arrays.
#
# scripts/install.sh writes ~/.local/bin/anonymize as a bash wrapper
# (#!/usr/bin/env bash + exec of the venv console script). The shebang is
# not Python; follow the exec line. Homebrew's bin/anonymize is a relative
# symlink — resolve one level against the link's directory (no readlink -f).

# Sourced into a script that already set these; keep direct bash -n safe too.
set -euo pipefail

_rp_trim() {
  local s="$1"
  while [[ "$s" == [[:space:]]* ]]; do
    s=${s#?}
  done
  while [[ "$s" == *[[:space:]] ]]; do
    s=${s%?}
  done
  printf '%s' "$s"
}

_rp_normalize() {
  local target="$1" dir base
  dir=$(dirname "$target")
  base=$(basename "$target")
  if [[ -d "$dir" ]]; then
    dir=$(cd "$dir" && pwd -P) || dir=""
  else
    dir=""
  fi
  if [[ -n "$dir" ]]; then
    printf '%s' "$dir/$base"
  else
    printf '%s' "$target"
  fi
}

# One symlink level. Relative targets are joined to the link's directory.
_rp_resolve_one() {
  local p="$1" target
  if [[ ! -L "$p" ]]; then
    printf '%s' "$p"
    return 0
  fi
  target=$(readlink "$p" 2>/dev/null || true)
  if [[ -z "$target" ]]; then
    printf '%s' "$p"
    return 0
  fi
  if [[ "$target" != /* ]]; then
    target="$(dirname "$p")/$target"
  fi
  _rp_normalize "$target"
}

_rp_first_line() {
  local file="$1" line=""
  IFS= read -r line < "$file" || true
  line=${line%$'\r'}
  printf '%s' "$line"
}

# First exec target in a shell wrapper. Empty output and status 1 if none.
_rp_exec_target() {
  local file="$1" line target
  while IFS= read -r line || [[ -n "${line:-}" ]]; do
    line=${line%$'\r'}
    line=$(_rp_trim "$line")
    if [[ "$line" == 'exec "'* ]]; then
      target=${line#exec \"}
      target=${target%%\"*}
      printf '%s' "$target"
      return 0
    fi
    if [[ "$line" == exec[[:space:]]* ]]; then
      target=${line#exec}
      target=$(_rp_trim "$target")
      target=${target%%[[:space:]]*}
      printf '%s' "$target"
      return 0
    fi
  done < "$file"
  return 1
}

# Print an interpreter that can import "$2", or return 1.
_rp_try() {
  local py="$1" module="$2" resolved="$1"
  [[ -n "$py" ]] || return 1
  if [[ "$py" != */* ]]; then
    resolved=$(command -v "$py" 2>/dev/null || true)
    [[ -n "$resolved" ]] || return 1
  else
    [[ -x "$py" ]] || return 1
    resolved="$py"
  fi
  if "$resolved" -c 'import importlib, sys; importlib.import_module(sys.argv[1])' "$module" >/dev/null 2>&1; then
    printf '%s\n' "$resolved"
    return 0
  fi
  return 1
}

# Walk one launcher (symlink and/or bash exec wrapper) at most 4 hops.
_rp_walk() {
  local path="$1" module="$2"
  local hops=0 line interp first base rest name dir target
  while [[ "$hops" -lt 4 && -n "$path" ]]; do
    hops=$((hops + 1))
    if [[ -L "$path" ]]; then
      path=$(_rp_resolve_one "$path") || return 1
      if [[ -L "$path" ]]; then
        continue
      fi
    fi
    [[ -f "$path" ]] || return 1
    line=$(_rp_first_line "$path")
    [[ "$line" == "#!"* ]] || return 1
    interp=${line#"#!"}
    interp=$(_rp_trim "$interp")
    [[ -n "$interp" ]] || return 1
    first=${interp%%[[:space:]]*}
    base=$(basename "$first")

    # Python shebang: absolute interpreter, then venv/libexec siblings,
    # then "#!/usr/bin/env <name>" via PATH. Sibling wins over a GUI PATH
    # python that does not have anonymizer installed.
    if [[ "$line" == *"python"* ]]; then
      if [[ "$base" != "env" ]]; then
        if _rp_try "$first" "$module"; then
          return 0
        fi
      fi
      dir=$(dirname "$path")
      if _rp_try "$dir/python" "$module"; then
        return 0
      fi
      if _rp_try "$dir/python3" "$module"; then
        return 0
      fi
      if [[ "$base" == "env" ]]; then
        rest=${interp#"$first"}
        rest=$(_rp_trim "$rest")
        name=${rest%%[[:space:]]*}
        if [[ -n "$name" ]] && _rp_try "$name" "$module"; then
          return 0
        fi
      fi
      return 1
    fi

    name="$base"
    if [[ "$base" == "env" ]]; then
      rest=${interp#"$first"}
      rest=$(_rp_trim "$rest")
      name=$(basename "${rest%%[[:space:]]*}")
    fi
    case "$name" in
      bash|sh) ;;
      *) return 1 ;;
    esac

    target=$(_rp_exec_target "$path") || return 1
    [[ -n "$target" ]] || return 1
    case "$target" in
      *'$INSTALL_ROOT'*)
        target=${target//\$INSTALL_ROOT/${HOME}/.local/share/anonymizer}
        ;;
    esac
    case "$target" in
      /*) ;;
      *)
        dir=$(dirname "$path")
        target=$(_rp_normalize "$dir/$target")
        ;;
    esac
    path="$target"
  done
  return 1
}

_rp_seen() {
  local seen="$1" path="$2"
  case "
$seen
" in
    *"
$path
"*) return 0 ;;
  esac
  return 1
}

# Absolute host locations (/opt/homebrew, /usr/local). The Mac GUI's PATH
# is /usr/bin:/bin:/usr/sbin:/sbin, which does not include Homebrew.
# ANONYMIZER_RESOLVE_PREFIX, when set, is prepended so tests can point these
# at an empty directory. Unset, the paths are the real machine locations.
_rp_host() {
  local abs="$1"
  local root="${ANONYMIZER_RESOLVE_PREFIX-}"
  if [[ -z "$root" ]]; then
    printf '%s' "$abs"
    return 0
  fi
  root="${root%/}"
  printf '%s' "${root}${abs}"
}

# find_anonymizer_python <module>
# Prints the interpreter path. On failure, the historical stderr line and status 2.
find_anonymizer_python() {
  local module="${1:-}"
  local seen="" path cmd homebrew usr_local
  if [[ -z "$module" ]]; then
    printf '%s\n' "error: no Python with anonymizer installed (install CLI first)" >&2
    return 2
  fi

  if [[ -n "${ANONYMIZER_BIN:-}" && -x "${ANONYMIZER_BIN}" ]]; then
    seen="${ANONYMIZER_BIN}"
    if _rp_walk "${ANONYMIZER_BIN}" "$module"; then
      return 0
    fi
  fi

  homebrew=$(_rp_host /opt/homebrew/bin/anonymize)
  usr_local=$(_rp_host /usr/local/bin/anonymize)
  for path in \
    "${HOME}/.local/bin/anonymize" \
    "$homebrew" \
    "$usr_local"
  do
    if _rp_seen "$seen" "$path"; then
      continue
    fi
    seen="${seen}
${path}"
    if [[ -x "$path" ]]; then
      if _rp_walk "$path" "$module"; then
        return 0
      fi
    fi
  done

  cmd=$(command -v anonymize 2>/dev/null || true)
  if [[ -n "$cmd" && -x "$cmd" ]] && ! _rp_seen "$seen" "$cmd"; then
    if _rp_walk "$cmd" "$module"; then
      return 0
    fi
  fi

  if _rp_try "${HOME}/.local/share/anonymizer/.venv/bin/python" "$module"; then
    return 0
  fi
  if [[ -n "${HERE:-}" ]]; then
    if _rp_try "${HERE}/../../.venv/bin/python" "$module"; then
      return 0
    fi
  fi
  if _rp_try python3 "$module"; then
    return 0
  fi
  if _rp_try python "$module"; then
    return 0
  fi

  printf '%s\n' "error: no Python with anonymizer installed (install CLI first)" >&2
  return 2
}
