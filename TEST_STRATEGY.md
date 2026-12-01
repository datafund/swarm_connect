# Testing Strategy

The suite in `tests/` is the source of truth for what is covered: one
`test_<area>.py` module per feature (stamps, data, pool, chunks, notary, x402,
for-owner, metrics, …). This file does not list tests or counts — those went stale
the last time it did. It records the rules the suite follows and the reasons for
them.

## Running the suite

```bash
python -m pytest tests/ -q                      # everything (hermetic, see below)
python -m pytest tests/test_stamp_pool.py -v    # one area
```

## In CI

`.github/workflows/tests.yml` runs the default (hermetic) suite on every pull
request, and `deploy.yml` calls it as its gate, so nothing deploys unless it
passes. It runs on Python 3.12, the image's interpreter, and installs exactly
what the image ships plus the test-only packages: `pip install --no-deps
--require-hashes -r requirements.lock -r requirements-dev.lock`, then `pip
check`, which fails the run if a lock misses a dependency or pins a conflicting
one (#523). The image installs `requirements.lock` only, so pytest and
pytest-asyncio are not in production (#430). `requirements-dev.lock` is
compiled with `-c requirements.lock`, so a package in both locks has the same
pin.

A local venv built from `requirements.txt` and `requirements-dev.txt` resolves
whatever is current, so it can differ from CI. To reproduce CI, build a Python
3.12 venv from the locks:

```bash
uv venv -p 3.12 .venv
uv pip install --python .venv --no-deps --require-hashes -r requirements.lock -r requirements-dev.lock
uv pip check --python .venv
```

The `lock-sync` job (pull requests only) runs `scripts/check_lock_sync.sh` with
uv 0.11.17, installed from `.github/uv-pin.txt` with `--require-hashes`. The
script checks each lock twice, the runtime lock first:

1. It reruns the command in the lock's header on a copy and fails if the result
   differs from the committed lock. Because uv keeps an existing lock's pins
   wherever they still satisfy the input, this moves nothing that is valid; it
   fails on a package added to or removed from `requirements.txt` or
   `requirements-dev.txt`, or a floor raised above the locked version, without
   regenerating.
2. uv also keeps an existing lock's hashes, so the first pass cannot see a
   changed or deleted `--hash` line. The script therefore compiles each input
   again into a new file, with no lock to start from, constrained to the
   committed pins without their hashes, and fails unless every package has
   exactly the hashes the committed lock lists. Each block is compared on its
   own, by name, version and marker, so a version pinned twice under two
   markers cannot hide a missing hash behind the other block.

The script exits 1 only for a lock difference. A tool error (uv, diff or the
hash comparison itself failing) exits 2.

The second pass takes the hashes from PyPI, so it also fails when a pinned
version gains a file after the lock was made, although the lock is not wrong.
That, and the need for PyPI at all, is why the job does not run when
`deploy.yml` calls the workflow. Run the script locally the same way (it needs
uv 0.11.x and python3, and does not change the working tree). To fix a failure,
run the two commands in the header of `requirements.txt` and commit both locks;
for a hash failure, first find out why the hashes differ.

`tests/test_ci_workflow.py` keeps the workflow on both locks and the image on
the runtime lock, keeps the sync check in place, and keeps CI, the Dockerfile
base image and the locks on one Python version, with the base image pinned by
digest.

`.github/workflows/image.yml` builds the Docker image on every pull request
(#486): `docker build --pull --no-cache --platform linux/amd64`, so neither a
cached pip layer nor a stale base image can hide a lock that a clean build
rejects. That happened on 2026-10-05, when every staging deploy failed at the
image build and no PR check had built it (#483). linux/amd64 is what the deploy
hosts run. The same job then starts the image with only `SWARM_BEE_API_URL`
set, pointing at a port nothing listens on, with `--network none`, and fails
unless `curl -f http://localhost:8000/` (the compose healthcheck) answers 200
within 30 tries, 2 s apart: about a minute when the port refuses, and at most
about 6 minutes when the app accepts connections but never answers (each try
waits up to 10 s), inside the job's 20-minute timeout. `/` answers 200 with `status: degraded` while Bee is
unreachable, and a refused port builds the first health snapshot at once, so
the check never waits for `HEALTH_SNAPSHOT_FIRST_WAIT_SECONDS`. Once `/` answers, it runs `python -m app.x402.check_config` in the container (x402 off by default), which must exit 0 (#617). Then it checks TLS trust offline in the container (#595): httpx2 verifies against the OS CA bundle from `ca-certificates`, not certifi, so the step fails unless `/etc/ssl/certs/ca-certificates.crt` holds certificates and an httpx2 transport's context verifies and has them loaded. It then runs three offline handshakes with a local TLS server and a fresh self-signed certificate, which must be refused by default httpx2, accepted by a client that trusts that certificate, and refused for another host name. Last, it checks offline that pytest, pytest-asyncio, pluggy, iniconfig and packaging cannot be imported in the image (#430). On failure the
job prints the container log; the container is always removed.
`deploy.yml` does not call it: each deploy host builds the image itself before
stopping the running gateway, so a broken build there already stops the deploy
safely. `tests/test_ci_workflow.py` keeps the job uncached and its smoke check
in place. To reproduce it locally:

```bash
docker build --pull --no-cache --platform linux/amd64 -t swarm_connect:ci .
docker run -d --name swarm_connect_ci --network none \
  -e SWARM_BEE_API_URL=http://localhost:1 swarm_connect:ci
docker exec swarm_connect_ci curl -fsS --max-time 10 -o /dev/null http://localhost:8000/
docker rm -f swarm_connect_ci
```

On an arm64 machine the amd64 build runs under emulation and is much slower
than in CI.

Known limits of the image job:

- A direct push to `dev` or `main` that skipped a pull request is built only
  on the deploy hosts, which reuse their Docker layer cache.
- It blocks a merge only once `docker-build` is a required status check in
  the branch protection settings; until then a red run is advisory.

## The default run is hermetic

- **No network.** Bee and chain calls are mocked. The live modules are opt-in (next
  section).
- **No writes to the working tree** (the x402 audit log still lands in `logs/` until #404 redirects it). `tests/conftest.py` points every persisted
  state file (pool inventory, pool allowance, stamp ownership, bandwidth credit,
  spend budget) at a temporary directory before the app is imported, because those
  services are module-level singletons that read their paths at import time (#335).
  A test that constructs its own service with a mocked `settings` must pass an
  explicit path (`tmp_path`), otherwise the path is the mock's `repr` and a
  `MagicMock/` directory appears in the repo. `data/`, `logs/` and `MagicMock/` are
  also in `.gitignore` as a backstop, not as the fix.
- **No rate limits or spend caps deciding unrelated outcomes.** `conftest.py`
  disables the global limiter and resets the daily spend budget per test; tests
  about those features configure them explicitly.

## Live gateway tests are opt-in

`pytest tests/` is hermetic. Nothing in it reaches a live gateway unless you say so.

`tests/test_integration_gateway.py` and `tests/test_x402_live.py` both require an
explicit opt-in, on separate switches:

| variable | effect | default |
|---|---|---|
| `RUN_LIVE_TESTS=1` | run the live modules at all | off |
| `GATEWAY_URL=...` | which gateway to talk to (both modules; `TEST_GATEWAY_URL` is a legacy alias) | staging (**never** production) |
| `ALLOW_LIVE_STAMP_PURCHASE=1` | let a test have the gateway buy a postage batch (the integration fixture's fallback, and `test_free_tier_access`) | off |
| `TEST_WALLET_PRIVATE_KEY` | run `test_payment_with_x402_client`, which **pays** from that wallet for a batch. Set it with `read -rs TEST_WALLET_PRIVATE_KEY && export TEST_WALLET_PRIVATE_KEY`, not on the command line, and use a separate wallet with a small balance | unset |

The x402 payment and free-tier tests also read `GET /health` and skip unless the
gateway reports x402 enabled (and the free tier, for the free-tier tests). With x402
off, a valid stamp request is not refused with 402; it buys a batch.

```bash
RUN_LIVE_TESTS=1 pytest tests/test_integration_gateway.py -v -s          # staging
RUN_LIVE_TESTS=1 GATEWAY_URL=http://localhost:8000 pytest ... -v -s      # a local gateway
```

`tests/test_collection_bee_roundtrip.py`, the collection round trip (#700), is
opt-in on `RUN_BEE_COLLECTION_TEST=1`. It uploads tars through the gateway app (in
process) to a real Bee node and downloads every file back by its path, the root
with and without `index.html`, a directory index and an error document. It needs a
Bee API URL and a usable postage batch; uploads are deferred, so one node without
peers works. A local Bee 2.8.1 (arm64; `bee dev` no longer exists in 2.8.1):

1. Run `ethersphere/bee-factory-blockchain:v2.8.1-arm64` (anvil) on a Docker
   network with the alias `anvil`. Load its chain: send `anvil_loadState` with
   the `state` value from `/anvil-state.json` in the image, then `evm_setTime`
   (now) and `anvil_mine`.
2. Copy `/home/bee/.bee` out of `ethersphere/bee-factory-queen:v2.8.1-arm64`, and
   run `ethersphere/bee:2.8.1` on the same network with that directory mounted
   and the queen image's command flags (`docker inspect` shows them; add
   `--data-dir`). Publish the API port on `127.0.0.1` only, on a port nothing else
   uses.
3. Buy a depth-17 batch (`POST /stamps/10000000000/17`) and wait until
   `GET /stamps/<id>` shows `usable: true`.

```bash
RUN_BEE_COLLECTION_TEST=1 BEE_COLLECTION_TEST_URL=http://127.0.0.1:<port>/ \
  BEE_COLLECTION_TEST_STAMP=<batch id> pytest tests/test_collection_bee_roundtrip.py -s
```

Remove the containers afterwards.

`tests/test_bee_keys_drill.py`, the Bee keystore restore drill (#494), is opt-in
on its own switch, `RUN_BEE_DRILL=1`. It needs a local Docker daemon and the `age`
CLI. It uses only a throwaway identity, runs every Bee container with `--network
none`, and reaches no gateway or chain. The hermetic checks of the same scripts are
in `tests/test_backup_bee_keys.py` and run by default.

```bash
RUN_BEE_DRILL=1 pytest tests/test_bee_keys_drill.py -s
```

`tests/test_backup_s3_minio.py`, the S3 off-host copy of `backup_state.sh`
against a real object store (#493), is opt-in on `RUN_S3_BACKUP_TEST=1`. It
needs a local Docker daemon. It builds a small runner image (Debian with `age`,
plus the pinned rclone binary copied from the `rclone/rclone` image), then runs
MinIO and the runner on a `docker network create --internal` network that
reaches nothing else. It covers success with a full restore (checksum, `age -d`,
unpack, compare), wrong credentials and an unreachable endpoint. The MinIO image
is `bitnamilegacy/minio`, pinned by digest: MinIO's own images
(`minio/minio`, `quay.io/minio/minio`) could no longer be pulled when this was
checked on 2026-11-06. Every image is pinned by digest and runs natively on
amd64 or arm64. The hermetic checks of the same script, with stand-in binaries,
are in `tests/test_backup_state.py` and run by default.

```bash
RUN_S3_BACKUP_TEST=1 pytest tests/test_backup_s3_minio.py -s
```

### Why staging, and why not the branch you are on

Production is never a default and has to be named. That is the property that
matters. Localhost was the wrong way to get it, though: someone opting in to live
tests rarely has a gateway and a Bee node running locally, so the useful case
needed configuration before it worked at all.

Deriving the target from the current git branch was considered and rejected. Being
on `main` locally would point these at production — the exact hazard this module
already had once. And the branch carries no useful signal: these tests exercise a
**deployed** gateway, and the branch in your working tree is by definition not
deployed, so matching it would test the environment you are about to deploy into
rather than the change you are making.

### Why three switches rather than one

`test_integration_gateway.py` used to default `GATEWAY_URL` to the **production**
gateway and skip only when that host was unreachable. Production is normally up, so
the mandatory pre-PR run fired real traffic at it every time (#233).

That caused 429 failures — the free tier allows three writes a minute, and the
built-in pacer does not fully absorb it when local timing shifts — which made the
one gate everything else depends on fail for reasons unrelated to the change.

It could also **spend money**. The `usable_stamp` fixture purchases a postage batch
when it cannot find a usable local one. That is real BZZ, on production, from a
routine local test run; it stayed harmless only because production happens to hold
usable stamps.

Reachability is not a gate. Whether production is up says nothing about whether this
run intended to touch it. And opting in to live tests is not the same decision as
opting in to spending, which is why the purchase has its own switch.

## Stamp ownership: test the lock AND the door

`tests/test_stamp_ownership.py` covers enforcement — untracked batches refused,
pool-owned batches refused to paid, free-tier and anonymous callers alike, and
the `STAMP_OWNERSHIP_ALLOW_UNTRACKED` escape hatch not reaching pool inventory.

`tests/test_stamp_pool.py::TestPoolInventoryIsRegisteredAsOwned` covers the other
half: that the pool actually registers what it buys, that a registration failure
does not lose a batch already paid for, and that sync adopts inventory bought
before the change.

Both halves are needed, and the second is the one easy to omit. Enforcement tests
construct registry state by hand, so they pass whether or not any code registers
anything. That asymmetry is how #312 stayed open: the check was fine, nothing
was claiming ownership of the pool's own batches, and every test agreed.
