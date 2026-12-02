# Query cache and ingestion safety

## Behavior

The API stores computed query results in `query_cache_v2` instead of reading or
appending to the legacy `request_cache` collection. Existing HTTP response
formats are unchanged.

- A cache entry's unique `_id` hashes the database/collection, query type,
  parameters, BSON-encoded pipeline and completed data generation. BSON encoding
  preserves field order for compound sorts. Empty results are cacheable.
- Entries expire after one hour. Reads check expiry immediately; a TTL index
  removes expired entries asynchronously. Cache hits do not write to MongoDB.
- Supply and nonempty-address statistics reuse cached aggregations. Concurrent
  misses may still compute independently; atomic upserts prevent duplicate rows,
  not duplicate computation.
- The daemon invalidates the generation before its first write. It publishes a
  new ready generation only after address updates and canonical-chain checks.
  Fetched block heights and parent hashes are checked before insertion.
- RPC failures before ingestion preserve the previous ready generation. After
  all writes finish, the daemon records the expected tip and can retry canonical
  verification without replaying balance updates. A crash during mutation or
  detected inconsistency still requires verified recovery.
- A lagging or temporarily unavailable node is retried at the polling interval;
  it is not treated as a confirmed reorg. RPC calls have connection/read timeouts.
- Cache read/write failures fall back to the underlying query. Ingestion-state
  write failures propagate rather than silently certifying incomplete data.

The legacy cache is not migrated or deleted. Its cleanup is separate maintenance.

### Writer handoff

The journal still requires one externally fenced writer. Stop the previous
writer before switching modes. Before any replay or new intent, the journal
durably replaces the observed ready generation with an unready journal marker
(or inserts it on an empty database). A competing generation change or an
unfinished legacy batch stops the handoff before journal writes. The marker
survives restart: independent HTTP processes bypass cache while it is present.
Non-primary and verify-only readers bypass cache regardless of generation.

Returning to legacy requires fencing the journal writer and passing the
existing journal-intent and vault-reservation startup checks. Only then may
the daemon retire its journal marker. It never restores the old ready token;
the next verified legacy write can publish a new one. This is not a lock
against concurrent journal writers, snapshot isolation or an online cutover.

## Compatibility and limitations

**Operational change:** the daemon stops on unfinished updates or noncanonical
data instead of continuing with potentially inconsistent statistics. Accept this
behavior and establish a recovery procedure before deploying.

The legacy writer checks every regular transaction's output descriptors before
stripping script metadata or modifying that block's UTXOs. A single-destination
script without its address stops the batch unready. Ordinary single-address
outputs and addressless `nulldata` beginning with OP_RETURN need no extra RPC.
For addressless `nonstandard` scripts, Core must independently classify the
script bytes with `decodescript`; wrapper addresses in that reply do not belong
to the output. A multisig or vault script claiming a single destination must
decode to that same single destination. Multiple destinations remain unsupported.

A missing input UTXO uses the same rule on the exact output from verbose
`getrawtransaction` (requires a transaction index). A missing tracked UTXO,
incomplete descriptor, or unavailable lookup stops ingestion. Verify both RPC
methods before deployment. No skip-marker collection, history scan, or
backfill is required for intentionally unindexed outputs from older writers.

The `writes_complete` marker distinguishes a completed batch awaiting RPC
verification from an interrupted batch. Only the former can resume automatically:
the generation token must come from an output-checking writer, and the stored
height/hash must still match the recorded tip and the node. Stop the old writer
before upgrading. A pre-upgrade unready batch needs verified recovery; do not
edit its token or readiness flags. An already-ready database is not audited by
this change. Start from a trusted checkpoint; if earlier outputs may have been
omitted, verify or rebuild the index separately before serving it.

A missing or unready marker makes API queries bypass the cache. This does not
repair underlying data: reads during an update retain the existing uncached
behavior, without transaction-level snapshot isolation. Matching the stored tip
to the node does not prove historical address balances or UTXOs are correct.

`requirements-runtime.lock` constrains the existing runtime so application and
test builds resolve the same libraries. These are legacy dependencies with known
advisories; pinning them is not a security fix. Dependency/runtime modernization
and advisory triage remain separate work. Passing tests or `pip check` does not
establish production readiness or security clearance.

## Run the tests

Run the following Bash commands from the repository root with Docker available.
They build the application image, run tests against MongoDB 6.0.13, and exercise
the unmodified application image over HTTP and through actual daemon ingestion,
using synthetic data and an RPC stub. CI repeats the checks on MongoDB 4.2.24
and 6.0.13; this does not identify or certify a production deployment.

The tests accept only the named test MongoDB host and generate disposable
database names. Do not substitute production connection strings or real data.
Use a clean set of the names below; the preflight refuses existing containers.
No host ports are exposed.

```bash
set -euo pipefail
for name in api-cache-test-mongo api-cache-test-rpc api-cache-smoke-local; do
  if docker container inspect "$name" >/dev/null 2>&1; then
    echo "Test container already exists: $name" >&2
    exit 1
  fi
done
docker network create --internal api-cache-test-network
cleanup() {
  docker rm -f api-cache-smoke-local api-cache-test-rpc api-cache-test-mongo >/dev/null 2>&1 || true
  docker network rm api-cache-test-network >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker build -t api-cache-candidate:local .
docker run --rm --network none --entrypoint python api-cache-candidate:local -m pip check
docker build --build-arg PYTHON_VERSION=3.8 -f tests/Dockerfile -t api-cache-tests:local .
docker run --detach --rm --name api-cache-test-mongo \
  --network api-cache-test-network mongo:6.0.13 --bind_ip_all --quiet
docker run --rm --network api-cache-test-network \
  -e TEST_MONGODB_URI=mongodb://api-cache-test-mongo:27017 \
  -e COVERAGE_FILE=/tmp/cache.coverage \
  --mount "type=bind,source=$PWD,target=/work,readonly" \
  api-cache-tests:local tests/cache -q --cov=db.query_cache --cov-branch \
  --cov-report=term-missing --cov-fail-under=80

docker run --detach --rm --name api-cache-test-rpc \
  --network api-cache-test-network \
  --mount "type=bind,source=$PWD,target=/work,readonly" \
  --entrypoint python api-cache-tests:local /work/tests/fake_rpc.py
TEST_DATABASE="api_cache_http_${RANDOM}_$$"
docker run --detach --rm --name api-cache-smoke-local \
  --network api-cache-test-network \
  -e DB_URL=api-cache-test-mongo -e "DB_NAME=$TEST_DATABASE" \
  -e RPC_HOST=api-cache-test-rpc api-cache-candidate:local
docker run --rm --network api-cache-test-network \
  -e TEST_MONGODB_URI=mongodb://api-cache-test-mongo:27017 \
  -e "TEST_DATABASE=$TEST_DATABASE" -e TEST_API_URL=http://api-cache-smoke-local:5000 \
  --mount "type=bind,source=$PWD,target=/work,readonly" \
  --entrypoint python api-cache-tests:local /work/tests/http_smoke.py
docker run --rm --network api-cache-test-network \
  -e DB_URL=api-cache-test-mongo -e "DB_NAME=${TEST_DATABASE}_daemon" \
  -e RPC_HOST=api-cache-test-rpc \
  --mount "type=bind,source=$PWD/tests,target=/checks,readonly" \
  --entrypoint python api-cache-candidate:local /checks/daemon_smoke.py
TEST_NETWORK=api-cache-test-network TEST_DATABASE="$TEST_DATABASE" \
  API_IMAGE=api-cache-candidate:local bash tests/recovery_smoke.sh
```

Coverage is reported for `db.query_cache`, not the whole application. The suite
covers query identity, expiry, concurrent upserts, write errors, ingestion,
generation changes and reorg checks. The HTTP smoke expects 20 repeated requests
to cause two address aggregations, then verifies fresh data after a generation
change. Synthetic tests do not replace real-chain integration or recovery drills.

The pull-request workflow runs these checks and uploads JUnit/coverage reports
and a candidate-image archive identified by source SHA and MongoDB test version,
retained for seven days.
The workflow has read-only repository permissions and does not publish images
to a registry or deploy them. The existing release workflow is unchanged.
The required `build` check aggregates both MongoDB matrix jobs. It runs even
when a dependency fails and passes only when the complete matrix succeeds;
failure, cancellation and skipped jobs must not produce a successful gate.

The [isolated recovery drill](recovery-drill.md) adds real dump/restore and
interrupted-worker checks on synthetic data. Its log is included with the CI
test reports. It does not establish a production backup or replace independent
reconciliation of application data before deployment.

## Deployment prerequisites

1. Review and validate the API and daemon together on an isolated database.
   Exercise interrupted ingestion, reorg detection and the recovery procedure.
2. Verify existing blocks, UTXOs and balances against a canonical checkpoint.
   Neither a matching tip hash nor a successful subsequent update proves the
   consistency of historical data.
3. Confirm a backup and application-data-only recovery path. Do not restore
   `cache_state` or `query_cache_v2` from a backup.
4. Deploy the daemon before the API. A database without a ready marker bypasses
   caching until a complete new ingestion has published a ready generation.
5. Verify canonical tip, ready state and repeated-request behavior. Compare
   HTTP errors, worker timeouts, slow queries and database load with baseline.
   Leave legacy-cache deletion outside this rollout.

## Recovery and rollback

After an interrupted update or detected reorg, stop the affected daemon and
preserve diagnostic evidence and a backup. Verify or rebuild application data
from a canonical source in isolation. Do not reset the marker just to restart
ingestion, or assume that bypassing the cache makes inconsistent data safe.

Only after data consistency has been independently verified, with the daemon
still stopped, may the operator remove the `_id: "blockchain"` marker from
`cache_state`. Restart and verify a complete update publishes a fresh ready
generation. This is a prerequisite, not an automated data-recovery implementation.

Roll back the API first, confirm all API instances use the previous image, then
stop all new daemon instances. In the same controlled window, invalidate cache
state using the new image and the approved database configuration, before
starting an old daemon:

```bash
python -c 'from mongoengine import connect; from db.db import get_db_uri; from db.query_cache import invalidate; connect(host=get_db_uri()); invalidate()'
```

This rotates the generation and clears the completed-write marker. If it fails,
stop the rollback rather than starting the old daemon. On a later re-upgrade,
verify application-data consistency and follow the recovery prerequisites before
removing the disabled marker. Do not reuse a ready generation across rollback.

**Do not run the new API with the old daemon:** the old
daemon does not invalidate generations and could leave cached results stale.
The previous code ignores the new collections but also lacks these safety
guards. Do not roll back merely to bypass a known data-integrity failure.
