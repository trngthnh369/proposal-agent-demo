#!/bin/sh
# Smoke test of the compose stack: starts it, checks health and the proxy allow/deny rules.
# Usage: sh scripts/compose-smoke.sh [--down]   (--down removes the stack and its volume after)
set -u

PORT="${WEB_PORT:-8080}"
BASE="http://127.0.0.1:$PORT"
failures=0

expect() {
  want=$1
  shift
  got=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$@")
  if [ "$got" = "$want" ]; then
    echo "ok   $want  $*"
  else
    echo "FAIL $got (want $want)  $*"
    failures=$((failures + 1))
  fi
}

docker compose up --build --wait --wait-timeout 300 || {
  docker compose ps
  docker compose logs --tail 50
  exit 1
}

expect 200 "$BASE/"
expect 200 "$BASE/api/healthz"
if curl -s --max-time 10 "$BASE/api/healthz" | grep -q '"mode":"mock"'; then
  echo "ok   healthz reports mock mode"
else
  echo "FAIL healthz does not report mock mode"
  failures=$((failures + 1))
fi

# /mock/ is read-only from the browser origin, and the fault switch is never reachable.
expect 200 "$BASE/mock/"
expect 200 "$BASE/mock/?page=1"
expect 403 -X POST "$BASE/mock/"
expect 403 -X PUT "$BASE/mock/"
expect 403 -X DELETE "$BASE/mock/"
expect 403 -X POST "$BASE/mock/rest/api/3/issue"
expect 403 -X POST "$BASE/mock/webhooks/deal"
expect 403 -X POST "$BASE/mock/_fail_next"
expect 403 "$BASE/mock/_fail_next"
expect 403 "$BASE/mock//_fail_next"
expect 403 "$BASE/mock/%5Ffail_next"
expect 403 "$BASE/mock/_FAIL_NEXT"

# Requests for any other host name are refused (DNS rebinding guard).
expect 421 -H "Host: rebind.example" "$BASE/api/healthz"
expect 200 -H "Host: localhost" "$BASE/api/healthz"

# P6: one full run through nginx in mock mode: create, events, approve, delivered records.
json_field() {
  # Prints the string value of a top-level JSON field (enough for the ids and statuses here).
  sed -n "s/.*\"$1\":\"\([^\"]*\)\".*/\1/p"
}
wait_status() {
  want=$1
  tries=0
  while [ $tries -lt 60 ]; do
    status=$(curl -s --max-time 10 "$BASE/api/runs/$run_id" | json_field status)
    [ "$status" = "$want" ] && return 0
    tries=$((tries + 1))
    sleep 1
  done
  return 1
}
check() {
  if "$@"; then echo "ok   $label"; else echo "FAIL $label"; failures=$((failures + 1)); fi
}
expect 415 -X POST -H "Content-Type: text/plain" --data 'brief' "$BASE/api/runs"
brief=$(curl -s --max-time 10 "$BASE/api/samples" | sed -n 's/.*"text":"\([^"]*\)".*/\1/p' | head -n 1)
run_id=$(curl -s --max-time 10 -X POST -H "Content-Type: application/json" \
  --data "{\"brief\":\"$brief\"}" "$BASE/api/runs" | json_field run_id)
label="POST /api/runs returned a run id"; check test -n "$run_id"
label="run reached awaiting_review"; check wait_status awaiting_review
label="sample brief retrieved in vector mode"
check sh -c "curl -s --max-time 10 '$BASE/api/runs/$run_id' | grep -q '\"retrieval_mode\":\"vector\"'"
label="event stream replays awaiting_review through nginx"
check sh -c "curl -s -N --max-time 3 '$BASE/api/runs/$run_id/events' | grep -q 'event: awaiting_review'"
expect 200 -X POST -H "Content-Type: application/json" \
  --data '{"expected_version":1,"submission_id":"compose-smoke-1","decision":"approve"}' \
  "$BASE/api/runs/$run_id/review"
label="run completed after approval"; check wait_status completed
label="mock payload page lists the run's records"
check sh -c "curl -s --max-time 10 '$BASE/mock/?run_id=$run_id' | grep -q 'epic'"
expect 200 "$BASE/api/runs/$run_id/ledger"

# Only web is published, and only on loopback.
web_binding=$(docker compose port web 8080)
case "$web_binding" in
  127.0.0.1:*) echo "ok   web published on $web_binding" ;;
  *) echo "FAIL web published on '$web_binding'"; failures=$((failures + 1)) ;;
esac
# For a port that is not published, `docker compose port` exits 0 and prints a binding on
# host port 0: ":0" with Docker Desktop, "invalid IP:0" on Linux.
for target in db:5432 api:8000 mock-integrations:8000; do
  service=${target%%:*}
  binding=$(docker compose port "$service" "${target##*:}" 2>/dev/null)
  case "$binding" in
    "" | *":0") echo "ok   $service has no published port" ;;
    *) echo "FAIL $service published on $binding"; failures=$((failures + 1)) ;;
  esac
done

if [ "${1:-}" = "--down" ]; then
  docker compose down -v
fi

if [ "$failures" -gt 0 ]; then
  echo "compose smoke: $failures failure(s)"
  exit 1
fi
echo "compose smoke: all checks passed"
