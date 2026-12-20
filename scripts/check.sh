#!/usr/bin/env bash
# Every fast check in one command. Used by the Stop hook (.claude/hooks/on-stop.sh), by CI (inside the
# paper-checks image, no network) and by people. Prints a short list of failures, exits 1 if anything failed.
#
# Kept to about two minutes: core money/risk tests plus the tests that belong to what this branch changed.
# The full suite (~7 min, with the Mini App UI scripts) runs in CI on every PR.
#
#   bash scripts/check.sh                      # changes vs origin/main and uncommitted ones
#   CHECK_BASE=origin/some-branch bash scripts/check.sh
DEFAULT_BASE=origin/main
set -u
cd "$(dirname "$0")/.." || exit 1

failed=()
log=$(mktemp)
trap 'rm -f "$log"' EXIT

step() {  # step "name" cmd args...
  local name=$1; shift
  local t=$SECONDS
  if "$@" >"$log" 2>&1; then
    echo "PASS  $name ($((SECONDS - t))s)"
  else
    echo "FAIL  $name ($((SECONDS - t))s)"
    tail -n 30 "$log" | sed 's/^/      /'
    failed+=("$name")
  fi
}

# Files this branch changed: vs the base branch, plus uncommitted and new files. Empty without git.
changed_files() {
  command -v git >/dev/null 2>&1 || return 0
  local base=${CHECK_BASE:-$DEFAULT_BASE}
  { git diff --name-only "$base"...HEAD 2>/dev/null || git diff --name-only "$base" HEAD 2>/dev/null
    git diff --name-only HEAD 2>/dev/null; git ls-files --others --exclude-standard 2>/dev/null; } | sort -u
}

finish() {
  if [ ${#failed[@]} -gt 0 ]; then
    echo "CHECK FAILED: ${failed[*]}"
    exit 1
  fi
  echo "CHECK PASSED"
}

# ---- dependencies: install only when something is missing
PY=python3
[ -x .venv/bin/python ] && PY=.venv/bin/python
if ! "$PY" -c "import pytest, aiohttp, hypothesis, pytest_asyncio" >/dev/null 2>&1; then
  if [ ! -x .venv/bin/python ] && [ -z "${CI:-}" ] && [ -z "${VIRTUAL_ENV:-}" ]; then
    python3 -m venv .venv >/dev/null 2>&1 && PY=.venv/bin/python
  fi
  echo "....  installing requirements.txt + requirements-dev.txt"
  if ! "$PY" -m pip install -q -r requirements.txt -r requirements-dev.txt >"$log" 2>&1; then
    tail -n 15 "$log"
    echo "FAIL  dependencies could not be installed (is the package index reachable?)"
    exit 1
  fi
fi

# ---- static checks
step "python syntax (tradebot, omniquant, tests)" "$PY" -c 'import ast, pathlib, sys
for d in sys.argv[1:]:
    for p in pathlib.Path(d).rglob("*.py"):
        ast.parse(p.read_text(encoding="utf-8"), str(p))' tradebot omniquant tests
if command -v node >/dev/null 2>&1; then
  js_ok() { local f; for f in $(find tradebot/static -name '*.js' -not -path '*/coins/*'); do node --check "$f" || return 1; done; }
  step "Mini App JavaScript syntax" js_ok
else
  echo "SKIP  Mini App JavaScript syntax: node not installed"
fi
if command -v go >/dev/null 2>&1 && [ -w bybit-client ]; then
  step "bybit-client (go vet + go test, vendored)" bash -c 'cd bybit-client && GOFLAGS=-mod=vendor go vet ./... && GOFLAGS=-mod=vendor go test ./...'
else
  echo "SKIP  bybit-client Go tests: go not installed (the Docker build runs them)"
fi

# ---- tests: money and risk core, plus tests for what changed
core=(tests/test_accounting.py tests/test_desk_risk.py tests/test_autopilot_paper_boundary.py
      tests/test_paper_cycle_ledger.py)
tests=()
for f in $(changed_files); do
  [ -f "$f" ] || continue
  case "$f" in
    tests/*test_*.py) tests+=("$f"); continue ;;
  esac
  stem=$(basename "$f"); stem=${stem%.py}; parent=$(basename "$(dirname "$f")")
  [ "$stem" = "__init__" ] && continue
  if [[ "$f" == *.py ]]; then
    pattern="${parent}(\.|[[:space:]]+import[[:space:]]+)${stem}\b"
  else
    pattern=$(basename "$f" | sed 's/[.]/\\./g')
  fi
  while IFS= read -r t; do tests+=("$t"); done < <(grep -rlE "$pattern" tests --include='test_*.py' 2>/dev/null)
done
mapfile -t all < <(printf '%s\n' "${core[@]}" "${tests[@]}" | sort -u)
step "tests: core + changed code (${#all[@]} files)" "$PY" -m pytest -q -p no:cacheprovider "${all[@]}"

finish
