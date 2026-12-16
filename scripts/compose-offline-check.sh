#!/bin/sh
# P3 compose-level check: the built api image starts, migrates, seeds and serves `vector`
# retrieval with no outbound network (internal-only compose network, real baked model).
# Runs under its own project name, so the default `proposal-agent` stack and volume are
# never touched; the check removes its own containers and volume when it ends.
# Usage: sh scripts/compose-offline-check.sh
set -u

PROJECT="${OFFLINE_CHECK_PROJECT:-proposal-agent-offline}"
compose() {
  docker compose -p "$PROJECT" -f docker-compose.yml -f scripts/compose.offline.yml "$@"
}
cleanup() { compose down -v --remove-orphans >/dev/null 2>&1; }
trap cleanup EXIT

failures=0
check() {
  if "$@"; then echo "ok   $*"; else echo "FAIL $*"; failures=$((failures + 1)); fi
}

compose up --build --wait --wait-timeout 600 db api || {
  compose ps
  compose logs --tail 80 api
  exit 1
}

api() { compose exec -T api "$@"; }

check api python -c "
import json, urllib.request
body = json.load(urllib.request.urlopen('http://127.0.0.1:8000/api/healthz', timeout=5))
assert body['ready'] is True and body['db'] == 'ok', body
"
# No outbound route: a TCP connect to a public address must fail.
check api python -c "
import socket, sys
try:
    socket.create_connection(('1.1.1.1', 443), timeout=3)
except OSError:
    sys.exit(0)
sys.exit('outbound connection succeeded')
"
check api python -c "
import asyncio, json, pathlib, psycopg
from proposal_agent.config import get_settings
from proposal_agent.embeddings import LocalEmbedder
from proposal_agent.retrieval import Retriever, RetrieverConfig
from proposal_agent.retrieval.pg_store import PostgresChunkStore

async def main():
    s = get_settings()
    embedder = LocalEmbedder(s.library_embedding_model, cache_dir=s.model_cache_dir,
                             expected_revision=s.library_embedding_revision)
    async with await psycopg.AsyncConnection.connect(s.database_url.get_secret_value()) as c:
        retriever = Retriever(embedder=embedder, chunk_store=PostgresChunkStore(c),
                              config=RetrieverConfig(min_cosine=s.retrieval_min_cosine))
        for probe, want in (('probe-08', 'vector'), ('probe-07', 'catalog_baseline')):
            text = json.loads(pathlib.Path(f'/app/data/briefs/probes/{probe}.json').read_text())['text']
            mode = (await retriever.retrieve(text)).mode.value
            print(probe, mode)
            assert mode == want, (probe, mode)

asyncio.run(main())
"

if [ "$failures" -gt 0 ]; then
  echo "compose offline check: $failures failure(s)"
  exit 1
fi
echo "compose offline check: all checks passed"
