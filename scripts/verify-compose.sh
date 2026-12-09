#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
export CSR_REVIEW_PORT="${CSR_REVIEW_PORT:-18080}"
export CSR_INTAKE_PORT="${CSR_INTAKE_PORT:-18081}"
python=.venv/bin/python
project="csr-check-$$-${RANDOM}"
compose=(docker compose --project-name "$project" -f docker-compose.yml -f docker-compose.verify.yml)

cleanup() {
    local code=$?
    if (( code != 0 )); then
        "${compose[@]}" logs --no-color || true
    fi
    "${compose[@]}" down --volumes --remove-orphans || {
        if (( code == 0 )); then code=1; fi
    }
    exit "$code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

docker info --format '{{.ServerVersion}}'
docker compose version
"${compose[@]}" build
"${compose[@]}" run --rm --no-deps -T worker python eval/replay.py --seed-stack /state/replay-fixtures
"${compose[@]}" up --wait --wait-timeout 120 --no-build
intake="http://127.0.0.1:$CSR_INTAKE_PORT"
reviewer="http://127.0.0.1:$CSR_REVIEW_PORT"
"$python" scripts/http_smoke.py --intake "$intake" --review "$reviewer"
"$python" eval/replay.py --stack "$intake" "$reviewer" --out reports/compose-replay

# Independent of decision history: inspect the mock endpoint and the local mail sink.
"${compose[@]}" exec -T mock-servicenow python -c \
    'import json,urllib.request; count=json.load(urllib.request.urlopen("http://127.0.0.1:8000/_mock/effects",timeout=5))["write_requests"]; assert count == 0, f"{count} ServiceNow writes attempted"'
logs=$("${compose[@]}" logs --no-color worker reviewer)
if grep -Eq 'mock_review_mail|triage_effect_uncertain' <<< "$logs"; then
    echo "Shadow flow attempted a mail or external effect" >&2
    exit 1
fi
echo "Shadow mode: no ServiceNow write requests or review mail recorded."
