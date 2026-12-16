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
