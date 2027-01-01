#!/usr/bin/env bash
# Engine patch manager. Engine checkouts are outside this repo and are NOT
# version-controlled by us, so local edits are invisible drift unless captured here.
#
#   enginepatch.sh [--python PATH] [--allow-not-loaded] [--allow-asserted] verify [engine] # tree == patch set?
#   enginepatch.sh [--python PATH] apply   <engine>   # apply patches onto a clean checkout
#   enginepatch.sh [--python PATH] refresh <engine>   # re-capture patches from a dirty tree
#   enginepatch.sh [--python PATH] status  [engine]   # base SHA, drift, patch list
#
# Exit 0 = match, 1 = drift/failure. Safe to run in CI.
set -euo pipefail

# pwd -P is load-bearing. Reached through a symlink (e.g. ~/Repos/<repo> ->
# a synced folder), bash's logical pwd can select the wrong repo-local venv or
# patch directory. Canonical paths keep interpreter and patch lookup aligned.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PATCHES="$(dirname "$HERE")"
REPO_ROOT="$(cd "$PATCHES/.." && pwd -P)"

# A pooled worktree has the main checkout's .git as its common directory. Use
# that checkout's venv when the worktree itself has no .venv (the normal seat
# layout), while still preferring a worktree-local venv when one exists.
COMMON_REPO_ROOT=""
if COMMON_GIT_DIR="$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)"; then
  COMMON_REPO_ROOT="$(cd "$COMMON_GIT_DIR/.." && pwd -P)"
fi

PYTHON_ARG=""
PYTHON=""
FORCE_PATH=0
ALLOW_NOT_LOADED=0
ALLOW_ASSERTED=0

engine_package() {
  case "$1" in
    vaporock)     echo "vaporock" ;;
    thermoengine) echo "thermoengine" ;;
    pysulfsat)    echo "PySulfSat" ;;
    sulfliq)      echo "SulfLiq" ;;
    *)            echo "" ;;
  esac
}

engine_override_var() {
  case "$1" in
    vaporock)     echo "VAPOROCK_CHECKOUT" ;;
    thermoengine) echo "THERMOENGINE_CHECKOUT" ;;
    pysulfsat)    echo "PYSULFSAT_CHECKOUT" ;;
    sulfliq)      echo "SULFLIQ_CHECKOUT" ;;
    magemin)      echo "MAGEMIN_CHECKOUT" ;;
    *)            echo "" ;;
  esac
}

engine_override() {
  case "$1" in
    vaporock)     echo "${VAPOROCK_CHECKOUT:-}" ;;
    thermoengine) echo "${THERMOENGINE_CHECKOUT:-}" ;;
    pysulfsat)    echo "${PYSULFSAT_CHECKOUT:-}" ;;
    sulfliq)      echo "${SULFLIQ_CHECKOUT:-}" ;;
    magemin)      echo "${MAGEMIN_CHECKOUT:-}" ;;
    *)            echo "" ;;
  esac
}

engine_fallback() {
  case "$1" in
    # Preserve sulfliq's historical default for inspection, but do not treat
    # it as the tree loaded by an interpreter that cannot import SulfLiq.
    sulfliq)      echo "$HOME/Repos/sulfliq" ;;
    # MAGEMin is a compiled binary, never importable: check the sibling source
    # checkout. Studio runtime builds use install-engines.py and the engine lock.
    magemin)      echo "$(dirname "${COMMON_REPO_ROOT:-$REPO_ROOT}")/MAGEMin" ;;
    *)            echo "" ;;
  esac
}

# Reports are line-oriented; paths containing newlines are out of scope.
report_path() {
  local s=${1//\'/\'\\\'\'}
  printf "'%s'" "$s"
}

pin_checkout() {
  local e="$1" raw parent base top
  raw="$(awk '$1=="checkout:" {print $2; exit}' "$PATCHES/$e/UPSTREAM.pin" 2>/dev/null || true)"
  [ -n "$raw" ] && [ "$raw" != "absent" ] || return 1

  if [[ "$raw" == "~/"* ]]; then
    raw="$HOME/${raw:2}"
  elif [[ "$raw" != /* ]]; then
    raw="${COMMON_REPO_ROOT:-$REPO_ROOT}/$raw"
  fi

  if top="$(git -C "$raw" rev-parse --show-toplevel 2>/dev/null)"; then
    (cd "$top" && pwd -P)
  elif [ -d "$raw" ]; then
    (cd "$raw" && pwd -P)
  else
    parent="$(dirname "$raw")"
    base="$(basename "$raw")"
    if [ -d "$parent" ]; then
      printf '%s/%s\n' "$(cd "$parent" && pwd -P)" "$base"
    else
      printf '%s\n' "$raw"
    fi
  fi
}

select_python() {
  if [ -n "$PYTHON_ARG" ]; then
    [ -x "$PYTHON_ARG" ] || {
      echo "python interpreter is not executable: $PYTHON_ARG" >&2
      return 2
    }
    echo "$PYTHON_ARG"
    return 0
  fi

  for candidate in "$REPO_ROOT/.venv/bin/python" "$COMMON_REPO_ROOT/.venv/bin/python"; do
    [ -n "$candidate" ] && [ -x "$candidate" ] && {
      echo "$candidate"
      return 0
    }
  done
  command -v python3
}

# Return the source directory for a top-level package without executing the
# package. Editable installs expose the real source tree through this lookup.
python_import_root() {
  "$PYTHON" - "$1" <<'PY'
import importlib.util
import os
import sys

try:
    spec = importlib.util.find_spec(sys.argv[1])
except Exception:
    raise SystemExit(1)

if spec is None:
    raise SystemExit(1)

locations = spec.submodule_search_locations
if locations:
    print(os.path.realpath(next(iter(locations))))
elif spec.origin and spec.origin not in {"built-in", "frozen"}:
    print(os.path.realpath(os.path.dirname(spec.origin)))
else:
    raise SystemExit(1)
PY
}

# Globals set by resolve_engine / validate_checkout for the current engine.
RESOLVED_PATH=""
IMPORTABLE=0
RESOLVE_ERROR=""
CHECKOUT_STATUS=""
RESOLUTION_KIND=""
OVERRIDE_VAR=""
PIN_CHECKOUT=""

resolve_engine() {
  local e="$1" package source override fallback top override_var
  RESOLVED_PATH=""
  IMPORTABLE=0
  RESOLVE_ERROR=""
  RESOLUTION_KIND="not-loaded"
  OVERRIDE_VAR=""

  package="$(engine_package "$e")"
  if [ -n "$package" ] && source="$(python_import_root "$package" 2>/dev/null)"; then
    IMPORTABLE=1
    RESOLUTION_KIND="imported"
    if top="$(git -C "$source" rev-parse --show-toplevel 2>/dev/null)"; then
      RESOLVED_PATH="$(cd "$top" && pwd -P)"
    else
      RESOLVED_PATH="$source"
      RESOLVE_ERROR="imported package is not inside a git checkout"
    fi
    return 0
  fi

  override="$(engine_override "$e")"
  override_var="$(engine_override_var "$e")"
  OVERRIDE_VAR="$override_var"
  if [ -n "$override" ]; then
    RESOLUTION_KIND="override"
    if [ -d "$override" ]; then
      override="$(cd "$override" && pwd -P)"
      if top="$(git -C "$override" rev-parse --show-toplevel 2>/dev/null)"; then
        RESOLVED_PATH="$(cd "$top" && pwd -P)"
      else
        RESOLVED_PATH="$override"
      fi
    else
      RESOLVED_PATH="$override"
    fi
    return 0
  fi

  fallback="$(engine_fallback "$e")"
  if [ -n "$fallback" ]; then
    RESOLUTION_KIND="fallback"
    RESOLVED_PATH="$fallback"
    return 0
  fi

  RESOLVE_ERROR="package ${package:-<none>} is not importable and no ${override_var:-engine}_CHECKOUT override is set"
  return 1
}

validate_checkout() {
  local e="$1" top have want
  CHECKOUT_STATUS=""

  if [ -z "$RESOLVED_PATH" ]; then
    CHECKOUT_STATUS="unresolved"
    return 1
  fi
  if [ ! -d "$RESOLVED_PATH" ]; then
    CHECKOUT_STATUS="checkout missing"
    return 1
  fi
  if ! top="$(git -C "$RESOLVED_PATH" rev-parse --show-toplevel 2>/dev/null)"; then
    CHECKOUT_STATUS="not a git checkout"
    return 1
  fi
  RESOLVED_PATH="$(cd "$top" && pwd -P)"

  want="$(pin_sha "$e")"
  have="$(git -C "$RESOLVED_PATH" rev-parse HEAD 2>/dev/null || true)"
  if [ -z "$have" ]; then
    CHECKOUT_STATUS="cannot read HEAD"
    return 1
  fi
  if [ -n "$want" ] && [ "$have" != "$want" ]; then
    CHECKOUT_STATUS="base DRIFTED (pin ${want:0:8}, head ${have:0:8})"
    return 1
  fi
  CHECKOUT_STATUS="base OK"
  return 0
}

prepare_action_target() {
  local e="$1" override_var
  resolve_engine "$e" || true
  if [ -z "$RESOLVED_PATH" ]; then
    echo "$e: refusing action — $RESOLVE_ERROR" >&2
    return 1
  fi
  if [ "$IMPORTABLE" -eq 0 ] && [ "$FORCE_PATH" -ne 1 ]; then
    override_var="$(engine_override_var "$e")"
    echo "$e: refusing action on RESOLVED=$(report_path "$RESOLVED_PATH") (interpreter does not load it; pass --force-path for $override_var)" >&2
    return 1
  fi
  if ! validate_checkout "$e"; then
    echo "$e: refusing action on RESOLVED=$(report_path "$RESOLVED_PATH") ($CHECKOUT_STATUS)" >&2
    return 1
  fi
}

engines() { for d in "$PATCHES"/*/; do b="$(basename "$d")"; [ "$b" = scripts ] && continue; echo "$b"; done; }

pin_sha() { [ -f "$PATCHES/$1/UPSTREAM.pin" ] && awk '/^base_sha:/{print $2}' "$PATCHES/$1/UPSTREAM.pin" || echo ""; }

# pip_target: the patch dir targets a pip-installed package (site-packages of a
# named venv), not a sibling git checkout. Declared explicitly in UPSTREAM.pin
# (install_kind: pip-venv), never inferred — an undeclared dir with no checkout
# mapping stays a hard FAILURE, per the couldnt-check-never-reads-clean rule.
pip_target() {
  awk '$1=="install_kind:" && $2=="pip-venv"{found=1} END{exit !found}'     "$PATCHES/$1/UPSTREAM.pin" 2>/dev/null
}

report_only() {
  ! ls "$PATCHES/$1"/*.patch >/dev/null 2>&1 &&
    awk '$1=="checkout:" && $2=="absent"{found=1} END{exit !found}' \
      "$PATCHES/$1/UPSTREAM.pin" 2>/dev/null
}

cmd_status() {
  rc=0
  for e in ${1:-$(engines)}; do
    if report_only "$e"; then
      echo "$e: RESOLVED=absent REPORT-ONLY (source checkout absent; no engine patch)"
      continue
    fi
    if pip_target "$e"; then
      # Verification for a pip target happens ON THE BOX that holds the venv,
      # via patches/<e>/verify-applied.sh <python>. On other hosts this line is
      # a declared remote-scope notice, not a pass: it never says clean.
      echo "$e: RESOLVED=pip-venv PIP-TARGET (verify on the target box: patches/$e/verify-applied.sh <venv-python>)"
      continue
    fi
    resolve_engine "$e" || true
    if ! validate_checkout "$e"; then
      echo "$e: FAIL RESOLVED=$(report_path "${RESOLVED_PATH:-unresolved}") — ${RESOLVE_ERROR:-$CHECKOUT_STATUS}"
      rc=1
      continue
    fi
    n=$(ls "$PATCHES/$e"/*.patch 2>/dev/null | wc -l | tr -d ' ')
    dirty=$(git -C "$RESOLVED_PATH" status --porcelain 2>/dev/null | wc -l | tr -d ' ')
    echo "$e: RESOLVED=$(report_path "$RESOLVED_PATH") patches=$n  base=$CHECKOUT_STATUS  dirty_files=$dirty"
  done
  return $rc
}

PATCH_STATE=""

patch_norm() { grep -E '^[+-]' "$1" | grep -Ev '^(\+\+\+|---)' | sort; }

# STATUS describes the human checkout. A legacy link may be plain text
# when Git checks out the project with core.symlinks=false.
patch_file() {
  local e="$1" p="$2" name="${2##*/}" packaged
  [ -e "$p" ] || [ -L "$p" ] || return 0
  if [ -f "$PATCHES/$e/STATUS" ] && \
     awk -v f="$name" '$1==f && $2=="unapplied"{found=1} END{exit !found}' "$PATCHES/$e/STATUS"; then
    return 0
  fi
  packaged="$REPO_ROOT/openvapour/install/patches/$e/$name"
  if [ -e "$packaged" ]; then
    p="$packaged"
  fi
  printf '%s\n' "$p"
}

compare_patchset() {
  local e="$1" live want p
  live="$(mktemp)"; want="$(mktemp)"
  git -C "$RESOLVED_PATH" diff HEAD > "$live"
  : > "$want"
  for p in "$PATCHES/$e"/*.patch; do
    p="$(patch_file "$e" "$p")"
    [ -n "$p" ] || continue
    # Text without a changed file (a link target left as text) is no patch.
    if { [ -s "$p" ] && ! grep -q '^+++ ' "$p"; } || ! cat "$p" >> "$want"; then
      echo "$e: cannot read patch $p" >&2
      rm -f "$live" "$want"
      return 1
    fi
  done
  # compare the set of changed +/- lines, not byte-identical headers: patch
  # files are captured at different times and carry differing index/context lines.
  if diff -q <(patch_norm "$live") <(patch_norm "$want") >/dev/null 2>&1; then
    PATCH_STATE="MATCH"
  else
    PATCH_STATE="DRIFT"
    echo "  in tree but not in patches:"; comm -23 <(patch_norm "$live") <(patch_norm "$want") | head -8 | sed 's/^/    /'
    echo "  in patches but not in tree:"; comm -13 <(patch_norm "$live") <(patch_norm "$want") | head -8 | sed 's/^/    /'
  fi
  rm -f "$live" "$want"
}

# verify: does the engine's current diff equal the concatenated patch set?
cmd_verify() {
  rc=0
  for e in ${1:-$(engines)}; do
    if report_only "$e"; then
      echo "$e: REPORT-ONLY RESOLVED=absent (source checkout absent; no engine patch)"
      continue
    fi
    if pip_target "$e"; then
      if [ -n "${MACE_PYTHON:-}" ] && [ "$e" = "mace" ]; then
        if "$PATCHES/$e/verify-applied.sh" "$MACE_PYTHON"; then
          echo "$e: PIP-TARGET verify OK (via MACE_PYTHON) RESOLVED=pip-venv"
        else
          echo "$e: PIP-TARGET verify FAILED (via MACE_PYTHON) RESOLVED=pip-venv"; rc=1
        fi
      else
        echo "$e: PIP-TARGET RESOLVED=pip-venv (venv not bound on this host; run patches/$e/verify-applied.sh <venv-python> on the target box — this line is not a pass)"
      fi
      continue
    fi
    PIN_CHECKOUT=""
    resolve_engine "$e" || true
    if [ "$RESOLUTION_KIND" = "imported" ]; then
      PIN_CHECKOUT="$(pin_checkout "$e" 2>/dev/null || true)"
    fi
    if [ "$RESOLUTION_KIND" = "imported" ] && [ -n "$PIN_CHECKOUT" ] && \
       [ "$RESOLVED_PATH" != "$PIN_CHECKOUT" ]; then
      echo "WARNING: $e imported checkout differs from UPSTREAM.pin checkout; IMPORTED=$(report_path "$RESOLVED_PATH") PIN=$(report_path "$PIN_CHECKOUT") ; verifying IMPORTED=$(report_path "$RESOLVED_PATH")"
    fi
    if ! validate_checkout "$e"; then
      if [ "$IMPORTABLE" -eq 0 ] && [ "$RESOLUTION_KIND" = "fallback" ]; then
        echo "$e: NOT-LOADED PYTHON=$(report_path "$PYTHON") RESOLUTION=fallback FALLBACK=$CHECKOUT_STATUS RESOLVED=$(report_path "${RESOLVED_PATH:-unresolved}")"
        rc=1
      elif [ "$IMPORTABLE" -eq 0 ] && [ "$RESOLUTION_KIND" = "not-loaded" ]; then
        echo "$e: NOT-LOADED PYTHON=$(report_path "$PYTHON") RESOLUTION=$RESOLUTION_KIND FALLBACK=UNRESOLVED RESOLVED=$(report_path "${RESOLVED_PATH:-unresolved}") — ${RESOLVE_ERROR:-$CHECKOUT_STATUS}"
        if [ "$ALLOW_NOT_LOADED" -ne 1 ]; then
          rc=1
        fi
      else
        echo "$e: FAIL RESOLVED=$(report_path "${RESOLVED_PATH:-unresolved}") PYTHON=$(report_path "$PYTHON") RESOLUTION=$RESOLUTION_KIND — ${RESOLVE_ERROR:-$CHECKOUT_STATUS}"
        rc=1
      fi
      continue
    fi
    compare_patchset "$e"
    if [ "$IMPORTABLE" -eq 0 ] && [ "$RESOLUTION_KIND" = "fallback" ]; then
      echo "$e: NOT-LOADED PYTHON=$(report_path "$PYTHON") RESOLUTION=fallback FALLBACK=$PATCH_STATE RESOLVED=$(report_path "$RESOLVED_PATH")"
      if [ "$PATCH_STATE" != "MATCH" ] || [ "$ALLOW_NOT_LOADED" -ne 1 ]; then
        rc=1
      fi
    elif [ "$RESOLUTION_KIND" = "override" ]; then
      echo "$e: ASSERTED PATCH=$PATCH_STATE RESOLVED=$(report_path "$RESOLVED_PATH") (explicit ${OVERRIDE_VAR} override; not import-verified) PYTHON=$(report_path "$PYTHON")"
      if [ "$PATCH_STATE" != "MATCH" ] || [ "$ALLOW_ASSERTED" -ne 1 ]; then
        rc=1
      fi
    elif [ "$PATCH_STATE" = "MATCH" ]; then
      echo "$e: MATCH RESOLVED=$(report_path "$RESOLVED_PATH") PYTHON=$(report_path "$PYTHON") RESOLUTION=located"
    else
      echo "$e: DRIFT — engine tree differs from patch set RESOLVED=$(report_path "$RESOLVED_PATH") PYTHON=$(report_path "$PYTHON") RESOLUTION=located"
      rc=1
    fi
  done
  return $rc
}

cmd_apply() {
  e="${1:?engine required}"
  report_only "$e" && {
    echo "$e is report-only; no source patch or checkout to apply"
    return 1
  }
  pip_target "$e" && {
    echo "$e is a pip target; use its verify/apply procedure instead"
    return 1
  }
  prepare_action_target "$e" || return 1
  d="$RESOLVED_PATH"
  for p in "$PATCHES/$e"/*.patch; do
    p="$(patch_file "$e" "$p")"
    [ -n "$p" ] || continue
    echo "applying $(basename "$p")"
    git -C "$d" apply --check "$p" 2>/dev/null && git -C "$d" apply "$p" || {
      echo "  FAILED — resolve by hand, then: $0 refresh $e"; return 1; }
  done
  echo "$e: applied RESOLVED=$(report_path "$d")"
}

# refresh only rewrites 0001 when it is the sole patch; multi-patch engines must be
# re-split by hand so the one-thing-per-patch rule is not silently collapsed.
cmd_refresh() {
  e="${1:?engine required}"
  report_only "$e" && {
    echo "$e is report-only; no source checkout to refresh"
    return 1
  }
  pip_target "$e" && {
    echo "$e is a pip target; use its verify/apply procedure instead" >&2
    return 1
  }
  prepare_action_target "$e" || return 1
  d="$RESOLVED_PATH"
  n=$(ls "$PATCHES/$e"/*.patch 2>/dev/null | wc -l | tr -d ' ')
  if [ "$n" -gt 1 ]; then
    echo "$e has $n patches; refusing to collapse them into one."
    echo "Re-capture the changed patch by hand, then run: $0 verify $e"
    return 1
  fi
  mkdir -p "$PATCHES/$e"
  out="$PATCHES/$e/0001-local.patch"
  tmp="$(mktemp "$PATCHES/$e/.enginepatch-refresh.XXXXXX")"
  if ! git -C "$d" diff HEAD > "$tmp"; then
    echo "$e: git diff failed for $d" >&2
    rm -f "$tmp"
    return 1
  fi
  if [ ! -s "$tmp" ]; then
    echo "$e: refusing empty patch capture (working tree clean or diff failed)" >&2
    rm -f "$tmp"
    return 1
  fi
  mv "$tmp" "$out"
  echo "$e: recaptured to 0001-local.patch"
}

COMMAND="status"
COMMAND_SET=0
ENGINE=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --python)
      [ "$#" -ge 2 ] || { echo "--python requires a path" >&2; exit 2; }
      PYTHON_ARG="$2"
      shift 2
      ;;
    --python=*)
      PYTHON_ARG="${1#*=}"
      shift
      ;;
    --force-path)
      FORCE_PATH=1
      shift
      ;;
    --allow-not-loaded)
      ALLOW_NOT_LOADED=1
      shift
      ;;
    --allow-asserted)
      ALLOW_ASSERTED=1
      shift
      ;;
    --help|-h)
      sed -n '2,12p' "$0"
      exit 0
      ;;
    status|verify|apply|refresh)
      [ "$COMMAND_SET" -eq 0 ] || { echo "multiple commands supplied" >&2; exit 2; }
      COMMAND="$1"
      COMMAND_SET=1
      shift
      ;;
    -* )
      echo "unknown option: $1" >&2
      exit 2
      ;;
    *)
      [ -z "$ENGINE" ] || { echo "multiple engines supplied" >&2; exit 2; }
      ENGINE="$1"
      shift
      ;;
  esac
done

PYTHON="$(select_python)" || exit $?
case "$COMMAND" in
  status)  cmd_status "$ENGINE" ;;
  verify)  cmd_verify "$ENGINE" ;;
  apply)   [ -n "$ENGINE" ] || { echo "apply requires an engine" >&2; exit 2; }; cmd_apply "$ENGINE" ;;
  refresh) [ -n "$ENGINE" ] || { echo "refresh requires an engine" >&2; exit 2; }; cmd_refresh "$ENGINE" ;;
esac
