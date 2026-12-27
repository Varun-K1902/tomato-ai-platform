#!/bin/sh
# Runs every test file at the same time, each in its own container, then the one file that must run alone.
# Needs the test stack: docker compose -p tomato-test -f docker-compose.test.yml up -d
cd "$(dirname "$0")/.." || exit 1
export MSYS_NO_PATHCONV=1  # Git Bash on Windows would otherwise rewrite /app into a Windows path
run() {
  docker run --rm --network tomato-test_default -v "$(pwd -W 2>/dev/null || pwd):/app:ro" -w /app \
    tomato-platform python -m pytest -p no:cacheprovider --tb=short "tests/$1.py" > "${TMPDIR:-/tmp}/$1.log" 2>&1
  code=$?; echo "$1: $(tail -1 "${TMPDIR:-/tmp}/$1.log")"; return $code
}
failed=0; jobs=""
for file in test_units test_hostile_input test_judge_findings test_load_rules test_api test_routing test_limits test_cache test_guardrails test_platform; do
  run "$file" & jobs="$jobs $!"
done
for job in $jobs; do wait "$job" || failed=1; done
run test_real_failures || failed=1
exit $failed
