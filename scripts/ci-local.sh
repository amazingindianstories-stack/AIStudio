#!/bin/sh
# Run the checks .github/workflows/ci.yml runs, on this machine, one stage at a time.
#
#   scripts/ci-local.sh [full|fast] [--only GROUPS] [--skip GROUPS] [--base REF] [--fail-fast] [--verbose] [--list]
#
# full   Every CI step: backend (pyflakes, release tooling tests, Django suite, migration check),
#        frontend (npm ci, audit, tests, lint, build) and the whole Playwright suite through Django.
#        Run it before every pull request and paste the printed summary into the PR description.
# fast   Changed-area mode for iterating: only the groups and Django apps the diff against the
#        base touches, and no Playwright suite. It never replaces a full run before a PR.
#
# GROUPS is a comma list of: backend, frontend, browser. `--base` sets the diff base for fast
# mode (default: the merge base with origin/main, else main).
#
# Stages run strictly one after another (an 8 GB Mac cannot hold Django, Next and Chromium at
# once) and every stage runs even after a failure, like CI's independent jobs, unless
# --fail-fast. Only one run per machine at a time. Caches live under
# ${VEEVEE_CI_CACHE:-~/Library/Caches/veevee-ci-local}: a Python 3.12 virtualenv keyed by the
# requirements files, and a stamp that skips `npm ci` while package-lock.json is unchanged.
# Logs and the summary go to ${TMPDIR:-/tmp}/veevee-ci-local/<commit>-<mode>/.
# Needs uv, Node, ffmpeg, libvips (VEEVEE_LIBVIPS_DIR points at it if it is in an unusual place) and a running Docker (disposable PostgreSQL 18.6 via
# scripts/dev/test-db.sh). Nothing leaves the machine except dependency downloads and
# `npm audit`. Exit status is 0 only when every stage that ran passed.
set -u
ROOT=$(git rev-parse --show-toplevel) || exit 2
cd "$ROOT" || exit 2

MODE=full; ONLY=""; SKIP=""; BASE=""; FAIL_FAST=0; VERBOSE=0; LIST=0
usage() { sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; }
while [ $# -gt 0 ]; do
  case $1 in
    full|fast) MODE=$1 ;;
    --only) ONLY=${2:?--only needs a value}; shift ;;
    --skip) SKIP=${2:?--skip needs a value}; shift ;;
    --base) BASE=${2:?--base needs a value}; shift ;;
    --fail-fast) FAIL_FAST=1 ;;
    --verbose) VERBOSE=1 ;;
    --list) LIST=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done
for g in $(printf '%s,%s' "$ONLY" "$SKIP" | tr ',' ' '); do
  case $g in backend|frontend|browser) ;; *) echo "unknown group: $g (backend, frontend, browser)" >&2; exit 2 ;; esac
done

# ---- which groups and Django apps to run --------------------------------------------------------
has() { printf ',%s,' "$1" | grep -q ",$2,"; }
want() { # group
  if [ -n "$ONLY" ]; then has "$ONLY" "$1" || return 1; fi
  if [ -n "$SKIP" ] && has "$SKIP" "$1"; then return 1; fi
  return 0
}
BACKEND=0; FRONTEND=0; BROWSER=0; APPS=""; BACKEND_FULL=1; BUILD=1; AUDIT=1
if [ "$MODE" = full ]; then
  want backend && BACKEND=1; want frontend && FRONTEND=1; want browser && BROWSER=1
else
  [ -n "$BASE" ] || BASE=$(git merge-base HEAD origin/main 2>/dev/null || git merge-base HEAD main 2>/dev/null || true)
  [ -n "$BASE" ] || { echo "fast mode needs a base: no origin/main or main found; pass --base REF" >&2; exit 2; }
  CHANGED=$( { git diff --name-only "$BASE"; git ls-files --others --exclude-standard; } | sort -u)
  BACKEND_FULL=0; BUILD=0; AUDIT=0
  for f in $CHANGED; do
    case $f in
      backend/apps/*/*) a=${f#backend/apps/}; a=${a%%/*}
        case $a in common) BACKEND=1; BACKEND_FULL=1 ;; *) BACKEND=1; case " $APPS " in *" apps.$a "*) ;; *) APPS="$APPS apps.$a" ;; esac ;; esac ;;
      backend/*|infra/*) BACKEND=1; BACKEND_FULL=1 ;;
      scripts/release/*|scripts/dev/test-db.sh) BACKEND=1 ;;
      package.json|package-lock.json) FRONTEND=1; BUILD=1; AUDIT=1 ;;
      src/*|public/*|tests/*|scripts/run-unit-tests.mjs|vercel.json|*.config.js|*.config.mjs|jsconfig.json) FRONTEND=1
        case $f in src/*|public/*|tests/*|scripts/run-unit-tests.mjs) ;; *) BUILD=1 ;; esac ;;
    esac
  done
  want backend || BACKEND=0; want frontend || FRONTEND=0
  [ "$BACKEND_FULL" = 1 ] || [ -n "$APPS" ] || BACKEND_FULL=0
fi

if [ "$LIST" = 1 ]; then
  echo "mode: $MODE"; [ -z "${BASE:-}" ] || echo "base: $BASE"
  [ "$BACKEND" = 1 ] && echo "backend: pyflakes, release tooling tests, Django suite (${APPS:+apps:$APPS}$([ "$BACKEND_FULL" = 1 ] && echo ' full suite')), makemigrations --check"
  [ "$FRONTEND" = 1 ] && echo "frontend: npm ci$([ "$AUDIT" = 1 ] && echo ', npm audit'), npm test, npm run lint$([ "$BUILD" = 1 ] && echo ', npm run build')"
  [ "$BROWSER" = 1 ] && echo "browser: Playwright suite through Django (all shards, one run)"
  [ "$BACKEND$FRONTEND$BROWSER" != 000 ] || echo "nothing to run for this diff"
  exit 0
fi

# ---- environment, locking, caches ---------------------------------------------------------------
export PYTHONDONTWRITEBYTECODE=1 NEXT_TELEMETRY_DISABLED=1
CACHE=${VEEVEE_CI_CACHE:-$HOME/Library/Caches/veevee-ci-local}
SHA=$(git rev-parse HEAD); SHORT=$(printf %.12s "$SHA")
OUT=${TMPDIR:-/tmp}/veevee-ci-local/$SHORT-$MODE
DIRTY=$([ -z "$(git status --porcelain)" ] && echo clean || echo dirty)
mkdir -p "$CACHE" || exit 2
LOCK=$CACHE/run.lock
if ! mkdir "$LOCK" 2>/dev/null; then
  pid=$(cat "$LOCK/pid" 2>/dev/null || echo 0)
  if kill -0 "$pid" 2>/dev/null; then echo "another ci-local run is active (pid $pid); one heavy run at a time" >&2; exit 2; fi
  rm -rf "$LOCK"; mkdir "$LOCK" || exit 2
fi
echo $$ > "$LOCK/pid"
cleanup() { rm -rf "$LOCK"; }
trap cleanup EXIT; trap 'exit 130' INT TERM
rm -rf "$OUT"; mkdir -p "$OUT"; : > "$OUT/results"
START=$(date +%s)

# ---- stage runner ---------------------------------------------------------------------------------
N=0; FAILED=0; ABORT=0
detail_of() { # slug logfile
  case $1 in
    django*) grep -E '^Ran [0-9]+ tests?' "$2" | tail -1 | sed 's/ in .*//' ;;
    frontend-tests) grep -E '^(# |ℹ )(tests|pass|fail) ' "$2" | sed 's/^[# ℹ]*//' | tr '\n' ' ' ;;
    browser) grep -E '[0-9]+ (passed|failed)' "$2" | tail -2 | tr '\n' ' ' ;;
  esac
}
stage() { # slug "label" command...
  slug=$1; label=$2; shift 2
  [ "$ABORT" = 0 ] || return 0
  N=$((N + 1)); log=$OUT/$(printf %02d "$N")-$slug.log
  printf '\n>> %s\n' "$label"
  t0=$(date +%s)
  if [ "$VERBOSE" = 1 ]; then
    ( "$@"; echo $? > "$log.rc" ) 2>&1 | tee "$log"; rc=$(cat "$log.rc")
  else
    ( "$@" ) > "$log" 2>&1; rc=$?
  fi
  secs=$(( $(date +%s) - t0 ))
  if [ "$rc" = 0 ]; then res=PASS; else res=FAIL; FAILED=$((FAILED + 1)); fi
  det=$(detail_of "$slug" "$log"); det=${det:-}
  printf '%s|%s|%s|%s\n' "$res" "$label" "$secs" "$det" >> "$OUT/results"
  printf '   %s in %ss %s\n' "$res" "$secs" "$det"
  if [ "$res" = FAIL ]; then
    echo "   --- last 40 lines of $log"; tail -40 "$log" | sed 's/^/   | /'
    [ "$FAIL_FAST" = 0 ] || ABORT=1
  fi
  return 0
}
skip_note() { printf 'SKIP|%s|0|%s\n' "$1" "$2" >> "$OUT/results"; }

# ---- tool setup -------------------------------------------------------------------------------------
setup_python() {
  command -v uv >/dev/null || { echo "uv not found (needed to build the Python 3.12 environment)"; return 1; }
  key=$( { cat backend/requirements.txt backend/constraints-qualified.txt; echo pyflakes==3.2.0 3.12; } | shasum | cut -c1-12)
  VENV=$CACHE/venv-$key
  if [ ! -x "$VENV/bin/python" ]; then
    echo "building $VENV"
    uv venv --python 3.12 "$VENV" && VIRTUAL_ENV=$VENV uv pip install -c backend/constraints-qualified.txt \
      -r backend/requirements.txt pyflakes==3.2.0 || { rm -rf "$VENV"; return 1; }
  fi
  echo "$VENV/bin/python" > "$OUT/python"; "$VENV/bin/python" --version
}
setup_node() {
  command -v node >/dev/null && command -v npm >/dev/null || { echo "node/npm not found"; return 1; }
  case $(node -v) in v22.*) ;; *) echo "warning: CI uses Node 22, this is $(node -v)" ;; esac
  stamp=node_modules/.ci-local-stamp; want_stamp=$(shasum package-lock.json | cut -c1-40)-$(node -v)
  if [ -d node_modules ] && [ "$(cat "$stamp" 2>/dev/null)" = "$want_stamp" ]; then
    echo "node_modules matches package-lock.json for $(node -v); skipping npm ci"
  else
    npm ci && printf '%s\n' "$want_stamp" > "$stamp"
  fi
}
# test-db.sh looks for libvips in a few known places; fail early (not 17 minutes into the suite) when none has it.
need_libvips() {
  for d in "${VEEVEE_LIBVIPS_DIR:-/nonexistent}" "$(dirname "$(command -v vips 2>/dev/null || echo /x/vips)")/../lib" \
           "$HOME/.local/state/home-manager/gcroots/current-home/home-path/lib" "$HOME/.nix-profile/lib" /opt/homebrew/lib; do
    [ -e "$d/libvips.42.dylib" ] || [ -e "$d/libvips.so.42" ] && return 0
  done
  echo "libvips library not found (install libvips, or set VEEVEE_LIBVIPS_DIR to the directory holding libvips.42.dylib)"; return 1
}
need_docker() { docker info >/dev/null 2>&1 || { echo "Docker is not running; start it (OrbStack) and re-run"; return 1; }; }
# manage.py run from backend/ as in CI. Passed to test-db.sh as the "interpreter" argument list: a /bin/sh wrapper
# would lose DYLD_FALLBACK_LIBRARY_PATH (macOS SIP strips it for system binaries), so use Python itself.
MANAGE='import os, sys, runpy; os.chdir("backend"); sys.path.insert(0, os.getcwd()); sys.argv = ["manage.py"] + sys.argv[1:]; runpy.run_path("manage.py", run_name="__main__")'
PY() { cat "$OUT/python" 2>/dev/null; }
python_version() { [ -s "$OUT/python" ] && "$(PY)" --version 2>&1 | head -1 || echo "python not used"; }

# ---- backend --------------------------------------------------------------------------------------
if [ "$BACKEND" = 1 ]; then
  stage backend-setup "Backend: Python 3.12 environment" setup_python
  if [ -s "$OUT/python" ]; then
    stage docker "Backend: Docker available" need_docker
    stage libvips "Backend: libvips available" need_libvips
    stage pyflakes "Backend: undefined-name scan" sh -c \
      'cd backend && if "$0" -m pyflakes apps config deploy parity testsupport 2>&1 | grep -v "/migrations/" | grep "undefined name "; then exit 1; fi' "$(PY)"
    stage release-tests "Backend: release tooling tests" "$(PY)" -m unittest discover -s scripts/release -p 'test_*.py'
    # Django runs from backend/ exactly as in CI; test-db.sh supplies the disposable PostgreSQL and clean environment.
    if [ "$BACKEND_FULL" = 1 ] || [ "$MODE" = full ]; then
      stage django "Backend: Django suite (full)" scripts/dev/test-db.sh "$(PY)" -c "$MANAGE" test --noinput --parallel 1
    elif [ -n "$APPS" ]; then
      # shellcheck disable=SC2086
      stage django "Backend: Django suite (changed apps:$APPS)" scripts/dev/test-db.sh "$(PY)" -c "$MANAGE" test --noinput --parallel 1 $APPS
    else
      skip_note "Backend: Django suite" "no app code changed"
    fi
    stage migrations "Backend: migrations match the models" scripts/dev/test-db.sh "$(PY)" -c "$MANAGE" makemigrations --check --dry-run
  fi
fi

# ---- frontend -------------------------------------------------------------------------------------
if [ "$FRONTEND" = 1 ] || [ "$BROWSER" = 1 ]; then
  stage frontend-install "Frontend: npm ci (skipped when package-lock.json is unchanged)" setup_node
fi
if [ "$FRONTEND" = 1 ]; then
  [ "$AUDIT" = 0 ] || stage frontend-audit "Frontend: npm audit --omit=dev" npm audit --omit=dev
  stage frontend-tests "Frontend: npm test" npm test
  stage frontend-lint "Frontend: npm run lint" npm run lint
  if [ "$BUILD" = 1 ]; then stage frontend-build "Frontend: npm run build" npm run build
  else skip_note "Frontend: npm run build" "fast mode, no package or config change"; fi
fi

# ---- browser --------------------------------------------------------------------------------------
if [ "$BROWSER" = 1 ]; then
  [ -s "$OUT/python" ] || stage browser-setup "Browser: Python 3.12 environment" setup_python
  if [ -s "$OUT/python" ]; then
    stage browser-docker "Browser: Docker available" need_docker
    stage browser-libvips "Browser: libvips available" need_libvips
    stage browser "Browser: Playwright suite through Django (all shards, one run)" \
      scripts/dev/test-db.sh "$(PY)" scripts/dev/browser-harness.py --install-browser
  fi
fi
[ "$MODE" = full ] || skip_note "Browser: Playwright suite" "fast mode"

# ---- summary --------------------------------------------------------------------------------------
TOTAL=$(( $(date +%s) - START ))
RAN=$(grep -c . "$OUT/results"); [ "$RAN" -gt 0 ] || { echo "nothing ran"; exit 0; }
VERDICT=PASSED; [ "$FAILED" = 0 ] || VERDICT="FAILED ($FAILED stage(s))"
{
  echo "### Local CI: $VERDICT"
  echo
  echo "- Mode: $MODE$([ "$MODE" = fast ] && echo " (changed-area only, not a substitute for a full run)")"
  echo "- Commit: $SHA (working tree $DIRTY) on $(git rev-parse --abbrev-ref HEAD)"
  echo "- Run: $(date -u +%Y-%m-%dT%H:%MZ), ${TOTAL}s total, $(uname -sm), node $(node -v 2>/dev/null), $(python_version)"
  echo "- Script: scripts/ci-local.sh (mirrors .github/workflows/ci.yml; logs in $OUT)"
  echo
  echo "| Stage | Result | Time | Detail |"
  echo "| --- | --- | --- | --- |"
  awk -F'|' '{ printf "| %s | %s | %ss | %s |\n", $2, $1, $3, $4 }' "$OUT/results"
} > "$OUT/summary.md" 2>/dev/null
printf '\n==== SUMMARY (paste into the PR description) ====\n'; cat "$OUT/summary.md"; printf '\nsummary file: %s\n' "$OUT/summary.md"
[ "$FAILED" = 0 ]
