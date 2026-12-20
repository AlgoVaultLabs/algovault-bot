#!/usr/bin/env bash
# OPS-BOT-CI-LINT-TYPECHECK-CLEANUP-W1 — canonical local lint + type check.
# Mirrors .github/workflows/test.yml exactly: `ruff check src tests` + `mypy src` + the push-seam
# gate (TG-STOP-PAUSE-W1), which is read by its TOKEN, never its exit code.
# Run manually (`bash scripts/lint.sh`) or automatically via hooks/pre-push.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

# Prefer the repo venv binaries if present (matches the dev environment);
# fall back to PATH (matches CI, which pip-installs ruff/mypy).
RUFF=ruff
MYPY=mypy
PY=python3
[ -x .venv/bin/ruff ] && RUFF=.venv/bin/ruff
[ -x .venv/bin/mypy ] && MYPY=.venv/bin/mypy
[ -x .venv/bin/python ] && PY=.venv/bin/python

echo "→ $RUFF check src tests"
"$RUFF" check src tests
echo "→ $MYPY src"
"$MYPY" src
echo "→ $PY scripts/check-push-seam.py"
SEAM_OUT="$("$PY" scripts/check-push-seam.py 2>&1 || true)"
printf '%s\n' "$SEAM_OUT"
if ! printf '%s\n' "$SEAM_OUT" | grep -qx 'PUSH_SEAM_VERDICT=PASS'; then
  echo "✗ push-seam gate did not PASS" >&2
  exit 1
fi
echo "✓ lint + type checks passed"
