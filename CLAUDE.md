# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

This is a FastAPI-based service that provides a simplified API layer for accessing Swarm (EthSwarm Bee) features. The application acts as an aggregator that connects to Swarm Bee nodes and exposes specific functionality through REST endpoints.

## Development Commands

### Setup and Installation
```bash
# Create and activate virtual environment
python3 -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies: the runtime set plus the test-only packages (#430).
# requirements.txt holds what the gateway runs; requirements-dev.txt holds
# pytest, pytest-asyncio and the other test-only packages, which the image
# does not ship.
pip install -r requirements.txt -r requirements-dev.txt
# CI installs the pinned sets instead (the image installs only requirements.lock);
# to reproduce CI exactly (Python 3.12):
#   pip install --no-deps --require-hashes -r requirements.lock -r requirements-dev.lock && pip check
# CI also builds the image on every PR, uncached, and checks it answers GET /
# (.github/workflows/image.yml, #486; see TEST_STRATEGY.md for the commands)
# After a dependency change, refresh an existing venv the same way: since #595
# the gateway imports httpx2, so a venv made before it fails with
# "No module named 'httpx2'" until you rerun the install (or rebuild it from the locks)

# Setup environment
cp .env.example .env
# Edit .env to configure SWARM_BEE_API_URL
```

### Running the Application
```bash
# Development server (with auto-reload)
python run.py

# Custom port (if 8000 is taken)
PORT=8001 python run.py

# HTTPS development (requires SSL certificates)
SSL_KEYFILE=./localhost+2-key.pem SSL_CERTFILE=./localhost+2.pem python run.py
```

### Testing
> `pytest tests/` is hermetic — no live gateway is contacted. The live modules
> (`test_integration_gateway.py`, `test_x402_live.py`) are opt-in via
> `RUN_LIVE_TESTS=1`, target **staging** unless `GATEWAY_URL` says otherwise,
> and will not purchase a postage batch without `ALLOW_LIVE_STAMP_PURCHASE=1`
> (or, for the paid x402 test only, `TEST_WALLET_PRIVATE_KEY`, which pays from that wallet).
> Before #233 they defaulted to **production** and skipped only when it was
> unreachable, so the mandatory pre-PR run sent real traffic there — and could buy
> a stamp with real BZZ. See TEST_STRATEGY.md.

```bash
# Run all tests
source venv/bin/activate && python -m pytest tests/ -v

# Run specific test file
python -m pytest tests/test_manifest_upload.py -v
```

## Architecture Overview

### Application Structure
- **FastAPI Application**: Main app defined in `app/main.py` with modular router inclusion
- **Configuration Management**: Centralized in `app/core/config.py` using Pydantic Settings with .env support
- **API Layer**: Organized under `app/api/` with separate endpoints and models
- **Service Layer**: External API integration handled in `app/services/`
- **Models**: Pydantic models for request/response validation in `app/api/models/`
- **Middleware**: Rate limiting in `app/middleware/rate_limit.py` (sliding window per-IP), request body limits in `app/middleware/body_limit.py` (size for every Content-Type, depth for JSON)
- **x402 Module**: Optional payment gateway in `app/x402/` (see x402 section below)

### Key Components

**Core Configuration (`app/core/config.py`)**:
- Uses `pydantic-settings` for environment variable management
- Validates SWARM_BEE_API_URL as proper URL format
- Cached settings object with `@lru_cache()` for performance

**Shared HTTP client (`app/services/http_client.py`)**:
- One `httpx2.AsyncClient` for Bee and Base RPC calls, created in the lifespan; call sites take it from `get_client()` for each request
- httpx2/httpcore2 is Pydantic's maintained fork of httpx/httpcore (#595). **Every** module in `app/` uses httpx2: the two libraries' exception classes are unrelated, so an `except httpx.HTTPError` would silently stop catching the shared client's errors (in `stamps._outcome_unknown`, a timeout after a paid purchase would read as "Bee answered"). `tests/test_httpx2_switch.py` fails on any `httpx`/`httpcore` import or name in `app/` (allow-list, empty today). The gateway's own facilitator client (`app/x402/facilitator_client.py`, #604) is on httpx2 too, and its errors are caught only as `Exception`. x402 1.0.0, now a test oracle only, keeps encode's httpx; `requirements.txt` therefore keeps `httpx`. `httpx2.alias_httpx()` is not used. In tests, `httpx` appears only where a test models x402's client, in the httpcore 1.0.9 reproduction, and in a user-agent case
- Outbound requests carry `User-Agent: python-httpx2/<version>`
- TLS: httpx2 does not use certifi. On Linux (the image) it verifies against OpenSSL's default CA file, the OS bundle from `ca-certificates` (`/etc/ssl/certs/ca-certificates.crt`); `truststore` (the OS store) only on macOS and Windows. `SSL_CERT_FILE`/`SSL_CERT_DIR` override it. `image.yml` checks the bundle and httpx2's loaded CAs inside the built image, offline. It also runs three offline handshakes there: a local TLS server with a fresh self-signed certificate must be refused by default httpx2, accepted by a client that trusts that certificate, and refused for another host name
- Its transport counts `PoolTimeout`s and in-flight requests, and replaces the client when the pool is stuck (#587, see Environment Configuration)
- `exc_text(e)` gives `Type: message`, or just the type when the message is empty (httpx2 timeouts), for error log lines. It leaves out text the server controls (#659): an `HTTPStatusError` gives `HTTPStatusError: HTTP <status>` (its `str()` holds the reason phrase and the full URL with its query, which can carry an RPC or price-feed key), and a `ProtocolError` or `DecodingError` gives only its type ("illegal status line: <server bytes>"), except httpcore2's fixed "Server disconnected" messages. Operators lose that detail: the URL and reason phrase of a status error, and h11's protocol diagnostics other than the two fixed messages. The failing call must now be read from the log message around it; for example, "Metrics background poll error: HTTPStatusError: HTTP 503" no longer names the call. Log a Bee or RPC error with `exc_text(e)`, not `{e}`. Tests: `tests/test_exc_text_server_text.py`
- The Gnosis chain client's web3 `HTTPProvider` is built on requests, not httpx2, and `exc_text()` shortens its errors the same way (#708): a requests `HTTPError` gives `HTTPError: HTTP <status>` (its `str()` is `<status> <reason> for url: <full URL>`, and the URL is `GNOSIS_RPC_URL`); every other requests error (`ConnectionError`, `ReadTimeout`, ...) gives only its type, since its `str()` quotes the URL's path and query; every web3 exception (`web3.exceptions.Web3Exception`) gives only its type, since many quote the node (`BadResponseFormat` holds its whole raw response, a `ContractLogicError` its revert reason, which is therefore no longer logged), except that a `Web3RPCError` adds its JSON-RPC code (`Web3RPCError: RPC error <code>`) without the node's message; local web3 messages such as `TimeExhausted`'s are dropped too; a `JSONDecodeError` gives `JSONDecodeError at line <n> column <n>`, because web3 re-raises one with the RPC's whole response body in it (this also changes the line for any other `JSONDecodeError`, which before ended in `: Expecting value: line 1 column 1 (char 0)`). Operators lose the connection error's cause (refused, DNS, TLS). The requests and web3 imports are guarded: `requirements.txt` allows web3 6, which has no `Web3RPCError`. The for-owner log lines and the `GnosisChainError` messages built from an RPC error use it. Tests: `tests/test_gnosis_rpc_log_secrets.py`
- Its transport is wrapped by the Bee call gate (`app/services/bee_gate.py`, #588), which caps Bee calls in flight; see Environment Configuration

**Swarm Integration (`app/services/swarm_api.py`)**:
- Handles HTTP requests to Swarm Bee API (`/batches` endpoint)
- Includes error handling for network issues and malformed responses
- Supports both direct list responses and `{"batches": [...]}` wrapper formats
- A 2xx `/batches` body that is not JSON, or not a list or `{"batches": [...]}`, is a failed read: `get_all_stamps` raises `BeeResponseError` (a `ValueError` subclass) and counts it in `gateway_bee_api_errors_total{endpoint="batches"}`. Before, it was read as "no batches" (a body that was not JSON raised a plain `JSONDecodeError`, uncounted). Every caller, through `get_all_stamps_processed` unless noted:
  - `GET /stamps/` and `GET /stamps/{id}`: 500 from their `except Exception`.
  - `GET /stamps/{id}/check` (`get_stamp_health_check`): 200 with `can_upload: false` and an `API_ERROR` error.
  - `PATCH /stamps/{id}/extend`: 500 "Invalid response from Swarm API" from its `except ValueError` (before: 404 `stamp_not_found`). With x402, its pricing (`app/x402/dependency.py`) fails first and `require_x402_payment` answers 503, as for any pricing failure. Mapping the 500 answers to 502 is tracked in #781.
  - `POST /data/` and `POST /data/manifest` with `validate_stamp` (`validate_stamp_for_upload`): 502 with the route's Bee-error detail, as for an HTTP error from Bee. A paid upload without `validate_stamp` checks only the one batch (`/stamps/{id}`) and does not read the listing.
  - `check_upload_failure_reason`, after a failed Bee upload on either route: returns `None`, so the route answers a plain 502. Before, it read the listing as empty and answered a misleading 400 `NOT_FOUND`.
  - Pool `sync_from_bee_node`: a failed sync; the pool pauses and nothing is dropped, deleted, rewritten or bought. Before, it dropped every held batch, deleted their ownership records, rewrote the state file and bought a full reserve again.
  - Pool `_update_stamp_ttls` (after a good sync, and from `_recheck_held`): logs a warning and removes nothing. Before, it removed every pool batch as no longer listed.
  - Pool `_purchase_stamp` (listing read after the batch is usable): logs a warning and adds the batch with the purchased TTL, as before. `_wait_for_stamp_usable`: logs a warning and polls again every 5 seconds until its 90-second timeout, after which the batch is held; before, an empty listing gave the same outcome without a warning.
  - Metrics poller (`get_all_stamps` directly): counts it once per `METRICS_BALANCE_POLL_SECONDS` and leaves `gateway_stamps_total` and `gateway_stamp_min_ttl_seconds` at their last values (before: both set to 0). These increments count toward the "Bee calls failing" alert like any other Bee error, since it sums every endpoint. Whether Bee ever answers 2xx with such a body, for example while starting, is not known (hypothesis; the pool's comments record a 503 during startup).
- `calculate_propagation_signals()`: Computes propagation timing for stamps purchased through this gateway

**Stamp Purchase Tracker (`app/services/stamp_tracker.py`)**:
- In-memory tracker for stamps purchased through this gateway
- Records purchase timestamps to calculate propagation timing signals
- Auto-prunes entries older than 10 minutes to prevent unbounded growth
- Functions: `record_purchase()`, `get_purchase_time()`, `clear_tracker()`

**Gnosis Chain Client (`app/services/gnosis_chain.py`)** — Flow B (#225/#227):
- The gateway's first on-chain WRITE capability: signs/sends ERC20 `approve` + PostageStamp `createBatch` on Gnosis so a batch can be owned by an arbitrary address (Bee's HTTP API always makes the node the owner). Returns the created `batchId` (`keccak256(abi.encode(signer, nonce))`).
- `GnosisChainClient.create_batch(owner, initial_balance_per_chunk, depth, ...)` is async (web3 is sync → runs in `asyncio.to_thread`). Skips `approve` when allowance already covers cost. Uses web3.py (already pulled in by x402; no new heavy dep). Build txs with an explicit nonce + EIP-1559 fees (never set `gasPrice` alongside maxFee).
- Config: `GNOSIS_RPC_URL`, `GNOSIS_PRIVATE_KEY` (SENSITIVE — env/secret, never logged), `GNOSIS_CHAIN_ID` (100 mainnet / 11155111 testnet), optional `POSTAGE_STAMP_CONTRACT_ADDRESS` / `BZZ_TOKEN_ADDRESS` (default per chain id). Drives `POST /api/v1/stamps/for-owner` (#228).
- `get_balances()` (15s cache) + `preflight(required_plur)` (#231) read the signer wallet's xBZZ + xDAI; preflight returns `is_critical` when xDAI is below `GNOSIS_XDAI_CRITICAL_THRESHOLD` (no gas) or xBZZ can't cover the batch — used to refuse `503` before spending, and to drive the `gateway_gnosis_signer_xbzz/xdai_balance` metrics gauges.

**Stamps API (`app/api/endpoints/stamps.py`)**:
- Provides `/api/v1/stamps/{stamp_id}` endpoint
- Fetches all stamps from Swarm and filters by ID
- Calculates expiration time: `current_time + batchTTL`
- Records purchase timestamps for propagation tracking on `POST /stamps/`
- Comprehensive error handling with appropriate HTTP status codes

**Data Models (`app/api/models/stamp.py`)**:
- `StampDetails` model with optional fields to handle missing data from upstream API
- Field aliases for API compatibility (`amount` aliased as `value`, etc.)
- Calculated `expectedExpiration` field in `YYYY-MM-DD-HH-MM` UTC format
- Calculated `utilizationPercent` field showing stamp usage as percentage (0-100%)
- Propagation timing fields: `secondsSincePurchase`, `estimatedReadyAt`, `propagationStatus`
- Access control field: `accessMode` (`"owned"`, `"shared"`, `"pool"`, or `null`)

### Environment Configuration

Required environment variables:
- `SWARM_BEE_API_URL`: URL to Swarm Bee node API (e.g., `https://api.gateway.ethswarm.org`)

Optional environment variables:
- `HOST`: Server host (default: `127.0.0.1`)
- `PORT`: Server port (default: `8000`)
- `RELOAD`: Enable auto-reload (default: `true`)
- `SSL_KEYFILE`/`SSL_CERTFILE`: For HTTPS development

Alpha notice and feedback contact (#685, #686):
- `TERMS_URL`: where the alpha notice (`ALPHA_NOTICE.md`) is published; shown on `/` as `terms_url`, linked from `/docs` and from the charged-but-not-delivered messages. By decision it stands in for full terms (default: empty, not shown)
- `SUPPORT_CONTACT`: feedback and problem-report contact, not a refund channel; shown on `/` as `support_contact` and named in those messages, which say "the gateway operator" when it is empty (default: empty). Messages never promise a refund; with both empty the unknown-outcome advice is byte-identical to before (the settle-refusal golden pins it). Both are written by deploy.yml from GitHub environment variables
- The `/docs` description (`build_api_description()` in `app/main.py`, #687) says real USDC on a mainnet `X402_NETWORK` and test USDC with no real value on a testnet (`is_testnet_network`)

Stamp propagation:
- `STAMP_PROPAGATION_SECONDS`: Expected propagation delay after purchase in seconds (default: `120`)

Security settings:
- `MAX_UPLOAD_SIZE_MB`: Maximum file upload size in megabytes (default: `10`)
- `MAX_JSON_BODY_BYTES`: Maximum request body size in bytes, for every Content-Type, not only JSON (#717); multipart uploads to the data upload routes and chunk uploads are exempt (default: `1048576` / 1 MB)
- `MAX_JSON_DEPTH`: Maximum JSON nesting depth of a JSON request body (default: `20`). Multipart uploads are not covered; a `sign=notary` document has its own limit, `NOTARY_MAX_JSON_DEPTH`
- `RATE_LIMIT_ENABLED`: Enable per-IP rate limiting (default: `true`)
- `RATE_LIMIT_PER_MINUTE`: Requests per minute per IP (default: `60`)
- `RATE_LIMIT_BURST`: Extra burst capacity above per-minute limit (default: `10`)
- Caller identity (`app/core/client_ip.py`, #333, #367, #697, #723): every per-caller limit (global rate limit including the #696 chunk path, x402 free tier, daily spend budget, pool per-address allowance, chunk free-tier bytes, top callers) keys on `get_client_ip` -> `client_key` (IPv6 grouped by /64). `TRUSTED_PROXY_HOPS` (default `1`, `0` = headers ignored) counts back from the right of `X-Forwarded-For`; multiple header lines are joined first. The header is read only when the direct TCP peer is in `TRUSTED_PROXY_CIDRS` (#723; comma-separated networks or addresses, default `127.0.0.0/8,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7` like Caddy's `private_ranges`; `*` = any peer or none, the behaviour before #723; IPv4-mapped peers are checked as IPv4; a peer that is not an address, such as the test client's `testclient`, or no peer at all is outside the list). From any other peer the header is ignored and the peer is the caller, and the first such request per peer is logged as a warning (peer only, never the header value; at most 256 peers, then one line saying no further peers will be logged). Strict parsing: an invalid entry, host bits set (`10.0.0.1/8`), `*` mixed with networks, an IPv4-mapped IPv6 network (`::ffff:10.0.0.0/104`, which could never match because mapped peers are checked as IPv4; the error names the IPv4 form), or an empty list while `TRUSTED_PROXY_HOPS` is above 0 fails at startup; with `0` the list is not used, but it is still validated, so an invalid value fails at startup. The default is meant to cover the hosted Docker setup whether its peer is loopback or the Docker bridge gateway; which it is has not been measured (hypothesis), and if it is outside the list every caller shares the proxy's bucket and the warning names the proxy's address. Tests that need the header read must use a peer in the list (for example `TestClient(app, client=("127.0.0.1", 50000))`) or set `*`. Set too low (fewer than the real proxies), it reads a proxy's own address and every caller behind that proxy shares one bucket; set too high, it reads an entry further left that the caller wrote, so the caller picks their own identity (a header with fewer entries than the setting falls back to the peer). The repo Caddyfile has no `trusted_proxies`, so Caddy replaces the header with one entry (its own peer): adding a front proxy or CDN needs `trusted_proxies <front range>` there as well as a higher `TRUSTED_PROXY_HOPS`, or every caller shares the front proxy's bucket. The chosen entry and every entry to its right must parse as an IP address, or the direct TCP peer is used (as for a chain shorter than the hop count), so `unknown`, garbage, `ip:port`, bracketed forms and IPv6 zone ids (`%...`, free text that would reach logs) never become keys; IPv4-mapped IPv6 shares the IPv4 key. `X-Real-IP` is not read. The peer is used verbatim. It is unforgeable only because uvicorn's own proxy-header handling is off (`--no-proxy-headers` in the Dockerfile CMD, `proxy_headers=False` in `run.py`, pinned by `tests/test_uvicorn_proxy_headers.py`): with it on, uvicorn replaces the client address with the `X-Forwarded-For` value, unchecked, before the app runs, whenever the peer is in `FORWARDED_ALLOW_IPS` (default 127.0.0.1 and ::1, widened through the environment), so even `TRUSTED_PROXY_HOPS=0` was bypassed. Any new uvicorn start command for the gateway needs the same flag. Side effect: uvicorn no longer takes the scheme from `X-Forwarded-Proto` either, so where the proxy connects over loopback the trailing-slash 307 redirects (`/api/v1/chunks`, `/api/v1/stamps`) point to `http://` instead of `https://` (measured in review; tracked in #721). The hosted Docker setup is believed unaffected, because uvicorn never trusted its non-loopback bridge peer (hypothesis, not measured on the hosts). The x402 resource URL is unaffected: `public_url()` reads `X-Forwarded-Proto` itself; `unknown` means no peer at all and is limited as one shared caller by every limiter (the x402 limiter used to skip it). The reverse proxy must set or append `X-Forwarded-For` with a bare address, as Caddy does. A caller who reaches the gateway directly from outside `TRUSTED_PROXY_CIDRS` and rotates valid addresses in `X-Forwarded-For` is keyed on their own peer (#723). Still not covered: a peer inside the list that is not the proxy, for example another host or container on the same private network, can still choose its key; narrow the list, or set `TRUSTED_PROXY_HOPS=0` on a directly exposed gateway. `public_url()` still honours `X-Forwarded-Proto` from any peer when `TRUSTED_PROXY_HOPS` is above 0.

Shared outbound HTTP client (`app/services/http_client.py`, #587):
- `BEE_HTTP_MAX_CONNECTIONS` (default `100`), `BEE_HTTP_MAX_KEEPALIVE_CONNECTIONS` (`20`), `BEE_HTTP_KEEPALIVE_EXPIRY_SECONDS` (`5.0`): pool limits; the defaults are httpx2's own.
- `BEE_HTTP_POOL_RECOVERY_THRESHOLD` (default `3`), `BEE_HTTP_POOL_STUCK_FRACTION` (`0.25`), `BEE_HTTP_POOL_RECOVERY_COOLDOWN_SECONDS` (`60`): self-recovery, kept as a backstop since the switch to httpx2 (#595), whose httpcore2 drops the connections behind the leak (pydantic/httpx2#983); #618 decides from a soak whether it goes. httpcore 1.0.9 keeps a pool slot for good when a request is cancelled (client disconnect, `asyncio.wait_for` timeout) right after the pool gave it a new connection; enough of them and every call fails with `PoolTimeout` until a restart (staging, 2026-11-03). The client is replaced when there were this many `PoolTimeout`s in a row, at least this fraction of `BEE_HTTP_MAX_CONNECTIONS` is stuck, and Bee answers `GET /health` on a new connection; if the pool cannot be read, the probe alone decides. One replacement at a time (lock and generation check), attempts at least the cooldown apart. The old client closes in the background once its in-flight requests finish (at most the longest Bee timeout plus 60 s). `tests/test_bee_pool_recovery.py` reproduces the leak on httpcore 1.0.9 (still installed for x402) and requires httpcore2 to stay healthy; its recovery tests inject connections httpcore2 keeps (connected, never idle, held by no request), so the timeouts and the pool snapshot are real. Its httpcore2 load test runs on httpcore2's own connect path, as the gateway does, and requires no stuck connection afterwards. With the test's shielded-connect recording backend instead, httpcore2 2.16.0 kept stuck `HTTP/1.1 NEW` connections after most five-second runs under anyio cancel scopes, up to 3 of the pool's 4 slots; on its own connect path none (2026-11-05). That the shielded connect opens the window is a hypothesis, investigated in #629. The gateway does run its endpoints under anyio cancel scopes through `BaseHTTPMiddleware` (`RateLimitMiddleware`, `AccessListMiddleware`, `BodyLimitMiddleware`, `X402Middleware`), so #618 must check `gateway_bee_http_pool_connections{state="stuck"}` over the soak before the recovery is removed.
- Proxies: the shared client is built with an explicit transport, so httpx2 does not apply `HTTP_PROXY`, `HTTPS_PROXY` or `ALL_PROXY` from the environment to it (before #587 it did). This is intended: Bee is on the compose network and must be reached directly. It applies to the Base RPC calls on the same client too, so a deployment that needs a proxy for Base RPC cannot set it through those variables. The recovery probe uses `trust_env=False` for the same path.

Flood resilience (#588):
- Bee call gate (`app/services/bee_gate.py`, `app/middleware/bee_gate.py`): `BEE_CALL_GATE_ENABLED` (default `true`; `false` = no gate, no rewrite, no pre-check), `BEE_MAX_CONCURRENT_CALLS`, `BEE_RESERVED_BACKGROUND_CALLS`, `BEE_MAX_CONCURRENT_TRANSFERS` (unset: 64%, 8% and 24% of `BEE_HTTP_MAX_CONNECTIONS`, so 64/8/24 of 100 and 26/3/10 of 40; the resulting cap must be below `BEE_HTTP_MAX_CONNECTIONS`, the reserve below the cap, transfers at most cap minus reserve, or startup fails), `BEE_CALL_SLOT_WAIT_SECONDS` (`2`), `BEE_BACKGROUND_SLOT_WAIT_SECONDS` (`30`), `BEE_BUSY_RETRY_AFTER_SECONDS` (`5`). Only calls to `SWARM_BEE_API_URL` are gated (not Base RPC). Slot classes: `background` (outside any request; may use every slot), `user` and `transfer` (a request's calls; together at most calls minus reserved; transfers = bzz/bytes/chunks also capped), `committed` (a request whose x402 payment settled, marked in `settle_payment`; same pool, long wait). A slot is held until the response body is closed. A refused call raises `BeeBusyError` (an `httpx2.TransportError`, not a `PoolTimeout`; not counted in `gateway_bee_api_errors_total`). The middleware turns the error response (status >= 400) of a request whose OWN call was refused into `503 BEE_BUSY` + `Retry-After` ("nothing was charged"), but never when that may be untrue or hide a payment answer: the request carries `X-PAYMENT`; a state-changing Bee call of the request (any method but GET/HEAD; `POST /tags` and `DELETE /tags/{uid}` do not count, they spend nothing: `NO_SPEND_PATHS`, #818) got a slot and was sent, whatever its outcome (`RequestGateState.change_sent`, set in `GatedTransport`); settlement was started (`mark_payment_attempted()` immediately before both facilitator settle calls, in `settle_payment` and `X402Middleware._finish_paid`) or completed; the response has `X-Payment-Status`, `X-PAYMENT-RESPONSE`, `X-Payment-Transaction` or `X-Payment-Mode: paid|failed`; or its body has a `PAYMENT_`/`PAYMENTS_`/`IDEMPOTENCY_`/`DELIVERY_`/`PURCHASE_` code or x402 fields. 2xx and the responses of other requests pass through. The 503 keeps the replaced response's `X-RateLimit-*` headers and drops its others. A `BeeBusyError` certainly did not reach Bee: `spend_certainly_did_not_happen` is true and `stamps._outcome_unknown` false, so a paid purchase refused after settlement goes to its refund path. Work a request starts but that runs outside it calls `bee_gate.enter_background()` (pool `/check` maintenance, `_async_replenish_one`, `recover_pool`); a paid purchase's own task stays `committed`. A paid route with an `X-PAYMENT` header is refused up front when no request slot is free. The sizes are a judgement, not measured.
- `/health` snapshot (`app/services/health_snapshot.py`): `HEALTH_SNAPSHOT_TTL_SECONDS` (`15`), `HEALTH_SNAPSHOT_REFRESH_TIMEOUT_SECONDS` (`20`), `HEALTH_SNAPSHOT_FIRST_WAIT_SECONDS` (`5`), `HEALTH_SNAPSHOT_MAX_TRUSTED_AGE_SECONDS` (`60`, never less than TTL + refresh timeout). Single-flight refresh run as background work, stale-while-revalidate, failed refresh retried no sooner than one TTL later. A snapshot is **too old to trust** (`health_snapshot.too_old`, #589) when its last refresh failed AND it is older than the max trusted age; an old snapshot with no failed refresh is not (refreshes are started by requests, so an idle gateway has one). `health_snapshot.peek(x402)` returns the snapshot without waiting or calling Bee, starting a refresh only when one exists and is stale (never the first one: startup and `/health` build that). `app.main.build_health_response(snapshot)` holds every `status` rule. Tests get a fresh snapshot per test (conftest).
- Top callers (`app/services/top_callers.py`): `TOP_CALLERS_ENABLED` (`true`), `TOP_CALLERS_WINDOW_SECONDS` (`60`), `TOP_CALLERS_N` (`5`), `TOP_CALLERS_MAX_TRACKED` (`10000`), `TOP_CALLERS_LOG_MIN_REQUESTS` (`300`), `TOP_CALLERS_HASH_KEY` (empty = random per process). Keyed blake2b tag of `get_client_key()`; metrics carry ranks only, the log line carries tags; no address in either.
- Alerts (warning, `monitoring/alerting/alert-rules.json`, tests in `tests/test_flood_alerts.py`): **Bee calls refused by the gate** (`sum by (environment, host) (increase(gateway_bee_call_rejections_total[5m])) > 25` for 10m: a single burst leaves the window before the hold ends) and **Health snapshot stale** (`max by (environment, host) (gateway_health_snapshot_age_seconds) > 120` for 5m; working refreshes stay under about 65 s). Runbook rows in docs/mainnet-runbook.md section 5.
- Replay: `tests/test_flood_resilience.py` (in-process, stub Bee), `scripts/flood_replay.py` + `python -m tests.tools.bee_stub` against a running gateway.

Monitoring:
- `METRICS_ENABLED`: Expose `/metrics` Prometheus endpoint (default: `true`)
- `METRICS_BALANCE_POLL_SECONDS`: Wallet balance polling interval (default: `60`)
- `GATEWAY_ENVIRONMENT`: Environment label for metrics (default: `development`)

Notary signing (optional):
- `NOTARY_ENABLED`: Enable notary signing feature (default: `false`)
- `NOTARY_PRIVATE_KEY`: Hex-encoded Ethereum private key for signing (64 characters, no 0x prefix). Generate with `python scripts/generate_notary_key.py`
- `NOTARY_MAX_JSON_DEPTH`: Deepest nesting of objects and arrays accepted in a `sign=notary` document (default: `64`; 1 to 1000, else startup fails). Checked on the bytes before parsing by `app/core/json_depth.py` (shared with the body-limit middleware), so a deeper document gets `400 JSON_TOO_DEEP` before payment instead of a `RecursionError` 500 (#695). A `RecursionError` while parsing or re-encoding the document is answered the same way, as a fallback. Note: eth_account's py_ecc raises the interpreter's recursion limit to 100000 at import, process-wide
  - Downloads (#707): the content-type sniff of `GET /data/{ref}` and `/data/{ref}/json` checks the same way before parsing; content nested deeper than `SNIFF_MAX_JSON_DEPTH = 1000` (a constant in `data.py`, not a setting), or that still raises `RecursionError`, is served as not JSON (`text/plain` for UTF-8) with 200, never 500. The C parser raised at about 9994 to 9998 levels, depending on how deep the call stack already is; the same on Linux and macOS

CORS (browser access):
- `CORS_ALLOWED_ORIGINS`: Allowed origins, `*` for all or comma-separated list (default: `*`)
- `CORS_ALLOW_CREDENTIALS`: Allow credentials in CORS requests (default: `false`)

### API Endpoints

#### Core Endpoints
- `GET /` (and `/health`): Health check. Same handler and body for both. The Bee node and wallet parts come from a snapshot refreshed at most every `HEALTH_SNAPSHOT_TTL_SECONDS` (#588), so a request makes no upstream call; `snapshot.age_seconds`, `snapshot.max_age_seconds` and advisory `snapshot.warnings` describe it. Always includes a `bee_node` section (from Bee `/topology` + `/status` + `/health` + `/addresses` + `/chainstate`, fetched concurrently, 15s cached): identity/build `overlay`, `version`, `api_version`, `bee_status`; connectivity `mode`, `connected_peers`, `population`, `depth`, `reachability`, `network_availability` (Available/Unavailable/Unknown — Bee sets this from outbound-dial results; Unavailable = OS network/host-unreachable on dials); reserve/radius `storage_radius`, `committed_depth`, `reserve_size`, `reserve_size_within_radius`, `pullsync_rate`, `batch_commitment`; chain sync `last_synced_block`, `chain_tip`, `chain_sync_lag_blocks`; plus `warming_up`, `healthy`, `warnings`. Any endpoint that fails yields `null` for its fields rather than losing the whole section. `bee_node.api_reachable` (#589) is false when none of Bee's `/health`, `/addresses`, `/topology`, `/status` answered (a node still starting up answers the first two, so it is reachable). Overall `status` → `degraded` (never `critical`: the SDK's `health()` is false only on `critical`, and #108 kept Bee connectivity out of it) when the Bee API cannot be reached (`api_reachable` false), when the node summary could not be built (`bee_node` is then `{healthy: false, api_reachable: false, warnings}`, never left out: external probes read `bee_node.healthy`), when there is no snapshot yet, when the snapshot is too old to trust (#589; `bee_node` then keeps the last values but reports `healthy: false`, `api_reachable: null` and a 'Bee node state unknown' warning, so external probes of `bee_node.healthy` (#586) do not see a stale true; the snapshot itself is not changed), or when `network_availability` is `Unavailable` (node can't reach the storer network → uploads may 201 without propagating) — advisory warnings (low peer count `< LOW_PEER_WARN_THRESHOLD`, chain lag `> CHAIN_LAG_WARN_BLOCKS`, non-ok Bee status) never flip `healthy` or `status`. A `state` section is always included: `state.warnings` lists fixed-text warnings about gateway state files (today only ownership registry saves that are refused or fail, #558); they are advisory and never change `status`. x402 wallet section added when `X402_ENABLED`; `can_accept` is false when the xBZZ or xDAI balance could not be read (#589; a low balance that was read, or an unreadable chequebook, is a warning only), and `status` is then `degraded`. Its `warnings` name a failed Bee wallet or chequebook fetch by HTTP status or exception class only ("Failed to fetch xBZZ balance from the Bee node (HTTP 503); see the gateway log for details."), never the exception text, which for an httpx2 error contains the internal Bee API URL; the full text is logged (#549). Stamp purchase and extend errors follow the same rule: a Bee 4xx with an empty body is reported as `HTTP <status>`, and Bee's own message goes through `public_bee_text` in `app/services/bee_errors.py`: scrubbed by `without_addresses` at a 2 KB cap, cut to 200 characters without a partial word (adding "…"), and then passed through a **fail-closed safety gate**. The gate is the guarantee: with the placeholders removed, the text must contain no non-ASCII or control character (so multi-line text is hidden), no `:` that is not followed by a space or the end, no `//` or `::`, no `@`, `%`, `\` or `?` before a non-space character, no two colon-separated hex groups, no four digit groups with any of ` ,._/-` between them (`10 0 0 1`, `ip_10_0_0_1`, `10/0/0/1`), no integer of 7+ digits, `0x` hex of 6+ or 8+ hex characters mixing digits and letters, no Go form `lookup X:`, `lookup X on`, `address X:` or `dial tcp X:` with a real name, no dotted token other than a version of at most three digit groups, and no configured secret in any letter case. Otherwise (and when no safe cut point exists) nothing of Bee's text is shown: the stamp endpoints answer `Bee rejected the stamp purchase|extension: HTTP <status>`, and `/pool/status` leaves out the "Bee said" part. So timestamps, `key:number` fields, Go source positions, dotted words and public links in Bee's text are hidden on purpose; Bee's fixed messages carry no addresses: every literal, constant and `errors.New` message in Bee's `pkg/api`, the mapStructure parameter texts and the HTTP status texts pass unchanged (`tests/fixtures/bee_api_messages.txt`, regenerated by `tests/fixtures/extract_bee_api_messages.py`; e.g. `out of funds`, `syncing in progress`), as do user agents (`bee/2.8.1`). Handlers that pass a Go error through have dynamic text and are not on the stamp or pool paths. The scrubber exists for text from proxies and intermediaries. The scrubber keeps messages readable: `without_addresses` replaces, as `<secret>`, secrets of the configured URLs wherever they appear, in any letter case: passwords of 8+ characters, and path segments, query values and username-only keys holding a run of 8+ letters and digits that mixes two of lowercase, uppercase and digits (so `facilitator`, `Transaction`, `mainnet-v2` and one-case keys such as `abcdefghijklmnop` are not collected). It also replaces URLs; libp2p multiaddr addresses, names and ports (the peer id stays); `user:pass@` credentials (up to 256/1024 characters; a key name before them such as `token=` stays); validated IPv4 (four 1-3 digit groups, each at most 255) and IPv6 addresses (bare ones need 3+ groups, or groups on both sides of `::` with 4+ hex digits), with any port, path, query or fragment, even glued to letters, `_` or non-ASCII text; the name after `lookup` when it is dotted, configured, or followed by ` on `; the names in Go's x509 `certificate is valid for ..., not ...` and `wanted to match ...`, taken whole; dotted `host:port`, and dotted names with a letters-only last label followed by a path, query or fragment, except a path ending in a Go source position (`.../api.go:42`) and public code and docs hosts (github.com, gitlab.com, golang.org, go.dev, ethswarm.org and their subdomains) unless configured; names ending in `.internal` or `.svc`, or with two or more labels before `.local`, `.lan` or `.home`; and the hosts of the gateway's own URL settings (`SWARM_BEE_API_URL`, `GNOSIS_RPC_URL`, `BASE_RPC_URL`, `X402_FACILITATOR_URL`, `X402_BZZ_PRICE_FEED_URL`; a value without a scheme counts too, a blank one is ignored), matched as whole words in any case: a dotted one anywhere, a dotless one (a compose service name such as `bee`, already public in `docker-compose.yml`) only with a `:port`, a `/path` not starting with a digit, a `?query`, after `user:pass@` or `lookup`, or in a multiaddr, and never right after `/`, so "Bee node not ready", the user agent `bee/2.8.1` and `github.com/ethersphere/bee/v2` stay. A host is found after `<`, `@` or `/` too. Percent-encoded text is decoded (printable ASCII, twice at most) and shown decoded when that reveals anything to replace, keeping what the first pass caught; standalone RFC 3339 timestamps are kept by the scrubber. Kept by design: unconfigured dotless hosts (`nethermind:8545`, `localhost:8545`; Bee's own RPC endpoint is a Bee setting, not a gateway one), bare dotted names with no port or path, short IPv6 forms such as `::1` and `2001:db8::`, and `key:number` fields such as `timeout:30`. Known scrubber limits, each refused by the gate: text past the 2 KB pre-cut (the `lookup X…` left at the cut), an address glued to a percent-encoded non-ASCII byte, and an internal host inside a public code or docs link. Not hidden by either: a bare single-label host name nobody configured, with no port or path and outside Go's `lookup X:`, `lookup X on`, `address X: missing port` and `dial tcp X: unknown port` forms (`dial nethermind failed`), which cannot be told from a word; and inet_aton short IPv4 forms such as `10.0.1` or `127.1`, which cannot be told from versions. The gate's patterns run on at most 2 KB and are linear. A timestamp inside a URL or path is scrubbed with it. The module docstring has the full ordered rule list.

#### Stamp Management
- `POST /api/v1/stamps/`: Purchase new postage stamps (records purchase time for propagation tracking). **Bounded** by `X402_MAX_STAMP_BZZ` per request and `STAMP_DAILY_BZZ_PER_CALLER` per caller per day — see below. Labels are sent to Bee as the `?label=` query parameter (a JSON body was ignored by Bee, so labels used to be dropped). Caller labels: at most 100 characters, no Unicode control or format characters (Cc/Cf) (checked before payment), not `recovered`, not starting with `paid-`/`pool-`/`synced-`; `""` means none. **Slow or lost Bee response after payment (#400):** a paid purchase sends Bee a label unique to it: the caller's plus `-<12 hex>`, else `paid-<12 hex>`. Bee's `POST /stamps` runs as its own task with `STAMP_PURCHASE_BEE_TIMEOUT_SECONDS` (900) and is never cut off by the gateway: Bee only attaches the label after the receipt, on the request's context, so closing the connection early leaves a `recovered` batch that cannot be attributed. The request waits for it up to `SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS` (120; also the free tier's Bee timeout), then answers `202 PURCHASE_PENDING`, and the background half awaits the same task and registers Bee's batchID. Only if that request itself ends without an answer (a transport error, or a 502/504 from a proxy), `find_purchased_batch` polls Bee's `/stamps` for up to `STAMP_PURCHASE_LOOKUP_SECONDS` (30) for exactly one batch with that unique label, depth and amount, created at or after the chain block noted before the purchase, and not registered to anyone; a failed poll counts as "not found yet". Bee's `recovered` batches are deliberately **not** matched by depth and amount (nothing ties one to this purchase rather than a concurrent one); those go to the refund path. **Exception, Bee 2.8.4+ 504 (#815):** Bee waits at most 120 s for the receipt, then answers `504 {code, message, txHash}`, and a batch mined later is stored as `recovered`. `batch_id_from_receipt_timeout` reads `GET /transactions/{txHash}` (the calldata Bee sent), accepts it only if it is a `createBatch` with this purchase's amount and depth (the hash can also be Bee's `expireLimited`), and derives the exact batch ID `keccak256(abi.encode(_owner, _nonce))` (Bee sends from the wallet it passes as `_owner`; the nonce is random per purchase, and a resend keeps the calldata). `find_purchased_batch(batch_id=...)` then also matches that one ID whatever its label, with the same depth, amount, start-block and not-registered conditions. In both halves; the request half hands the ID to the background half, and the `purchase_pending` audit event records `bee_transaction` and `expected_batch_id`. No usable txHash (no or malformed body, a proxy's 504, Bee 2.8.1, approval timeout), or the transaction unreadable or not this createBatch → label-only lookup as before. Not found → refund path, and the `payment_failed` reason names the Bee transaction and the expected batch, which may still appear later. Top-ups (`PATCH /stamps/topup`) get the same 504 but are not covered: the batch ID is already known, and the outcome is the same as a gateway timeout was with Bee 2.8.1. Found → registered to the payer with `register_stamp(only_if_unowned=True)`, normal 201. Not found → `202`, and the background half keeps looking for `STAMP_PURCHASE_BACKGROUND_LOOKUP_SECONDS` (900). Every 202 writes a `purchase_pending` audit event (tx, label, depth, amount, start block, payer); background tasks and Bee requests are held in `_PENDING_TASKS`, and on shutdown `drain_pending_purchases` waits `SHUTDOWN_PENDING_PURCHASE_GRACE_SECONDS` (25; uvicorn `--timeout-graceful-shutdown 10`, compose `stop_grace_period: 40s`) before cancelling them, a purchase still at Bee being recorded as "in flight at shutdown". At most `STAMP_MAX_CONCURRENT_PAID_PURCHASES` (10) paid purchases wait on Bee at once, checked before settlement (`503 PURCHASE_CAPACITY`, not charged), which also keeps them from exhausting the shared Bee client's 100-connection pool. `resolve()` also finalises a `settled` key whose request ended before storing the 202 (client disconnect), so a retry gets the late 201. Delivered late → registered, `payment_delivered` (`late: true`), stored Idempotency-Key result replaced with the 201. Otherwise (refused by Bee, not found, found but already registered, an error of its own, or cancelled at shutdown; the reason says which) → `payment_failed` `delivery_after_settlement` and the stored key result becomes `500 DELIVERY_FAILED_AFTER_PAYMENT`. `register_stamp` logs an ERROR whenever a batch changes hands between non-pool owners. Ownership is registered as soon as the batch id is known; bookkeeping after it (spend budget, purchase time, metrics) cannot fail the response.
- `GET /api/v1/stamps/`: List stamps (default: local only). Supports `?global=true` for all stamps, `?wallet=0x...` for wallet-filtered view (x402)
- `GET /api/v1/stamps/{stamp_id}`: Retrieve specific stamp batch details including propagation timing
- `GET /api/v1/stamps/{stamp_id}/check`: Check stamp health for uploads (errors, warnings, can_upload status, propagation status)
  - Full vs. not usable (#819): `get_all_stamps_processed` marks a full batch `usable=false` (`unusableReason: "full"`), while Bee keeps it `usable: true`; Bee lists `usable: false` only while a batch is under 10 blocks old (`IssuerUsable`, Bee v2.8.5 `pkg/postage/service.go`). So `/check` and `validate_stamp_for_upload` report a full batch as `FULL` only (checked before `NOT_USABLE`), and still report `NOT_USABLE` for the other derived causes (expiring soon, invalid depth, unreadable). `check_upload_failure_reason` (after a failed Bee upload, both routes) checks `FULL` first and reports `NOT_USABLE` only when `bee_reports_not_usable` (`usable` false and no `unusableReason`); a batch with a derived cause, or Bee's `usable: false` plus a derived cause, falls through (plain 502, or `NEARLY_FULL` at 95%+).
- `PATCH /api/v1/stamps/{stamp_id}/extend`: Extend existing stamps with additional funds. Subject to the same two bounds. Payment-gated like a purchase (`("PATCH", "/api/v1/stamps/")` is in `PROTECTED_ENDPOINTS`) and priced from the parsed request and the batch's own depth. Only the batch's owner may extend it (same `check_access` rule as uploads: payer-owned needs that payer, `shared` is open, pool inventory and untracked batches are refused), and a legacy `amount` below 24 hours' worth is refused with `EXTENSION_TOO_SMALL` (#350). The `stamp_id` is case-insensitive: the handler lowercases it first, and the price quote matches the batch case-insensitively, so the quote uses the same depth as the top-up (#542). A batch the Bee node does not list gets the route's own 404 from the x402 dependency, raised by `_calculate_price_for_request` from the same `get_all_stamps_processed()` lookup that finds the depth (no extra Bee call; that listing is not cached), so it comes after the #427 validation 422 and before any 402 offer, payment verification or free-tier count (#572). `stamp_not_found()` in `stamps.py` builds that 404 for both places. If Bee cannot be reached for the lookup, the dependency answers 503 "Failed to calculate price" as for any pricing failure, never 404, again before any offer, verification or free-tier count. A paid extension tops up exactly the amount its price was computed for (`x402_priced_extension`, as #361 for purchases), so a chain-price rise between pricing and the top-up cannot spend more than was paid; if the batch or depth no longer matches the handler's lookup, the amount is recalculated as before.
- `POST /api/v1/stamps/for-owner` (Flow B #228/#230): create a postage batch owned by an arbitrary address via `GnosisChainClient.create_batch` (PostageStamp.createBatch on Gnosis), so the owner can sign its own stamps off-node. Body: `owner` (0x, never assumed = payer), `size`/`depth`, `duration_hours`, `immutable`. Returns `batchID` (64-hex, no 0x) + `txHash` + propagation info; records the batch in the ownership registry (`source="created_for_owner"`, informational — on-chain ownership is source of truth). **Spends the gateway's Gnosis funds**, so: OFF by default (`STAMP_PURCHASE_FOR_OTHERS_ENABLED`, router 404s when off); owner **allow-list** (`STAMP_FOR_OTHERS_REQUIRE_WHITELIST` + `_OWNER_WHITELIST`); hard caps `STAMP_FOR_OTHERS_MAX_DEPTH` / `_MAX_BZZ` / `_MAX_DURATION_HOURS` — ALL enforced before any on-chain spend. Plus a signer-wallet **preflight** (#231): refuses `503 SIGNER_INSUFFICIENT_FUNDS` if the gateway can't fund the batch (gas/xBZZ), checked after the caps and before createBatch. **x402 (#229):** mounted WITH the x402 dependency, so when `X402_ENABLED` the caller pays via the `/stamps/` protected prefix (priced from the actual depth/duration by reading the body in `_calculate_price_for_request`); free-tier creation is OFF by default (`STAMP_FOR_OTHERS_FREE_TIER_ENABLED`, else `402 FREE_TIER_DISABLED`). Payer (x402) ≠ owner (`body.owner`). Emits `gateway_for_owner_batches_total{status}` + `_bzz_spent_total` and audits each creation. **Concurrency (#368):** `GnosisChainClient` holds a `threading.Lock` (create_batch runs in `asyncio.to_thread`) from the nonce read through the createBatch receipt, acquired with a 30 s timeout (`SIGNER_LOCK_TIMEOUT_SECONDS`). Inside it, if the signer's `pending` nonce is above `latest` (an earlier tx unconfirmed), it refuses before sending anything. Both refusals raise `SignerBusy` (a `GnosisChainError`: no BZZ spent). **Before settlement (#692)** the endpoint runs the same two checks read-only via `check_signer_available()` (lock `locked()`, then the shared `_refuse_if_unconfirmed` nonce read in `asyncio.to_thread`, bounded by `SIGNER_CHECK_TIMEOUT_SECONDS` = 10): busy → **503 `SIGNER_BUSY`** + `Retry-After`, unreadable → **503 `SIGNER_STATE_UNAVAILABLE`** + `Retry-After`; nothing settled, hold released. If `SignerBusy` or `GnosisChainError` is still raised by createBatch **after** a settlement (a race, or a failed/reverted tx), the answer is the pool's paid non-delivery: **500 `DELIVERY_FAILED_AFTER_PAYMENT`** under `detail` with `transaction` and `x402_status: settled_not_delivered`, counted as `for_owner_batches_total{status="settled_not_delivered"}`; the middleware adds the `payment_failed` audit (stage `delivery_after_settlement`), `x402_settlements_total{result="settled_not_delivered"}` and `X-Payment-Status`, and the Idempotency-Key entry stays settled (a retry gets 409 `IDEMPOTENCY_KEY_SETTLED_PENDING`, not charged). Unpaid, they stay 503 `SIGNER_BUSY` / 502 `CREATE_BATCH_FAILED`. The spend hold is released wherever no BZZ was spent (pre-check refusals, a failed `settle_payment`, `SignerBusy`, `GnosisChainError`); only the pending path (a createBatch whose receipt wait failed) keeps it. Receipt waiting is bounded at 120 s total for approve + createBatch (`RECEIPT_TIMEOUT_SECONDS`), inside the 300 s x402 authorization and Caddy's 300 s `read_timeout`. It keeps a standing allowance of `APPROVE_BUFFER_BATCHES` (10) × the per-batch cap, topped up below half (logged with tx hash), instead of approving the exact cost. createBatch gas limit = max(estimate × 1.3, 1,000,000), capped at 3M and never below the estimate (`CREATE_BATCH_GAS_MARGIN` / `_FLOOR` / `_CAP`). The tree insert costs more when the batch lands in a later block than the estimate assumed. On bee-factory the bare estimate ran out of gas about every second batch, using up to ~2× the estimate, so margins alone (1.3×, 2×) were not enough. Any error while waiting for the createBatch receipt (a timeout, or an RPC error while polling) raises `TransactionPending` (deliberately not a `GnosisChainError`) and the endpoint answers **202** with `txHash`, `confirmed: false` and a "may still mine" message; being 2xx, the x402 payment settles (fail closed). A pending batch is registered like a created one; if it never mines, the record stays (no cleanup is wired). Any error while waiting for the approve receipt (a timeout, or an RPC error while polling) is a plain `GnosisChainError` (502): createBatch is not sent and the hold is released. See `docs/buy-batch-for-owner-guide.md`.

**Stamp list query parameters**:
- `global` (bool): If true, return all stamps including non-local (old behavior)
- `wallet` (string): Filter to stamps accessible by this wallet address (requires x402 enabled). Case-insensitive (#491): canonicalised with `normalize_address`, as the ownership registry stores owners, so a checksummed, uppercase or unprefixed address finds its own stamps. Where the filter applies (x402 enabled, `global` not true), an invalid address is `422` instead of an empty list; where it is ignored it is not checked. Validated before the handler's `try`, whose `except Exception` would make it a 500.
- `exclusive` (bool): When used with `wallet`, return only stamps purchased by this wallet (excludes shared/free and untracked)

**Propagation timing fields** (included in all stamp responses):
- `secondsSincePurchase`: Seconds elapsed since purchase through this gateway (null for external stamps)
- `estimatedReadyAt`: ISO 8601 timestamp when stamp should be usable (null for external stamps)
- `propagationStatus`: `"ready"` / `"propagating"` / `"unknown"` (null if undetermined)

**Spending limits on the stamp endpoints** (`app/services/spend_budget.py`, #102):
Both `POST /stamps/` and `PATCH /stamps/{id}/extend` spend the gateway's BZZ for whoever asks, and neither had a bound — the pool got a daily allowance and these did not, which made them the cheaper way to spend the operator's money. Measured on staging, an anonymous free-tier request reached the point of the gateway costing a **243,074 BZZ** batch and was refused only because the wallet could not cover it: the balance was the limit.

Two bounds now apply, answering different questions:

- `X402_MAX_STAMP_BZZ` (default 5.0, zero disables) caps a **single request**, so no one call takes a large share of the wallet however it is shaped. This setting existed from the start and was referenced nowhere — a cap that appears in configuration and enforces nothing, which is worse than an absent one because it reads as protection during review.
- `STAMP_DAILY_BZZ_PER_CALLER` (default 0.5, `-1` disables) caps a **caller over a day**, so the first bound cannot simply be applied repeatedly.

The budget counts **BZZ, not batches**, unlike the pool allowance. The pool hands out fixed inventory so counting batches per size bounds the spend; these endpoints take a depth and a duration and cost `amount × 2^depth`, so a count would let a caller stay inside its allowance and still spend arbitrarily by asking for bigger batches.

The key is the **client IP**, not `Origin`. The callers here are CLIs, SDKs and the MCP plugin, which send no `Origin` at all and would collapse into one shared bucket. An IP is not an identity — shared behind NAT, cheap to change — and this is the same bargain `bandwidth_free_tier.py` already makes. It bounds casual and accidental spending, which is what actually happened twice, without pretending to prevent deliberate spending.

Both limits are enforced **before** the wallet balance check, so the refusal does not depend on how much money happens to be left. Charged only after the money is actually spent, so a purchase Bee refuses costs the caller nothing. A settled x402 payment bypasses the daily budget but **not** the per-request ceiling — the gateway fronts the BZZ either way — and the bypass is withheld on a test network for the same reason as the pool's.

`PLUR_PER_BZZ` and `plur_to_bzz` now live once, in `app/services/swarm_api.py`, and everything else imports them. There were five copies of the constant and two of the function — `app/x402/pricing.py`, `app/x402/preflight.py`, `app/services/gnosis_chain.py`, `app/api/endpoints/stamps_for_owner.py` and `swarm_api` itself. They all agreed, but nothing made them agree, and one drifting would have produced wrong money arithmetic in one place and not the others. The x402 modules re-export both, so existing imports and tests are unaffected.

**Stamp ownership enforcement** (`app/services/stamp_ownership.py`, when `X402_ENABLED`):
Every batch a caller can obtain is registered to them — pool acquire, direct purchase, and for-owner all call `register_stamp`. Batches the pool buys for its own inventory are registered as `POOL_OWNER` (`"pool"`) at purchase and on sync, and `check_access` **refuses** them: a caller receives one by acquiring it, which re-registers it to them. A batch absent from the registry is also refused; `STAMP_OWNERSHIP_ALLOW_UNTRACKED=true` restores the old permissive default and exists solely to recover from a lost registry file. Before #312 the pool's inventory was untracked and the untracked default was *allow*, so anyone could store data on batches the gateway had paid for — one production batch reached 50% utilisation without ever being acquired.

**Pool sync and ownership (#477).** `sync_from_bee_node` is the only path that puts a batch back into the pool from the state file (startup and every periodic check both go through `check_and_replenish`). Before importing, it reads the batch's ownership record. A batch registered to any owner other than `"pool"` (a wallet address or `"shared"`) is not imported, is dropped from the pool state, and is logged at ERROR. If such a batch is already in the in-memory pool, it is removed, unless it is `RESERVED` for an acquire in progress. Unregistered batches (pre-#312 inventory) and `"pool"` batches import as before. If reading the record raises, the batch is not imported on that sync, is logged at ERROR, and stays in state for the next sync. This matters because `_save_state` swallows write errors: when the save after a release fails, the state file still lists the sold batch, and sync used to put it back up for sale. Not covered: if the ownership save also failed and the process restarted, the registry still says `"pool"` and the batch is re-imported. **Held, not yet usable:** a batch the pool bought but cannot sell yet is held with `PoolStamp.usable=False`: it counts toward the reserve target (`_HELD`) but is never selected, reserved, released or counted as available; `get_status`/`/pool/status` report it in `pending_stamps` by depth (gauge `gateway_stamp_pool_pending{size}`), and each TTL check that holds one logs "Holding N pool batch(es) until Bee lists them usable". Sync and `_update_stamp_ttls` hold a batch in two cases. (a) Bee lists it with `usable=false`, TTL > 0 and no `unusableReason`: held as long as Bee lists it so. (b) Bee does not list it yet (Bee lists a batch only after its chain listener processes BatchCreated, some blocks behind the tip): `add_stamp_to_pool(usable=False)` records it as pending in `<state>_pending.json` (purchase time from when Bee returned the id, depth, amount, TTL, label), so this survives a restart; it is held for `STAMP_POOL_UNLISTED_GRACE_SECONDS` (900, > 0) after the purchase, then removed from the pool, the state file and the ownership registry. Sync also evaluates pending ids the state file lacks, and writes the state file whenever what it would write differs from what the file lists, so a batch held only from the pending record is in the file before its pending entry is cleared (else a second restart stranded it). A pending entry is cleared once Bee lists the batch and the state file is known to list it (a save just succeeded, or the file already matched the pool), or when the batch leaves the pool; clearing it before that let a failed state write followed by a restart strand the batch. A failed state write sets `_state_dirty`, so the next sync writes it again (no pause: only an unreadable file pauses, #547). A missing pending file loses only the grace period; an unparseable one is copied once to `.corrupt-<ts>` (`keep_corrupt_copy`, #440) and treated as empty, logged as such at ERROR; a malformed entry is dropped with an ERROR; a timestamp without a time zone is read as UTC, and one in the future is clamped to now, so the hold stays bounded by the grace period. Any other batch Bee does not list is removed as before. `_update_stamp_ttls` skips batches added while its listing was being fetched (the listing predates them). While any batch is held, the background loop re-runs `_update_stamp_ttls` (`_recheck_held`) every `STAMP_POOL_HELD_RECHECK_SECONDS` (30, > 0) between full checks, so the batch is offered soon after Bee lists it usable; the loop wakes every `STAMP_POOL_HELD_RECHECK_SECONDS`; while the same batches stay held the time between re-checks doubles up to `STAMP_POOL_CHECK_INTERVAL_SECONDS`, a newly held batch resets it (re-checked at the next wake), a re-check that returned early does not count, and with nothing held it makes no extra Bee calls. The re-check has its own flag (`_rechecking`): it is skipped while a full run is in progress or before a sync has read Bee, and a full run (including a signed `POST /pool/check`) that arrives during a re-check waits for it, at most `_RECHECK_WAIT_SECONDS` (60), then runs; it is never skipped because of a re-check. A batch held longer than the grace period (one Bee keeps listing as not usable) is logged at WARNING at most once an hour. Before this, both dropped such batches as expired or gone, so a paid batch left the pool and state file while its ownership record still said `"pool"`. `_purchase_stamp` always adds a batch Bee accepted: usable when the wait saw it usable (even if the follow-up listing misses it), held otherwise, including when the purchase is cancelled after Bee returned the id.

Owner addresses are canonical (lowercase, `0x`-prefixed, validated) on `register_stamp`, on every `check_access` comparison, and at load, where mixed-case records written before #384 are normalised; an owner that is not `"shared"`, `"pool"` or a valid address makes the registry unreadable. **Batch ids are keyed in lowercase (#558):** every `StampOwnershipManager` method that takes a batch id (`register_stamp`, `check_access`, `get_stamp_info`, `remove_stamp`, `cleanup_expired`) lowercases it, so a caller that forgets to lowercase cannot miss a record. At load, mixed-case keys from older files are lowercased and the file is rewritten through the normal atomic save, only when something changed. Before the first save after a migration, the original is copied atomically (temp file, fsync, rename) to `<file>.pre-558-<UTC timestamp>`. An identical existing copy is reused; a name already taken gets a `-N` suffix. Merged spellings' `mode`, `acquired_at` and `source` survive only there. While that copy fails, **no** save writes the file: not the migration's, and not a later `register_stamp`/`remove_stamp`/`cleanup_expired`. Each refused save logs an ERROR and keeps the change in memory only, as a failed write already does. While saves are refused, `/health` shows a fixed advisory warning in `state.warnings` (no path, no exception text) that does not change `status`, because a restart would lose the in-memory changes; that warning clears when the copy succeeds. A failed write of the registry file (after a successful copy, or at any other time) shows a second fixed warning, which clears on the next successful write, so `state.warnings` is empty only once a save has succeeded as a whole (`StampOwnershipManager.health_warnings()`, recovery in `docs/mainnet-runbook.md` §4). Each later save retries the copy first. A failed copy never leaves a partial `.pre-558-` file. The original stays intact, and the next start migrates it again. Keys that differ only in case are grouped first and decided on the set of distinct owners, so file order never matters: one owner → merged, keeping the record already under the lowercase key (else the first spelling in sorted order); exactly one wallet plus `"shared"` and/or `"pool"` → the wallet wins (WARNING naming every exact spelling and every owner), since `"shared"` would open the batch to everyone and `"pool"` would let it be resold; anything else (two or more wallets, or `"shared"` and `"pool"` with no wallet) → the registry is unreadable and startup stops, so no owner is guessed; the error names every spelling exactly and every owner, and is also logged at ERROR. To recover, keep the real owner's record and delete the other keys. To find the real owner, search the x402 audit log (`X402_AUDIT_LOG_PATH`, JSON lines) for the batch id in any case. A `payment_delivered` event has the payer in `wallet_address`, and `data.path` and `data.resource` (`batchID` or `batch_id`) say what was paid for. With `data.path` `/api/v1/stamps/` (also the late delivery of a pending purchase) or `/api/v1/pool/acquire`, the payer is the owner. With `/api/v1/stamps/for-owner` it names the payer, not the owner. Those batches carry `source: "created_for_owner"` in the registry, and the on-chain batch owner decides (their `stamp_purchased` event also names the payer, or the owner only when there was no payer). A `PATCH .../extend` event names whoever paid for the top-up, not the owner. Free-tier and pre-x402 batches leave no wallet record, and `stamp_tracker` keeps only purchase times in memory. **Owner proof** (#384): the upload routes (`POST /data/`, `/data/manifest`) accept the owner on the free tier without a payment, by headers `X-Owner-Timestamp` + `X-Owner-Signature` = EIP-191 signature over `swarm-connect-owner-upload:<stamp_id lowercase>:<ts>` (`verify_owner_proof` in `app/services/signed_auth.py`, window `DEBUG_SIG_MAX_AGE_SECONDS`). Each proof is single-use (in-memory used set, sound for the single uvicorn process; proofs signed before process start are refused, since a restart empties the set) and bound to one batch. It is reserved when it grants access (a concurrent request with the same proof gets 401 "in use"), confirmed when Bee returns a reference, and released when the request fails before Bee could have stored anything (#470): a later validation, settlement, a Bee connect error or a Bee 4xx. A timeout, 5xx or cancellation during the Bee call keeps it spent (fail closed); `_upload_to_bee` in `data.py` decides, and a `finally` in each upload handler releases an unsettled reservation. Entries expire with the proof's timestamp window, so an abandoned reservation cannot stay stuck. Both routes lowercase `stamp_id` on entry (#473), since the registry is keyed in lowercase and the query accepts either case. It is a bearer credential for one upload (not bound to the content). The proof is only checked when the x402 payer alone does not grant access. The x402 dependency refuses (402) a verified payment whose payer is not a valid address, before the handler runs, since that payer would become an owner. **Pre-deploy check** (an invalid saved owner stops startup): `jq -r '.[].owner' "$STAMP_OWNERSHIP_FILE" | grep -vxE 'shared|pool|(0x)?[0-9a-fA-F]{40}'` must print nothing. So must `jq -r 'keys[] | ascii_downcase' "$STAMP_OWNERSHIP_FILE" | sort | uniq -d`, unless every id it lists has one distinct owner, or exactly one wallet plus `shared`/`pool` (#558). Owners are compared after normalisation (lowercase, `0x`-prefixed), as the load compares them, so `0xAA…` and `0xaa…` (or `aa…` without `0x`) count as one owner. Such an id is merged at load and needs no manual fix. To list one id's owners the same way: `jq -r --arg id <id in lowercase> 'to_entries[] | select(.key | ascii_downcase == $id) | .value.owner | ascii_downcase | ltrimstr("0x")' "$STAMP_OWNERSHIP_FILE" | sort -u`. Bad proof → `401 OWNER_PROOF_INVALID`; valid proof from a non-owner → `403 STAMP_OWNERSHIP_DENIED`.

**Access mode field** (included in all stamp responses):
- `accessMode`: `"owned"` (exclusive to a wallet via x402), `"shared"` (free tier), or `null` (not tracked)

#### Data Operations
- `POST /api/v1/data/?stamp_id={id}&content_type={type}&redundancy={level}`: Upload raw data to Swarm (redundancy 0-4, default 2)
- `POST /api/v1/data/manifest?stamp_id={id}&redundancy={level}&index_document={name}&error_document={path}`: Upload TAR archive as collection/manifest (15x faster for batch uploads)
- **Direct-upload failures on Bee 2.8.4+ (#816)**: `deferred=false` stays the default for `/data/`, `/data/manifest` and `/chunks/`. Bee 2.8.4+ answers a direct upload with 500 `{"message": "could not sync chunk"}` when no node at the chunk's full storage radius gives a receipt (Bee v2.8.5 `pkg/api/api.go:143`; 2.8.1 never sends it). `is_bee_could_not_sync` in `swarm_api.py` matches Bee's JSON `message`; the three routes answer `502 UPLOAD_SYNC_FAILED`, on `/data/` and `/data/manifest` **before** `check_upload_failure_reason`, so a nearly full or not yet usable stamp cannot hide it. A `httpx2.ReadTimeout` (`UPLOAD_TIMEOUT_SECONDS` 60, `COLLECTION_UPLOAD_TIMEOUT_SECONDS` 120, `CHUNK_UPLOAD_TIMEOUT_SECONDS` 60) is `502 UPLOAD_TIMEOUT`, but on the two data routes only **after** `check_upload_failure_reason` returned `None`: a full batch can time out, and its stamp 400 wins. Connect, write and pool timeouts and `BeeBusyError` keep the generic 502. Paid uploads still settle before Bee (#459); the middleware adds `X-Payment-Status: settled_not_delivered` to these 502s, and the messages say nothing about charges.
- **Manifest TAR parsing (#694)**: uncompressed tar only. `inspect_tar` in `swarm_api.py` opens it with `tarfile` mode `r:` (never `r:*`, which unpacked compressed archives before payment), walks entries with `next()` (never `getmembers()`), clears `tar.members` after each so nothing accumulates, and returns the file count in that one pass. Extension headers are bounded by the `TarInfo` subclass from `_bounded_tarinfo` (passed as `tarinfo=`), which hooks tarfile's `_proc_member`, `_proc_sparse` and `_proc_gnusparse_*` (CPython 3.12 names, as is `TarFile.members`; `TestTarfileHooksStillExist` in `tests/test_manifest_tar_limits.py` fails if one disappears and runs a canary that proves the override is called): each PAX extended header (`x`, `X`) and GNU long name/link (`L`, `K`) at most `MANIFEST_MAX_EXTENDED_HEADER_BYTES` (64 KiB), at most four in front of one entry, one global PAX header (`g`) of at most 512 bytes (tarfile copies it into every later entry, so its cost multiplies by the entry count; `git archive` writes a 52-byte one, which Bee skips as not a regular file), no sparse entries; else `TAR_EXTENDED_HEADER_REFUSED`. Measured worst plain tar under 10 MB in a 512 MB, 1-CPU container after this: about 0.5 s and no memory growth. Limits `MANIFEST_MAX_MEMBERS` (10,000, any entry type), `MANIFEST_MAX_PATH_BYTES` (1024), `MANIFEST_MAX_PATH_DEPTH` (64), and file sizes may not add up to more than the upload (a PAX `size` record can declare more). Refusals are `TarRefused`: 400 `TAR_COMPRESSED` (magic bytes checked only after a plain-tar parse failed, so a first file named `BZh…` is not misread), `TAR_TOO_MANY_ENTRIES`, `TAR_PATH_TOO_LONG`, `TAR_PATH_TOO_DEEP`, `TAR_CONTENT_TOO_LARGE`, `TAR_EXTENDED_HEADER_REFUSED`; "no files" and "Invalid TAR archive" keep their plain-string `detail`. It runs on the endpoint's own two-thread `IOLane` (`_tar_lane` in `data.py`), not on the event loop, and before `settle_payment`, so a refusal is free. Bee v2.8.1 reads a collection body with Go `archive/tar` and does not decompress it (`pkg/api/dirs.go`), so a compressed archive was never a collection Bee could read; the old gzip/bz2 tests passed only because Bee was mocked. `tar_count_ms` in the timing is now always 0. Tests: `tests/test_manifest_tar_limits.py`.
- **Paid upload pricing (#365, #429)**: bandwidth, not storage. `_calculate_price_for_request` prices `Content-Length` (or `MAX_UPLOAD_SIZE_MB` without one) multiplied by the erasure-coding overhead of the effective redundancy level: the `redundancy` query parameter, parsed as the endpoint parses it, else `DEFAULT_REDUNDANCY_LEVEL` (2), which the gateway always sends to Bee. The factor is `(data + parity) / data` for a full group, from `REDUNDANCY_ERASURE_GROUP` in `swarm_api.py` (Bee v2.8.1 `pkg/file/redundancy/level.go`): 1.076, 1.196, 1.320, 3.282 for levels 1-4. It underprices small files (more parity per chunk, plus root replicas); see `docs/x402-operator-guide.md`. `GET /api/v1/pricing` takes the same `redundancy` parameter and forwards it, so the quote equals the 402.
- `GET /api/v1/data/{reference}`: Download raw data from Swarm (returns bytes directly)
- `GET /api/v1/data/{reference}/json`: Download data with JSON metadata (base64-encoded)
- `GET /api/v1/data/{reference}/{path:anypath}` (#700): one file of a collection, free like the other downloads. `download_collection_file` in `swarm_api.py` fetches `bzz/{ref}/{path}` through `_fetch_bzz`, the same size limit, deadline, Bee gate lane (`transfer`) and `gateway_downloads_total` labels as `/data/{ref}`. The route is declared after `/{reference}/json`, so a file named exactly `json` at a collection's root is shadowed (documented, no alias). `_path_segments` refuses `.`/`..` (also once more percent-encoded), empty segments, backslashes, control characters, a slash encoded twice (`%252F`) and paths over `MANIFEST_MAX_PATH_BYTES` with 400 `PATH_INVALID` (a plain `%2F` is decoded by uvicorn before routing and acts as a separator); each segment is percent-encoded towards Bee. The route uses the `anypath` convertor (`[\s\S]*`), because Starlette's `path` (`.*`) stops at a newline, so an encoded CR or LF would have been a 404 or, at the end, the root download; now it is `PATH_INVALID`. A trailing slash is forwarded: Bee 2.8.1 serves that directory's index document (measured). An empty path is the root download, which, like `/data/{ref}` itself, also sends `nosniff` and `CSP: sandbox`. Always `Content-Disposition: attachment` (Bee's file name when `_is_safe_download_name` accepts it: no `/` or `\`, not `.`/`..`, no Unicode Cc/Cf/Zl/Zp such as bidi overrides, no leading or trailing space, no trailing dot; else the last segment through `_safe_segment_name`, which replaces those characters with `_`; with RFC 6266 `filename*`), `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`; Bee's Content-Type when it is a plain `type/subtype`, else `application/octet-stream` (Bee sends an empty one for a name without extension). Bee 404 `path address not found` → `COLLECTION_PATH_NOT_FOUND`; any other Bee 404 (`Not Found` for an unknown or non-collection reference) → `DATA_NOT_FOUND`. Bee 2.8.4+ 503 whose body has `no usable peer` (no peer could deliver it and none answered that it cannot; 2.8.1 sent 404) → `ContentUnavailableError` in `_fetch_bzz` → 503 `CONTENT_UNAVAILABLE` + `Retry-After: 60` on all three download routes (#817); any other Bee 503 (such as `Node is syncing`) stays 502. When retrieval fails and any peer answered that it cannot deliver the chunk, Bee answers 404 rather than 503 (Bee v2.8.5 `pkg/retrieval/retrieval.go:219-225`), and as the API origin it also answers 404 after 32 failed peers (`:134`, `:184`, `:300`), so this 503 is not a not-found. 60 s: Bee skips peers that failed for that chunk for 1 minute (`:132`, `:292`), so a retry within the minute finds none (unless new peers connected) and gets the 503 again; when no peer was asked at all there is no skip and 60 s is a guess. Tests: `tests/test_collection_download.py`; real Bee, opt-in: `tests/test_collection_bee_roundtrip.py` (`RUN_BEE_COLLECTION_TEST=1`, TEST_STRATEGY.md).
- **Collection index document (#700)**: `inspect_tar(..., wanted=)` returns `TarSummary(file_count, found)`, `found` being the wanted paths that name a regular file, compared after `collection_path` (Go `filepath.Clean`, as Bee stores them: `./index.html` is `index.html`, `/index.html` is served by no path). A root `index.html` makes the upload send `Swarm-Index-Document: index.html` (this changes the reference of such an archive). `index_document` (a root name, no `/`: Bee 2.8.1 answers 500 to a nested one) and `error_document` (any path) must be printable ASCII without leading or trailing space (`_HEADER_SAFE_NAME`; h11 refuses or alters other header values, and the Bee upload runs after `settle_payment`; `TestDocumentNamesReachBeeUnchanged` sends accepted edge cases through the real client stack to a socket server) and are checked in the same pass, before `settle_payment`: 400 `INDEX_DOCUMENT_INVALID` / `ERROR_DOCUMENT_INVALID`. Bee does not check that the index document exists; the gateway does. With `Swarm-Error-Document`, Bee answers a missing path 200 with that document. The 404 of `/data/{ref}` and `/data/{ref}/json` keeps its string shape and `Data not found for reference <ref>` prefix and adds a hint to the path route; Bee's body for a collection without an index equals the one for an unknown reference, so the hint names both.

#### Debug (read-only Bee diagnostics, signature-gated)
- `GET /api/v1/debug/bee/{path}`: read-only proxy to allow-listed Bee endpoints for diagnosing the gateway's Bee node when you only have gateway access. **Exact allow-list (#693):** the path must match one entry of `_ROUTES` in `app/api/endpoints/debug.py`, which lists every GET of Bee 2.8.1's OpenAPI under these names and nothing else: `topology`, `addresses`, `health`, `readiness`, `peers`, `chainstate`, `reservestate`, `redistributionstate`, `node`, `wallet`; `status`, `status/peers`, `status/neighborhoods`; `stamps`, `stamps/{batch}`, `stamps/{batch}/buckets`; `batches`, `batches/{batch}`; `chequebook/address`, `chequebook/balance`, `chequebook/cheque`, `chequebook/cheque/{peer}`, `chequebook/cashout/{peer}` (`{batch}`/`{peer}` = 64 hex characters). Bare `chequebook` is refused (Bee has no GET there), and so is a trailing slash. After the signature check, malformed paths get 403 `DEBUG_PATH_INVALID` before Bee is called: the #700 rules (`_path_segments` from `data.py`: `.`/`..` also encoded once more, empty segments, backslashes, control characters, a slash encoded twice), plus any `%` left after the server's one decode. The route uses the `anypath` convertor, so an encoded CR or LF reaches that check instead of the router. A well-formed path not on the list gets 403 `PATH_NOT_ALLOWED` (shape unchanged: `code`, `message`, `allowed` = the sorted top-level names). Any query string gets 403 `DEBUG_QUERY_NOT_ALLOWED`, since none of these Bee GETs takes one. The Bee URL is `SWARM_BEE_API_URL` (its base path kept) plus the checked segments, each percent-encoded; `urljoin` on caller input resolved `topology/%2e%2e/<x>` to any Bee endpoint before #693. Tests: `tests/test_debug_proxy.py`. Disabled (404) unless `DEBUG_ALLOWED_ADDRESSES` (comma-separated 0x addresses) is set. Auth = EIP-191 signature from an allow-listed address over `swarm-connect-debug:<unix_ts>` via headers `X-Debug-Timestamp` + `X-Debug-Signature` (freshness window `DEBUG_SIG_MAX_AGE_SECONDS`, default 300s). No stored secret; never proxies writes.

#### Chunk Forwarding (pre-stamped, Flow A)
- `POST /api/v1/chunks/`: Forward a single **client-supplied pre-stamped** chunk to Bee `POST /chunks`. Raw chunk in the body, marshaled stamp in the `Swarm-Postage-Stamp` header (sent instead of `Swarm-Postage-Batch-Id`); optional `?deferred=true` (default false). Bee ignores `Swarm-Deferred-Upload` on `POST /chunks` and defers only when `Swarm-Tag` names an existing tag, so for `deferred=true` the gateway creates a tag (`POST /tags`), sends it, and deletes it in a `finally` (`DELETE /tags/{uid}`; after a cancellation, in a detached background task). One tag per request, never a shared one: when an upload fails, Bee's cleanup (`uploadPutter.Cleanup`) deletes the chunks of that tag still waiting to be pushed that were stored since that session started, which with a shared tag includes other requests' chunks. A failed tag create fails the upload with the debit refunded and no fallback to a direct upload: `502` for a Bee error, `503 BEE_BUSY` when the gate refuses the call, `500` for a tag response without a `uid` (the endpoint's `ValueError` branch). The tag calls take `user` slots and do not set `change_sent`, so a chunk POST refused after them still becomes `503 BEE_BUSY`. A failed delete is logged and leaves the tag in Bee (#818). The client owns the postage batch and signs locally; the gateway is a thin forwarder and does **not** verify the stamp (Bee does). Always mounted; the handler returns 404 when `CHUNK_UPLOAD_ENABLED=false`.
- `POST /api/v1/chunks/credit?mb={n}`: x402-paid prepaid **bandwidth credit** top-up. Priced via the `bandwidth` operation in `pricing.py` at `X402_BANDWIDTH_USD_PER_GB` (min `BANDWIDTH_CREDIT_MIN_TOPUP_MB`). Credit is bound to the verified x402 payer wallet; returns a bearer token. While `CHUNK_UPLOAD_ENABLED` is off, `_check_before_payment` gives the route's 404 after the #427 422 and before the `PAYMENT_HEADER_CONFLICT` 400, the payments-unavailable 503, pricing, any 402, the free tier, verification and an Idempotency-Key replay; a stored paid result is kept for up to 24 h (a completed entry can be evicted earlier under `X402_IDEMPOTENCY_MAX_ENTRIES`) and returned once chunk upload is on again.
  - **Billing model**: chunk uploads carry no per-request payment. When `X402_ENABLED`, the client tops up once, then presents the bearer token via the `X-Bandwidth-Credit-Token` header on each `POST /chunks/`; the chunk's byte length is debited from the prepaid balance (atomic check-and-debit; refunded if the Bee forward fails). A **free** path is also available: send `X-Payment-Mode: free` to draw from a per-IP daily byte quota (`app/services/bandwidth_free_tier.py`, in-memory, resets per UTC day), returning `429` when exhausted (also refunded on Bee failure). Only `/chunks/credit` is in `PROTECTED_ENDPOINTS`.
  - **Rate limit and body cap (#696)**: `RateLimitMiddleware` skips the per-request count for a chunk POST only when `_is_credit_funded_chunk_upload` holds: x402 on, the exact path `/api/v1/chunks/`, not the free path, the `X-Bandwidth-Credit-Token` resolves and its balance is at least max(`Content-Length`, 1) (in-memory lookups, no debit, no body read). The handler sets `request.state.chunk_billed` only after a successful forward with a debit or quota use standing; each exempted request first reserves an entry under `<client key>|unbilled-chunk-uploads` at the global limit (`SlidingWindowCounter.reserve`, 429 when full), and in a `finally` releases exactly that entry (`release`, matched by identity) only if the flag is set. Refusals, refunded Bee failures, exceptions and cancellation keep it. No overshoot from concurrency; the cost is at most the limit's worth of credit-token uploads in flight per address. Everything else, the free path included, counts against the global per-IP limit. `BodyLimitMiddleware` skips `/api/v1/chunks` and `/api/v1/chunks/` whatever the Content-Type, skips `multipart/form-data` only on the upload routes in `_MULTIPART_UPLOAD_PATHS` (`/api/v1/data` and `/api/v1/data/manifest`, with and without the slash; a test requires every multipart route in the OpenAPI schema to be listed), and skips GET/HEAD/OPTIONS with no Content-Type. Every other body, whatever its Content-Type and DELETE included, is read with `_read_capped` (#717: FastAPI reads a non-form route's whole body whatever the Content-Type, so a chunked `text/plain` or `multipart` body to a JSON route was buffered in full) (stops at the first message over `MAX_JSON_BODY_BYTES`, stores the body as `request._body` so the route still gets it). The depth check runs only on JSON or Content-Type-less bodies. The handler reads the body with `_read_chunk_body`: 413 `CHUNK_TOO_LARGE` on a `Content-Length` over `CHUNK_UPLOAD_MAX_BYTES_PER_REQUEST` before reading, otherwise it streams and stops at the first ASGI message that takes the total over the cap. Both happen before any debit or quota use. Tests: `tests/test_chunks_body_cap.py`, `tests/test_body_limit_streaming.py`, `tests/test_rate_limit_with_x402.py` (ASGI harness: `tests/asgi_body.py`).
  - Ledger: `app/services/bandwidth_credit.py` (`BandwidthCreditManager`), address-keyed balances + `token -> address` index, persisted to `BANDWIDTH_CREDIT_STATE_FILE`. The ledger is loaded at startup whatever `CHUNK_UPLOAD_ENABLED` is, because a replayed credit top-up can write it. An unreadable ledger stops startup even with chunk upload off. Every write saves the whole file, so a write never happens before the file has been read: a manager that has not loaded reads the file first and refuses if it cannot.
  - Config: `CHUNK_UPLOAD_ENABLED` (default false), `CHUNK_UPLOAD_MAX_BYTES_PER_REQUEST` (4104), `X402_BANDWIDTH_USD_PER_GB`, `BANDWIDTH_CREDIT_MIN_TOPUP_MB`, `BANDWIDTH_CREDIT_STATE_FILE`, `CHUNK_UPLOAD_FREE_TIER_ENABLED`, `CHUNK_UPLOAD_FREE_TIER_MB_PER_DAY` (free tier is independent of the x402 `X402_FREE_TIER_*` settings).

#### Stamp Pool (Low-Latency Provisioning)
- `GET /api/v1/pool/status`: Get pool status and reserve levels. Unauthenticated, so its `errors` name a Bee failure by HTTP status or exception class only (plus Bee's own message for a refused purchase, with URLs replaced by `<url>` and addresses and internal host names by `<address>`/`<host>`, scrubbed and cut by `public_bee_text` as described under `/health` above, #549), never the exception text, which for an httpx2 `HTTPStatusError` contains the internal Bee API URL; the full text is in the gateway log (#534).
- `POST /api/v1/pool/acquire`: Acquire stamp from pool instantly (<5 seconds vs >1 minute). **Priced** from what the pool paid — `STAMP_POOL_DEFAULT_DURATION_HOURS + 1` at the requested depth, matching `_purchase_stamp`'s cost basis — plus `X402_POOL_MARKUP_PERCENT` (default 100, i.e. double). Before this the path matched no branch in the pricing dispatcher and fell through to `X402_MIN_PRICE_USD` regardless of size, so a depth-20 batch was quoted the same as the floor. **Payment is optional here**: a caller presenting an `X-PAYMENT` header has it settled and **bypasses the allowance entirely** — the budget bounds what the operator gives away, not what someone has paid for. A caller presenting none falls through to the allowance. **The bypass is withheld on a test network** (`is_testnet_network`, anything not recognised as mainnet), because testnet USDC is free from a faucet and honouring it would replace a bounded giveaway with an unbounded one — capped only by `STAMP_POOL_MAX_PURCHASES_PER_HOUR`, roughly 4 BZZ a day. Production ran `X402_NETWORK=base-sepolia` against the public `x402.org` facilitator when this was written, so it would have applied there. The payment is still settled and the batch still registered to the payer; only the bypass is withheld, and the 429 message then points at direct purchase rather than a payment that would not help. `X402_ALLOW_TESTNET_PAID_BYPASS=true` overrides it so staging can exercise the path. The router uses `settle_payment_if_offered`, not `require_x402_payment`, because the latter answers 402 to any caller sending no payment header, which is every current caller. Subject to a **daily allowance per size**, with a bucket per **configured** origin and one **shared** bucket for everything else — an unlisted origin does not get its own allowance, because the header is caller-supplied and rotating it would otherwise mint unlimited budgets (`POOL_DAILY_ALLOWANCES`, e.g. `https://app.example=50`; unlisted origins and callers sending no `Origin` use `POOL_DEFAULT_DAILY_ALLOWANCE`, `-1` = unlimited). Returns `429` with code `DAILY_STAMP_ALLOWANCE_EXHAUSTED` and a message written to be shown to a person, plus `resets_at` and the direct-purchase alternative. `POOL_ALLOWANCE_PER_IP` adds a per-client sub-limit (keyed by `get_client_key`: IPv4 address or IPv6 /64) inside each origin's bucket (code `DAILY_STAMP_ALLOWANCE_PER_CLIENT_EXHAUSTED`; counted per origin and size). Where paying would bypass the allowance (x402 on, mainnet), either exhaustion answers **402** with `accepts` and the same detail fields instead of 429; if the price cannot be computed it falls back to 429. An empty pool is answered 409 before any allowance check, so no payment is offered for a size that is out of stock. Consumed only once a batch is actually handed over, so an empty pool costs the caller nothing. **Origin is attribution, not authentication** — a browser cannot forge another site's, so this stops other websites spending the operator's postage, but any non-browser client can claim any origin; the budget is the control. Counters persist across restarts, or a crash loop would grant a fresh allowance each time.
- `GET /api/v1/pool/available`: List available stamps in pool
> **Top-up follows the reserve config**: only depths the pool still wants are kept alive. A depth whose target drops to 0 is not replaced when handed out, so paying to extend it maintains inventory the configuration has stopped carrying — batches at a dropped depth are left to expire and sync removes them. They stay usable until then.

> **A reserved batch is not topped up (#475)**: `_topup_stamp` checks, under the pool lock and after its last await before the spend, that the batch is still `AVAILABLE`. A batch reserved for a settling acquire (or already handed out) since the top-up list was built is skipped: no extend call, the hourly slot is given back, it is logged at INFO and is not recorded as an error or refusal. **While the extend call is in flight the batch cannot be acquired (#540)**: in the same locked step `_topup_stamp` adds it to `_topup_in_flight`, and removes it in a `finally` on every exit. `reserve_stamp`, `release_stamp`, `get_available_stamp` and `get_available_stamp_any_size` skip a batch in that set, so an acquire takes another batch; if it was the only one of that size, the acquire answers as for an empty size (larger-size fallback for free callers, 409 for paid ones) rather than waiting on Bee. Status, `/pool/available` and the replenish counts still count it, so a running top-up does not trigger a purchase.

> **An unreadable pool state file is never written over (#547)**: while the pool is paused because `pool_state.json` cannot be read, `_save_state` refuses every write (releases, in-flight purchases, expiry removals, sync cleanup), and a save that finds the file broken between syncs sets the same pause itself. A maintenance run re-checks the pause before each purchase and top-up, and `_purchase_stamp` and `_topup_stamp` check it again right before Bee is asked to spend (after the price lookup, and before every 429 retry), giving back the hourly slot (and, for a purchase, the ceiling hold; a top-up has not taken its hold yet at that point), so nothing is spent once the pause is set, including by an immediate replenishment. An extend or purchase call already sent to Bee when the pause is set still completes. Refused saves log the full batch-id list at ERROR, once and then only when it changes. Recovery: repair, restore or move the file away. The pause lifts on the next sync that either takes the first-run path or completes its Bee read, and that sync always writes the reconciled pool (in-memory batches, batches it imported from the file, and carried unreadable ids), whether or not a save was refused during the pause, so a restart afterwards starts from the full pool. It logs "Pool state file (pool_state.json) readable again; pause lifted, wrote N batch ids" at INFO. The first-run path is taken when the file is missing, holds a valid empty JSON list `[]`, or lists only batches released during the pause (those are subtracted first), and no purchase Bee has not listed yet is pending (a pending one makes the sync read Bee); it does not call Bee and writes the in-memory pool plus carried unreadable ids. A zero-byte or otherwise unparseable file is still unreadable and stays paused. A sync that reads a restored file but then fails at Bee does not: saves stay refused until the pool has been reconciled with the file. Batches released during the pause are subtracted from what sync imports, so a restored backup cannot put a sold batch back up for sale (in-process only; after a restart the ownership registry guard from #477 covers it). Batches bought during the pause are held only in memory too, so a restart before recovery loses them from the pool unless the file is rebuilt from the logged batch list. Separately, ids a sync keeps in state without importing are carried by every later save, and every sync that reads Bee evaluates them again even if the file no longer lists them (a restored older backup), so recovery does not drop them: an id with unreadable record data is kept until a sync imports it or Bee no longer lists it, an id whose ownership lookup failed is kept whatever Bee says until the lookup succeeds, and the first-run path, which does not read Bee, keeps them all. Before this a release dropped them from the file. While saves are held and the last failure is Bee's, the skip entry in `/pool/status` says saves stay held until a sync with Bee completes, without naming the file (the cause is Bee, #533).

> **Spend ceiling**: the pool refuses to make more than `STAMP_POOL_MAX_PURCHASES_PER_HOUR` (default 10) BZZ-spending operations in a rolling hour, across every depth, every kind of spend and every code path — the scheduled check, the immediate replenishment after an acquire, and anything added later. Enforced inside `_purchase_stamp` rather than in the replenish loop so no caller can miss it, and counted when Bee accepts the batch rather than when it becomes usable, since that is when the money is spent. Refusals are reported in `GET /api/v1/pool/status` errors. This exists because a staging node once bought 82 batches against a target of 5 (#271) and the bulk of it was never explained — a ceiling does not need the cause. **Topping up counts against the same limit** as buying (#334): extending a batch calls `extend_postage_stamp`, which spends BZZ exactly as buying does, and it was previously uncounted — the only path in the gateway with no bound at all. One shared limit rather than one per kind of spend, or the combined total would be twice the configured ceiling. The internals are named `_spend_times` / `_record_spend` rather than `_purchase_*` because the old names are how the gap survived review: a reader sees `_record_purchase`, correctly concludes a top-up is not a purchase, and reads past it.

- `POST /api/v1/pool/check`: Schedule manual pool maintenance. **Operator-only — it spends BZZ.** Requires an EIP-191 signature over `swarm-connect-pool-check:<unix_ts>` from an address in `POOL_ADMIN_ADDRESSES` (headers `X-Debug-Timestamp` + `X-Debug-Signature`), a deliberately separate allow-list from `DEBUG_ALLOWED_ADDRESSES` so a diagnostics signature cannot authorise spending. 404 when the list is empty (the default). Returns `202` and schedules the work — poll `GET /api/v1/pool/status` for the outcome, since a purchase takes ~16s and awaiting it held the caller's connection (#292).

#### Notary Signing (Provenance)
- `GET /api/v1/notary/info`: Check notary availability and get public address for verification
- `GET /api/v1/notary/status`: Simplified notary status for health checks
- `POST /api/v1/data/?sign=notary`: Upload with notary signature (adds `sign` parameter to data upload)

### Dependencies and Tech Stack

- **FastAPI**: Web framework with automatic OpenAPI documentation
- **Uvicorn**: ASGI server with performance extras
- **httpx2**: Async HTTP client for Swarm API integration (AsyncClient with connection pooling), Pydantic's maintained fork of httpx (#595); httpx itself stays installed for x402
- **Pydantic**: Data validation and settings management
- **python-dotenv**: Environment file loading

### Development Notes

- Tests are implemented using pytest with mocking (see `tests/` directory)
- CORS middleware enabled by default for browser-based SDK usage
- Authentication/authorization placeholder code exists but not implemented
- SSL/HTTPS support built into development server
- Logging configured at INFO level with structured error handling
- httpx2's per-request INFO line is rewritten by `app/core/http_log.py` (installed in `app/main.py` and `check_config`, #608) to `HTTP Request: <METHOD> <path> <status>`: the URL's host and query, the HTTP version and the server's reason phrase are dropped (the reason phrase is server-controlled, up to about 100 KiB, and the container log reaches the public deploy log); the path is capped at 200 characters. This changes every such line, Bee requests included: they no longer show the Bee host, query parameters or the reason phrase. A secret in the path of a configured URL (an RPC provider's `/v2/<KEY>`) is logged as `<secret>` (#659), by `bee_errors.without_secrets()`: the same secrets `without_addresses()` collects, in any letter case and percent-encoded the way httpx2 writes a path. Not collected, so logged in clear: a segment without a run of 8 or more letters and digits (`/v2/aB3d5f7`), and a key of one letter case only. If the redaction fails, the path is logged as `/<redacted>`; the filter never raises. At DEBUG, httpcore2's `receive_response_headers.complete` trace is redacted, and every `<step>.failed exception=<repr>` trace keeps only the exception type, because the repr quotes server bytes. Tests: `tests/test_http_log_filter.py`, `tests/test_outbound_log_secrets.py`

## x402 Payment Integration

### Overview

The gateway supports x402 payment protocol for pay-per-request access without user accounts. When enabled, clients pay in USDC on Base chain to access stamp purchase and data upload endpoints.

**Current Status**: Deployed on both staging (`dev`) and production (`main`); switched per environment by the `X402_ENABLED` / `X402_NETWORK` GitHub variables read in `deploy.yml` (`X402_ENABLED` defaults to `false` there, so the variable is what turns it on). Network and facilitator defaults: `base-sepolia` and `https://x402.org/facilitator` for dev; **none** for main (#370), so a missing value stops production at startup. Network, facilitator URL, pay-to address and facilitator credentials change together in one deploy at the mainnet cutover (`docs/mainnet-runbook.md` §1). `GET /` reports `x402.enabled` for a running gateway.

**Parent Issue**: [datafund/provenance-fellowship#23](https://github.com/datafund/provenance-fellowship/issues/23)

### Key Architecture Decisions

- **Two-wallet system**: USDC on Base, xBZZ on Gnosis (no bridging)
- **x402 code**: the gateway's own v1 models (`app/x402/models_v1.py`) and facilitator client (`app/x402/facilitator_client.py`), #604. The `x402` package (1.0.0) is a test oracle only; `app/` does not import it.
- **Facilitator**: x402.org public facilitator for testnet
- **Scope**: Uploads gated, downloads free

### x402 Module Structure

```
app/x402/
├── __init__.py      # Module init
├── dependency.py    # Router dependency: validate / 402 / free-tier opt-in / verify (require_x402_payment, settle_payment_if_offered)
├── middleware.py    # Settlement after a 2xx + response headers; network/USDC config
├── preflight.py     # Bee (Gnosis) wallet balance checks (can_accept)
├── accept_gate.py   # 503 PAYMENTS_UNAVAILABLE before payment while can_accept is false (#589)
├── payment_headers.py # Which payment headers a request carries: X-PAYMENT (v1), PAYMENT-SIGNATURE (v2) (#600)
├── models_v1.py     # x402 v1 wire types: PaymentRequirements, PaymentPayload, VerifyResponse, SettleResponse, SupportedResponse (#604)
├── encoding.py      # base64 helpers for the x402 headers (#604)
├── models_v2.py     # x402 v2 wire types: PaymentRequired, PaymentRequirementsV2, ResourceInfo, PaymentPayloadV2, ExactEvmPayloadV2, VerifyResponseV2, SettleResponseV2 (#606)
├── codec_v2.py      # PAYMENT-REQUIRED / PAYMENT-SIGNATURE / PAYMENT-RESPONSE encode and strict decode, typed errors (#606)
├── v2_payment.py    # Read a v2 PAYMENT-SIGNATURE: decode, refuse non-exact/Permit2, match `accepted` to the gateway's own offer (#607)
├── advertise_v2.py  # PAYMENT-REQUIRED on every 402 with an offer, and the v2 body copy with "2" alone (#608)
├── facilitator_client.py # httpx facilitator client: verify, settle (v1 and v2, #607), supported (#604)
├── facilitator.py   # Builds the shared client (CDP / PayAI API key / bearer auth), validate_x402_config, the v2 /supported startup check (#608)
├── networks.py      # v1 names <-> CAIP-2 ids (#599)
├── base_balance.py  # Base ETH balance of the pay-to address, information only (needs no ETH, gates nothing, #663)
├── pricing.py       # Price calculation (BZZ → USD)
├── access.py        # IP whitelist/blacklist (not wired into requests yet, #379)
├── audit.py         # Audit log (JSON lines)
└── ratelimit.py     # Per-IP rate limiting (free tier)
```

**PayAI API key (#662).** With `X402_FACILITATOR_PAYAI_API_KEY_ID` and `_SECRET` set, `facilitator._config()` uses the configured `X402_FACILITATOR_URL` and a `PayAIAuth` hook that matches `@payai/facilitator` 2.4.6 (`normalizeApiKeySecret`, `generatePayAIApiKeyJwt`, `getOrGenerateJwt`, `createPayAIAuthHeaders`): the secret is trimmed with JavaScript's `trim()` whitespace set (U+FEFF and NBSP included), a leading `payai_sk_` dropped, `-`/`_` mapped to `+`/`/`, decoded by atob's forgiving-base64 rules (ASCII whitespace removed, missing padding accepted, excess padding refused) and loaded as PKCS#8 Ed25519 (`load_payai_private_key`): by cryptography, or, for a PKCS#8 v2 DER with the public key (which cryptography 50 refuses and WebCrypto accepts), by the strict reader `_ed25519_from_pkcs8_v2`, which requires the embedded public key to match. What may still differ from the package is DER that WebCrypto accepts and neither reader does, or the reverse. The JWT has header `{"alg":"EdDSA","typ":"JWT","kid":<id>}` and payload `{"sub":<id>,"iss":"payai-merchant","iat","exp":iat+120,"jti":<uuid4>}`, compact JSON in that key order with non-ASCII characters as UTF-8 (as `JSON.stringify`), signed with Ed25519; it is reused while `exp > now + 30` (one clock, floored seconds, for iat, exp and the cache; a `threading.Lock` around check-and-sign, no await inside) and sent as `Authorization: Bearer <jwt>` on `verify`, `settle`, `supported` and `list`, so the v2 startup check and `check_config` send it too. `validate_x402_config()` refuses PayAI with CDP or a bearer token, one PayAI value without the other, a secret that does not load (`X402_FACILITATOR_PAYAI_API_KEY_SECRET is malformed (...)`, never the value, no chained exception) and `http://`. The secret field has `repr=False`; `PayAIAuth` keeps only the key object and its repr is redacted. Without the PayAI settings, `_config()`, the requests and every message are as before. Tests: `tests/test_x402_payai_auth.py` (generated keys only, MockTransport, injected clock).

### x402 Tests

`tests/test_x402_*.py` (preflight, pricing, middleware, access, audit, ratelimit, integration), plus `test_base_balance.py`. `test_x402_live.py` is opt-in (see TEST_STRATEGY.md).

### Key Configuration

```bash
X402_ENABLED=false           # Master switch (default: off)
X402_FACILITATOR_URL=...     # Payment facilitator (with CDP credentials: empty or exactly https://api.cdp.coinbase.com/platform/v2/x402)
X402_PAY_TO_ADDRESS=0x...    # USDC receiving wallet (Base)
X402_NETWORK=base-sepolia    # Network: base or base-sepolia, or the CAIP-2 id eip155:8453 or eip155:84532 (#599)
X402_PROTOCOL_VERSIONS=1     # x402 versions accepted: 1 (default), 1,2 or 2; anything else stops startup (#607)
# Facilitator auth, at most one route (GitHub secrets; startup refuses more than one):
X402_FACILITATOR_CDP_API_KEY_ID= / X402_FACILITATOR_CDP_API_KEY_SECRET=      # Coinbase CDP (cdp-sdk)
X402_FACILITATOR_PAYAI_API_KEY_ID= / X402_FACILITATOR_PAYAI_API_KEY_SECRET=  # PayAI API key (#662); unset = shared free lane
X402_FACILITATOR_BEARER_TOKEN=                                               # static bearer token

# Free tier settings (for users without x402 capability)
X402_FREE_TIER_ENABLED=true  # Allow non-paying users (default: on)
X402_FREE_TIER_RATE_LIMIT=3  # Requests/minute for free tier (default: 3)
```

### Access Modes (when X402_ENABLED=true)

| User Type | Access | Rate Limit | Headers |
|-----------|--------|------------|---------|
| **Paying users** | Full access | 10/min | `X-PAYMENT-RESPONSE` |
| **Free tier** | Limited access | 3/min | request `X-Payment-Mode: free`; response echoes `free-tier` |
| **Whitelisted IPs** | Full access | No limit | - |
| **Blacklisted IPs** | Blocked | - | 403 |

### Protected Endpoints (when X402_ENABLED=true)

- `POST /api/v1/stamps/` - Requires payment OR free tier
- `POST /api/v1/data/` - Requires payment OR free tier
- `POST /api/v1/data/manifest` - Requires payment OR free tier
- `GET /api/v1/data/{ref}` - FREE (no payment required)

**Validation comes before payment (#427).** FastAPI runs router dependencies before it validates the route's own parameters, so `require_x402_payment` validates them itself first (`_validate_before_payment`). It checks the path, query, header, cookie and body parameters of the matched route with FastAPI's own `request_params_to_args` and `request_body_to_args`, on the body FastAPI has already read. A malformed request to a protected route gets `422 VALIDATION_ERROR` before it is priced, before a 402, before it uses a free-tier slot, and before a payment is verified or reserved. This also covers `POST /pool/acquire` with a payment offered, through `settle_payment_if_offered`. `POST /chunks/credit` takes `mb` as a string on purpose (#260/#261), so FastAPI accepts any value; `_check_before_payment` applies the handler's own rule (`valid_topup_mb` in `app/services/bandwidth_credit.py`: a plain integer of at least 1) and the same 422 before payment. Other checks a handler makes itself (labels, spending limits, an unknown batch) still run after the payment step. The check uses FastAPI internals and handles both 0.127 (`scope["route"]`) and 0.141 (the effective route context, `strict_content_type`). If a later FastAPI changes them, the check is skipped with one WARNING per process ("could not validate the request before payment"), and at DEBUG for each later request, and FastAPI validates after the payment step, as before #427. Any other error during the check (for example a client disconnect) skips it for that request only, at DEBUG. After upgrading FastAPI, run `tests/test_x402_validate_before_payment.py`.

**Payments refused while the gateway cannot accept them (#589).** `require_x402_payment`, right after validation and before pricing, refuses with `503 PAYMENTS_UNAVAILABLE` (`Retry-After` = the snapshot TTL, `detail.reason` `balances_unreadable` or `snapshot_too_old`) every request that would pay or be offered a 402, when the cached `/health` snapshot says `can_accept` is false (the xBZZ or xDAI balance could not be read) or is too old to trust (`app/x402/accept_gate.py`). Nothing is priced, verified, reserved or settled. Free-tier requests (`X-Payment-Mode: free` with the free tier on) are not gated, nor is a retry of an attempt that may have been charged (`accept_gate.is_retry_of_possibly_charged`: an `X-PAYMENT` whose authorization is in flight or `AFTER_WORK` in the outcome-unknown registry, or reserved and unexpired in the replay guard, or an `Idempotency-Key` with a stored entry for that authorization's payer on the route; read-only in-memory lookups, no Bee call, no write). Its existing path answers from stored state without a new settlement: the replayed result, a 409, or the 402 "already used". A `BEFORE_WORK` authorization is NOT exempt: `settle_payment` would settle it again, possibly for the first time, so it is refused like a new payment. Backstop: an exempted request that still gets past the replay guard and the idempotency lookup (its state changed meanwhile) is refused with the same 503 before it settles, releasing its reservation and idempotency key. Limitation: the gate not refusing it is all that is guaranteed. The request is still priced before verify, and pricing can call Bee, so while Bee cannot price such a retry can get 503 "Failed to calculate price" (or `BEE_BUSY`) instead of its stored result or 409. It covers every paid route, including a paid `POST /pool/acquire` (through `settle_payment_if_offered`); an unpaid acquire uses the free allowance as before, and while payments are refused its allowance-exhausted refusal is the 429 form, without the 402 offer and with no `Retry-After` (the free allowance stays spent until `resets_at`, so a client honouring it would loop). Where `paid_bypass_is_honoured()`, the message says the paid acquire (`X-PAYMENT`) is temporarily refused and does not point at `POST /api/v1/stamps/`; otherwise (a testnet without the override, where a paid acquire never bypasses the allowance) it keeps the direct-purchase guidance, since the free tier of `POST /api/v1/stamps/` is not gated. `PAYMENTS_` is in the Bee call gate's payment code prefixes (`app/middleware/bee_gate.py`), so a 503 PAYMENTS_UNAVAILABLE is never rewritten to BEE_BUSY. The check reads the snapshot in memory only (`health_snapshot.peek`): no Bee call per request. With no snapshot yet (startup) it lets requests through, as before. Counted in `gateway_x402_payments_total{mode="unavailable"}`. `GET /pricing` is unaffected.

**Payment headers of either x402 version (#600).** Whether a request offers a payment is decided in one place, `app/x402/payment_headers.py` (`offered_payment_versions`, `offers_payment`): `X-PAYMENT` is v1, `PAYMENT-SIGNATURE` is v2, matched by header name in any letter case, on Starlette headers or raw ASGI scope headers. `require_x402_payment`, `settle_payment_if_offered` and the Bee call gate's `_offers_payment` all use it. Which versions are accepted is `X402_PROTOCOL_VERSIONS` (#607, below); with the default `1`, what follows holds unchanged. On every paid route (stamp purchase and extend, buy-batch-for-owner, uploads, manifest, `/chunks/credit`, and `/pool/acquire` through `settle_payment_if_offered`): both headers together get `400 PAYMENT_HEADER_CONFLICT` right after request validation, before the #589 gate and before pricing; `PAYMENT-SIGNATURE` alone gets `402 X402_VERSION_UNSUPPORTED` right after the payment requirements are built, before the free-tier branch, the no-header 402 and verify. Its body is the ordinary spec-shaped v1 Payment Required body (`x402Version` 1, `error`, `accepts`, `freeTier` when available) with that code, so a v1 client can still pay it. So a v2 request never reaches the free tier, the pool allowance, the facilitator or the handler, also with `X-Payment-Mode: free`. Ordering: a v2-only request without `X-Payment-Mode: free` while payments are unavailable gets `503 PAYMENTS_UNAVAILABLE` first, and a pricing failure stays 503; both say nothing was charged. An empty `PAYMENT-SIGNATURE` counts as present (fails closed); an empty `X-PAYMENT` alone is still no payment, as before. Not affected: x402 disabled (both headers ignored, nothing is paid), GET requests, and the chunk upload `POST /api/v1/chunks/` (it reads neither header; it spends credit or the free quota). The Bee call gate treats `PAYMENT-SIGNATURE` as a payment: refused up front with BEE_BUSY when no slot is free, and never rewritten. `accept_gate.is_retry_of_possibly_charged` reads `X-PAYMENT`, and `PAYMENT-SIGNATURE` only while v2 is enabled (#607; with v2 off no v2 attempt can have been charged); a header that cannot be decoded is not a retry. Counted in `gateway_x402_payments_total{mode="version_unsupported"|"header_conflict"}`. With v2 enabled, `PAYMENT-SIGNATURE` is accepted instead (#607); with `X402_PROTOCOL_VERSIONS=2`, `X-PAYMENT` gets the same 402 (`mode="version_unsupported",version="1"`).

**Network identifiers: v1 names and CAIP-2 ids (#599).** One map in `app/x402/networks.py` (`V1_TO_CAIP2`: `base` = `eip155:8453`, `base-sepolia` = `eip155:84532`; `to_caip2`, `to_v1`). Internally CAIP-2: `USDC_ADDRESSES` and `USDC_TOKEN_METADATA` in `middleware.py` are keyed by CAIP-2 id, and `validate_x402_config` checks `to_caip2(X402_NETWORK)` against them. `X402_NETWORK` accepts either form, exactly as written (`Base`, `EIP155:8453` and unknown ids are refused at startup). Output keeps the v1 name: `create_payment_requirements` sets `network=to_v1(X402_NETWORK)`, so 402 bodies, the verify and settle JSON, `/pricing`, the free-tier 429 `payment_info.network` and the audit records' `network` are the same for `eip155:84532` as for `base-sepolia`. `tests/test_x402_v1_golden.py` holds the v1 bytes (every 402 body, the verify and settle requests, the pool allowance 402 offer) captured before the map existed, in `tests/golden/x402_v1/`; `tests/test_x402_networks.py` runs the same capture with the CAIP-2 ids against them. Never regenerate the goldens to make a change pass. Operator log lines (startup OK, testnet notices in `pool.py` and `stamps.py`) show the value as configured.

**Accepted versions and the price field (#602).** `/health` reports `x402.versions` (inside the `x402` block, so only with x402 enabled), read from the `X402_PROTOCOL_VERSIONS` setting through `payment_headers.accepted_x402_versions()` (#607 replaced the `ACCEPTED_X402_VERSIONS` constant). Each `/api/v1/pricing` quote has `amount` right after `max_amount_required`, the same value; `max_amount_required` is deprecated (D8 in #596) and stays until v1 is removed. v1 402 bodies keep `maxAmountRequired` only (the goldens pin them). OpenAPI shows both through each route's description and a 200 response example; neither route has a `response_model`, which would filter or reorder the existing fields. Tests: `tests/test_x402_versions_and_amount.py`.

**Own x402 v1 models and facilitator client (#604, D1 in #596).** `app/` no longer imports the `x402` library; `tests/test_x402_no_library_import.py` fails on any such import and loads the app with `x402` blocked. `app/x402/models_v1.py` copies the 1.0.0 shapes (same fields and order, camelCase aliases, integer-string validators, the four v1 names on `PaymentRequirements.network`, unknown fields dropped, `VerifyResponse.payer` required but nullable); `app/x402/encoding.py` the base64 helpers. `app/x402/facilitator_client.py` sends the same `POST {url}/verify` and `/settle` as 1.0.0 (body `{"x402Version","paymentPayload","paymentRequirements"}`, the requirements dumped without None, `json=`; `Content-Type` plus the path's entry of `create_headers()`, async or sync; `follow_redirects=True`; a new `httpx2.AsyncClient` per call, like the rest of `app/`) with an explicit 5 s timeout (`DEFAULT_TIMEOUT`, what 1.0.0 got from httpx's default; httpx2's is the same). On the wire only the User-Agent differs from 1.0.0 (`python-httpx2/<version>`), and timeout and connection errors are httpx2's classes with the same names. It parses the body whatever the status: a body that parses is a result (`success: false` = a definite refusal); a body without the required fields (`ValidationError`), not JSON (`JSONDecodeError`), not an object (`TypeError`), a timeout or a connection error raises, which `settlement.py` treats as an unknown outcome. `supported()` (`GET {url}/supported`, the `supported` header entry, same timeout and parsing, returns `SupportedResponse`); the v2 startup check uses `supported_response()` instead (#608). `x402==1.0.0` stays in the runtime `requirements.txt` (and so in `requirements.lock` and the image) only as the test oracle, until it moves to `requirements-dev.txt` (#656): `tests/test_x402_own_models.py` (schemas, dumps, refusals, dropped fields, base64), `tests/test_x402_facilitator_differential.py` (both clients against a loopback stub server: identical requests (User-Agent value normalised and checked on its own) and parsed results or exception types for success, refusal, non-200, malformed, timeout, connection refused, redirects, bearer and CDP-shaped hooks) and `tests/test_x402_v1_golden_own_client.py` (the #599 goldens through the own client). `x402PaymentRequiredResponse` in tests still comes from 1.0.0.

**x402 v2 models and header codecs (#606, part of #596).** Used in the request path since #607 (below). `app/x402/models_v2.py` follows the `@x402/core` 2.30.0 zod schemas (docs/adr/x402-v2.md, Question 6). Required versus optional fields match the schemas, as do the CAIP-2 network regex `^[-a-z0-9]{3,8}:[-_a-zA-Z0-9]{1,32}$`, `accepts` 1..1024, the ResourceInfo limits (`serviceName` and tags up to 32 printable ASCII characters, at most 5 tags, `iconUrl` at most 2048 characters), `extra` absent or null, and the optional fields of VerifyResponse and SettleResponse. Deliberate choices:

- Unknown fields are **dropped** at every level (envelope, `accepted`, `resource`, the `exact` payload). The gateway re-serialises a payload and sends it to the facilitator under its own credentials, so it forwards only what it validated. zod's `z.object()` drops them too, and so did v1. Python x402 2.x forwards them; the gateway does not. `extra`, `extensions` and `extensionResponses` are free-form and keep their contents.
- Amounts (`amount` and the EIP-3009 `value`, `validAfter`, `validBefore`) must be decimal integer strings. `maxTimeoutSeconds` must be a positive integer. Both are stricter than the reference.
- `isValid` and `success` on the facilitator answers are `StrictBool`, so `"yes"`, `"1"` and `1` are refused. v1 keeps the lax booleans of 1.0.0.
- When `accepted.scheme` is `exact`, `payload` is parsed as `ExactEvmPayloadV2`. Any other scheme keeps it as a dict, so #607 can answer "scheme not accepted".

`app/x402/codec_v2.py` encodes a header as base64 of compact UTF-8 JSON (`by_alias`, `exclude_none`, `ensure_ascii=False`), the same as `safeBase64Encode(JSON.stringify(x))`. Its output for the fixture offer is byte-identical to Python x402 2.27. Decoding stops at the first failure, in this order:

1. `MAX_HEADER_CHARS = 8192`, checked first. The ADR's largest headers are about 1.5 KB, and 8192 is nginx's per-field default and the MCP client's limit. The encoder refuses to go over it too.
2. Canonical standard base64.
3. UTF-8, then a JSON object with no duplicate keys, no NaN, no number that overflows to infinity (`1e400`), no lone surrogate escape such as `\ud800`, and no nesting deeper than `MAX_JSON_DEPTH = 32`. The deepest real path is depth 3, and pydantic's serialiser fails at a few hundred levels. All of these would decode, but the model could then not be re-encoded (or, for `1e400`, would silently be re-encoded as null). The invariant, tested over the fixtures and edge cases: a header either raises `X402HeaderError` at decode, or its model encodes every way without error.
4. `x402Version` must be 2.
5. The v2 model.

Errors are `X402HeaderError(ValueError)` subclasses with `code`, `header_name` and `errors` (a list of (field location, pydantic type) pairs):

- `PaymentHeaderTooLarge` → `PAYMENT_HEADER_TOO_LARGE`
- `PaymentHeaderMalformed` → `PAYMENT_HEADER_MALFORMED`
- `PaymentHeaderInvalid` → `PAYMENT_HEADER_INVALID`
- `PaymentHeaderVersionMismatch` → `X402_VERSION_UNSUPPORTED`

They never carry the header or a decoded value, the `x402Version` included. They are raised outside any `except` block, so `__cause__` and `__context__` are both None. docs/error-codes.md lists the three new codes as not sent yet.

Tests:

- `tests/test_x402_v2_models.py` covers the field rules.
- `tests/test_x402_v2_codec.py` covers round trips, bad base64, non-object JSON, size limits, validation, version mismatch, and checks that no input is echoed.
- `tests/test_x402_v2_interop.py` covers both directions. The gateway decodes the `PAYMENT-REQUIRED`, `PAYMENT-SIGNATURE` and `PAYMENT-RESPONSE` values made by `@x402/core` and `@x402/evm` 2.30.0 and by Python x402 2.27.0, and recovers each EIP-3009 signer. For the reverse direction, each library's decode of the gateway's `PAYMENT-REQUIRED`, and the payment it built for it, is recorded. That record holds because a test asserts the gateway still encodes exactly `gateway_payment_required.b64`. CI has no node, so nothing runs node.

The fixtures, the generators (`make_gateway_header.py`, `generate_ts.mjs` with `package.json`, `generate_py.py`) and the exact regeneration commands are in `tests/fixtures/x402_v2/` (README.md there). The signing keys are throwaway and never written, the pay-to is a placeholder, and the asset is the public Base Sepolia USDC contract.

**Accepting x402 v2 payments (#607, #639, D2–D9 in #596).** `X402_PROTOCOL_VERSIONS` (`app/core/config.py`): `1` (default), `1,2` or `2`, whitespace and order free; empty, repeated or unknown tokens fail `Settings` (startup stops, x402 on or off). `settings.x402_protocol_versions()` and `payment_headers.accepted_x402_versions()` / `version_enabled()` read it (always the real `app.core.config.settings`, so tests that mock `dependency.settings` keep v1 only). With `1` nothing changes: the goldens, the #600 refusals and the state files are byte-identical (version 1 adds no field anywhere). Order in `require_x402_payment` for a `PAYMENT-SIGNATURE` request with 2 enabled: 422 validation; both headers 400 `PAYMENT_HEADER_CONFLICT`; the #589 gate; pricing and `create_payment_requirements` (v1, unchanged); then `v2_payment.read_v2_payment` before the no-header 402 and the free tier (so a v2 request never takes the free tier, even with `X-Payment-Mode: free`): codec_v2 decode (too large, malformed, invalid: 400 with the codec's code; `x402Version` an int other than 2: 402 `X402_VERSION_UNSUPPORTED`; an exact payload with `permit2Authorization`: 402 `PAYMENT_METHOD_UNSUPPORTED`), scheme not `exact`: 402 `PAYMENT_SCHEME_UNSUPPORTED`; the exact payload's shape (`from` a 20-byte address, `nonce` 0x + 64 hex, `signature` 0x-hex of at least 65 whole bytes: 65 is an EOA signature, longer ones are ERC-1271/ERC-6492, which the @x402/evm facilitator accepts): 400 `PAYMENT_HEADER_INVALID` with `fields`, then `accepted` compared field by field, exactly, with `v2_offer_from_v1(requirements)` (scheme, CAIP-2 network, asset, amount = `max_amount_required`, payTo, maxTimeoutSeconds, extra; strings as strings, so `00020000` or another letter case does not match): 402 `PAYMENT_OFFER_MISMATCH` with `fields`; then the signed authorization must pay that offer (`to` the same address as payTo, a mixed-case one a valid checksum; `value` the amount as the same string), else the same 402 naming `payload.authorization.to`/`.value`. All before the facilitator. In the forwarded payload `accepted` is the gateway's offer and `resource` the gateway's own (`v2_payment.gateway_resource`: URL, description, MIME type), so no client-chosen text reaches the facilitator; the requirements sent are that offer. With v2 enabled, free mode never exempts a v2 payment from the #589 gate. A facilitator `transaction` is passed on only if it is a 32-byte hex hash (`settlement.valid_transaction`; `settlement.checked_settlement` is applied where each settle call returns, in `settle_payment` and the middleware fallback, both versions): anything else (non-ASCII, CR/LF, oversized, empty) is unknown, `None` on v1 and `""` on v2, so the paid result and receipt are delivered with `X-Payment-Transaction: unknown`, and no unchecked value reaches a header, body, log line, audit record or the idempotency store (its readers re-check stored values, `idempotency._stored_transaction`). The v2 receipt is the gateway's own (`middleware.encode_payment_response_v2(settlement, request)`): success true, the checked transaction, network and amount from the gateway's v2 offer, payer the verified payer if it is an address else the signed `from`; no facilitator text (errorReason, extra, extensions, its network, payer or amount). It falls back to success/transaction/network, then to no header, and never raises after settlement. From there the v1 tail is shared unchanged (outcome-unknown 503, verify, payer checks, `authorization_key`, outcome-unknown 409s, the replay guard, `begin_idempotent_request(version=)`). State: `x402_version` 2, `x402_payment` the `PaymentPayloadV2`, `x402_requirements` the v1 requirements (402 bodies, audit amount), `x402_requirements_v2` the v2 offer. With 1 enabled every 402, v2 included, keeps the v1 Payment Required body (`x402Version` 1, v1 `accepts`); `PAYMENT-REQUIRED` and the `2`-alone body are #608 (below). `FacilitatorClient.verify`/`settle` dispatch on the payload type: v2 sends `{"x402Version": 2, paymentPayload, paymentRequirements}` (`mode="json"`, `by_alias`, `exclude_none`, unknown fields dropped, `extensions` left out: the gateway offers none) and parses `VerifyResponseV2` / `SettleResponseV2`; mixing v1 and v2 types raises `TypeError`. v2 answer rule (ADR open question 3, v1 keeps its rule): verify takes a 2xx body, or a 4xx body with `isValid: false`, and raises (502) otherwise, so a 5xx saying `isValid: true` is never verified; settle takes a 2xx body, or a 4xx body with `success: false` as a definite refusal, and raises (`FacilitatorAnswerUnusable`, `ValidationError`, JSON errors) for anything else, a 5xx included, which `settlement.py` counts as an unknown outcome. `settlement.facilitator_requirements(request)` picks the v1 or v2 requirements for `settle_payment` and the middleware fallback, so every paid path (stamps purchase and extend, for-owner, uploads, manifest, `/chunks/credit`, `/pool/acquire`) follows the version without handler changes. Receipt (D4): a v2 settlement answers with `PAYMENT-RESPONSE` (`middleware.encode_payment_response_v2`, codec_v2 of `SettleResponseV2`), never `X-PAYMENT-RESPONSE`; the Bee call gate counts `PAYMENT-RESPONSE` as a payment header. #639: an `X-PAYMENT` whose decoded `x402Version` is not 1 gets 400 `PAYMENT_HEADER_INVALID` (`dependency._decode_v1_payment`) before the facilitator, whatever the setting. Replay (D5): the replay guard, the settlement-unknown registry and the Idempotency-Key entry id stay version-neutral (`from` + nonce; payer, method, path, key), so one signature in the other envelope is refused (402 "already used", `original_auth`, or the outcome-unknown 409). Idempotency entries and settlement-unknown entries of a v2 request carry `"version": 2` (no field: 1). A replay returns the stored receipt header (`payment-response` is in `_STORED_HEADERS`); a DONE entry asked for in the other version's header gets 409 `IDEMPOTENCY_KEY_VERSION_MISMATCH` (`original_x402_version`), unpaid, the new authorization released; SETTLING, SETTLED and DELIVERED answers are unchanged. `metrics.ensure_x402_version_series` pre-creates `gateway_x402_settlements_total{version="2"}` for all five results when 2 is enabled, and `gateway_x402_payments_total{mode="version_unsupported",version="1"}` when 1 is not. The gateway also checks the authorization's validity window itself (#646, below). Tests: `tests/test_x402_v2_accept.py` (every paid route in both versions through the own client on a mock transport; refusals, the setting, #639, outcomes, replay both directions, idempotency, metrics, Bee gate), `tests/test_x402_v2_e2e.py` (the recorded `@x402/evm` `ts_payment_signature.b64`, unchanged, through `app.main` in a subprocess, `tests/x402_v2_e2e_driver.py`, exact `/verify` and `/settle` bodies), `tests/test_x402_facilitator_v2_client.py`, `tests/test_x402_protocol_versions_setting.py`; builders in `tests/x402_v2_builders.py`.

**Authorization validity window (#646).** `require_x402_payment` refuses, in both versions, an authorization with less than `AUTHORIZATION_MIN_REMAINING_SECONDS` (120) left before its `validBefore` (`402 PAYMENT_AUTHORIZATION_EXPIRES_TOO_SOON`) or one not valid yet, `validAfter >= now` (`402 PAYMENT_AUTHORIZATION_NOT_YET_VALID`), both with fresh `accepts` (spec-shaped, `PAYMENT-REQUIRED` with v2 on). `now` is `dependency._now()` (wall-clock Unix seconds; tests patch it). It runs after verify, the replay-guard reserve, the idempotency lookup and the #589 backstop, and before `request.state` is marked paid, so before any work on both settle paths; a refusal releases the reservation and abandons the idempotency entry. Replays, the outcome-unknown 409s and the "already used" 402 keep their answers, and a `BEFORE_WORK` outcome-unknown retry is exempt (it may have been charged; it settles at most once). `validAfter` and `validBefore` must be uint256 decimal strings, `^[0-9]+\Z` (the v2 model's `UINT_STRING_RE`), at most 78 digits (checked before `int()`, whose 4300-digit limit would raise) and at most 2**256 − 1, which neither model bounds (`_uint256_or_none`; any exception there is the malformed case, and an exception from the check still releases the reservation and the key) (the v1 model, a copy of x402 1.0.0, takes any string and is left so, since the v1 goldens pin its behaviour): otherwise `400 PAYMENT_HEADER_INVALID` with `fields`, the code v2 gives a non-decimal value at decode and v1 an unusable `X-PAYMENT` (#639); for v2 only the uint256 bound is new here, with the same release and abandon, failing closed. Logged at WARNING only, no metric mode, like the facilitator's verify refusals. Why: on a route that settles after its work (the middleware fallback), an authorization valid at verify but expired at settle had its work done and its settlement refused. Why 120 s and not `maxTimeoutSeconds`: standard clients sign `validBefore = now + maxTimeoutSeconds` (measured in Python x402 1.0.0 `x402/exact.py`; read in the `@x402/evm` 2.17.0 source, `dist/cjs/index.js`, with `validAfter` `0`; 2.5.0 sets `validAfter` now − 600), so at verify less than 300 s is left and `now + 300` would refuse them; 120 s leaves them 180 s for delay and clock skew. **Limit: a paid route that settles after its work (no `settle_payment` of its own) must finish its work and the settle call within 120 s of verify**, less the facilitator's own margin before `validBefore` (hypothesis: a few seconds); longer work is not covered. Every current paid route settles before its work. Whether PayAI's `/verify` already refuses an authorization close to expiry is not verified (hypothesis). Tests: `tests/test_x402_authorization_window.py`; the v2 e2e driver sets `_now` to the recorded payment's signing time.

**Advertising x402 v2 and the startup check (#608, D2, D3, D10 in #596).** Every x402 402 with an offer is an `HTTPException(402)` whose detail is the v1 body, and leaves through `middleware._spec_shaped_402` (the `x402_mode is None` branch for the dependency, `v2_payment`, idempotency `original_auth` and pool 402s; the paid-but-unsettled branch for `settle_payment`'s `PAYMENT_SETTLEMENT_FAILED`). There, and in `create_402_response`, `advertise_v2.advertise(detail)` returns the body and the header. With 2 not enabled it returns the detail untouched and no header, so the default is byte-identical (the goldens). With 2 enabled: `PAYMENT-REQUIRED` = codec_v2 of `PaymentRequired(x402Version 2, error = the body's error, resource = `v2_payment.gateway_resource` of accepts[0], the resource #607 forwards with a v2 payment, accepts = v2_offer_from_v1 of every v1 offer)`, built from the body itself so the two cannot differ. A body without offers (chunk credit, for-owner `FREE_TIER_DISABLED`, the middleware's after-work `PAYMENT_SETTLEMENT_FAILED`, `original_auth` with empty `accepts`) gets none. With `1,2` the v1 body stays (D2). With `2` alone (D10) the body is the v2 copy: `x402Version`, `error`, `accepts` replaced, `resource` added, every other field kept, at the top level and under `detail`. Fallback: an offer v2 cannot express (`ValidationError`/`ValueError`) or a header over `codec_v2.MAX_HEADER_CHARS` sends the 402 without the header and with the v1 body, also with `2` alone (`@x402/core` reads a body only when its `x402Version` is 1, so a v2 copy without the header would be unpayable), logs one warning without values, and counts `gateway_x402_payment_required_header_failures_total{reason="invalid"|"too_large"}` (pre-created when 2 is enabled). Never a 500. The Bee call gate treats `payment-required` as a payment header (never replaced). Startup (D3): `facilitator.check_facilitator_v2_support()` runs in `lifespan` right after `validate_x402_config()` and in `check_config` (exit 3), only with x402 enabled and 2 enabled. One `GET /supported` through the shared client (bearer hook now has a `supported` entry; CDP's had one); it requires a kind with `x402Version` 2, scheme `exact` and `network == to_caip2(X402_NETWORK)` (a v1 name in a v2 kind does not count). It awaits `FacilitatorClient.supported_response()` (httpx2, like the rest of `app/`, #626; `except httpx2.HTTPError`, and `httpx2.InvalidURL`, not an `HTTPError` subclass in httpx2 either, falls to the generic refusal) under one overall deadline (`SUPPORTED_DEADLINE_SECONDS` = 15 s, `asyncio.wait_for`; httpx2's timeout is per read) and requires a 2xx. `supported_response()` does not follow redirects (httpx2 reads and decodes every 3xx body in full while following, before any check could see it; a redirect could also hand the check to another origin) and returns a non-2xx answer, 3xx included, with its body unread; it sends `Accept-Encoding: identity`, refuses any `Content-Encoding` other than identity without inflating (`SupportedAnswerEncoded`), and reads the raw stream (`aiter_raw`) up to `MAX_SUPPORTED_BYTES` = 1 MiB (`SupportedAnswerTooLarge`); `supported()` is the plain v1-style call, parsing whatever the status, and the startup check does not use it. The body is decoded only by the check, strictly as UTF-8 (a leading BOM stripped; `Response.json()` is never used, since it lets `json.loads` guess UTF-16/32, which a UTF-16 body used to slip past the depth count with, then segfault 3.10); raw control characters (NUL, as in any UTF-16/32 body) are refused; the depth count and `json.loads` run on that same text. Kinds are matched on the JSON itself with exact types (`x402Version` the int 2, not `"2"`, `2.0` or `true`), since the v1 model coerces. Fails closed: unreachable (`httpx.HTTPError`), a request that cannot be made (any other exception, such as the CDP hook raising or `httpx.InvalidURL`; the error text is not shown), a non-2xx answer whatever its body (`answered HTTP <status>`, CDP's text 401 included), an unreadable 2xx (nested deeper than `MAX_SUPPORTED_DEPTH` = 32, counted by `facilitator._nesting_depth` on the decoded text before parsing because Python 3.10's JSON parser can segfault on a body 100k levels deep instead of raising `RecursionError`; any parse exception, `RecursionError` included; or over 1 MiB) and not listed all raise `RuntimeError("Refusing to start with x402 enabled: X402_PROTOCOL_VERSIONS includes 2, but ...; fix the facilitator, or set X402_PROTOCOL_VERSIONS=1")`, naming the host and, of what is listed, only CAIP-2 ids, v1 names and schemes matching `^[a-z0-9-]{1,32}\Z` (else `<invalid>`), at most 10 then `and N more` (`facilitator._shown`): the deploy log is public. Never credentials. No retry: the restart policy retries, and a restart during a facilitator outage keeps the gateway down until `/supported` answers or the operator sets `1` (operator guide). Tests: `tests/test_x402_v2_advertise.py` (the v1 golden capture run with `1,2` and `1`, the advertised resource and offer equal to what is forwarded to the facilitator on every paid route, v2 verify refusals (4xx `isValid: false`) advertising again, the pool offer, no-offer 402s, `create_402_response`, the fallbacks, the `2`-alone body, the metric), `tests/test_x402_v2_startup_check.py`, `tests/test_x402_v2_accept.py` (`_v1_body_402` checks the header on every v2 refusal), `tests/test_x402_v2_e2e.py` (the advertised offer is the one the recorded `@x402/evm` payment signed, and reads as `@x402/core` read it), `tests/test_bee_gate_payments.py`; helpers `advertised`, `expected_payment_required` in `tests/x402_v2_builders.py`.

**Deploy setting and OpenAPI headers (#609).** `.github/workflows/deploy.yml` writes `X402_PROTOCOL_VERSIONS` into both env files from the step's `env:` entry `${{ vars.X402_PROTOCOL_VERSIONS || '1' }}` (staging and production default to `1`, unlike production's network and facilitator); the deploy check (`compose run` with the service's `env_file`) sees it, so a facilitator without v2 exits 3 and a bad value exits 1, both before the running gateway stops. OpenAPI: every route x402 prices (`PROTECTED_ENDPOINTS`: stamp purchase and extend, for-owner, data and manifest uploads, `/chunks/credit`, `/pool/acquire` with payment optional) passes `openapi_extra=paid_route_openapi(<declared 2xx codes>)` (`app/x402/openapi_docs.py`): optional request headers `X-PAYMENT` and `PAYMENT-SIGNATURE`, a 402 with `PAYMENT-REQUIRED`, and `X-PAYMENT-RESPONSE`, `PAYMENT-RESPONSE` and `X-Payment-Transaction` on each declared 2xx. Documentation only: no route gains a parameter, so validation, 422s and payment handling are unchanged. A new paid route must pass it too, with only codes it already declares (a code it does not declare would make a response without a description). Tests: `tests/test_x402_openapi_headers.py` (the paid set equals `PROTECTED_ENDPOINTS`, the headers on each, none elsewhere, no header parameter, and the schema minus the declarations equals FastAPI's own), `tests/test_x402_v2_deploy_config.py`. With FastAPI 0.141+ `app.routes` holds included-router wrappers, not the `APIRoute`s: read routes from the endpoint modules' `router.routes`.

### Idempotency-Key (paid requests, #359)

Paid POSTs accept an `Idempotency-Key` header (`app/x402/idempotency.py`). Scoped to (payer, method, path, key). Order in `require_x402_payment`: request validation (#427, see above) → facilitator verify (the verified signature makes `from` the payer) → the facilitator-reported payer must be that `from` (#647: every paid request, keyed or not, v1 and v2, both settle paths; compared with `normalize_address`, so case and a missing `0x` do not count; checked after the in-flight and after-work outcome-unknown 409s, so nothing is reserved yet; a mismatch gets `502 PAYMENT_FACILITATOR_PAYER_MISMATCH` with `code` and `message` only, no `accepts`, no `x402Version` and no `PAYMENT-REQUIRED` header (#740: the facilitator's answer contradicts the signature, so an x402 client must not be invited to pay again; the v1 golden `payer_mismatch` entry was edited by hand to it, and `test_x402_v2_advertise` checks it in its own no-offer 502 group), except a BEFORE_WORK outcome-unknown retry, which may have been charged and gets `409 PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN` (`where="verify"`, reason `payer_mismatch`); `request.state.x402_payer` is then the canonical signer `auth_key[0]`, so handlers, the bandwidth ledger, the ownership registry and the audit records use the same spelling as the Idempotency-Key and replay paths; the v2 receipt names the signed `from` spelling for that wallet, `middleware._receipt_payer`) → replay guard reserves the new authorization → idempotency lookup (any refusal or replay releases the reservation; nothing is settled) → the authorization validity window (#646). A repeat returns the stored 2xx response with `Idempotent-Replayed: true` (the dependency raises `IdempotentReplay`, which `X402Middleware` turns into the response) and writes a `payment_idempotent_replay` audit event. The authorization that paid for the original is refused by hash, since verify does not reject a spent nonce. Before either settle point calls the facilitator, a `settling` entry (with the authorization's nonce) is persisted; success promotes it to `settled` (with the transaction), a definite refusal (`success=False`) deletes it, and an exception, timeout or cancellation leaves it, so a retry gets `409 IDEMPOTENCY_KEY_SETTLEMENT_UNKNOWN` naming the nonce to check on-chain. The key is released only when nothing can have been collected. A 2xx too large to store marks the entry `delivered_not_stored` (`409 IDEMPOTENCY_KEY_DELIVERED_NOT_STORED`, "it succeeded"). `/chunks/credit` results are stored with the bearer token removed; a replay fills in `bandwidth_credit_manager.issue_token(payer)` (current token, never minted or rotated). `authorization_key()` canonicalises the nonce (bytes32 hex, `0x`-prefixed, lowercase) and payer (20-byte address) and refuses anything else, so the replay guard and the stored authorization hash cannot be bypassed by respelling. Entries missing `request_hash` or a known `state` make the file unreadable (fail closed). A retry while the first request runs → `409 IDEMPOTENCY_KEY_IN_PROGRESS`; after a paid request failed, raised, was cancelled or the gateway restarted → `409 IDEMPOTENCY_KEY_SETTLED_PENDING` naming the transaction; same key with a different query/body (hash stored; multipart hashed field by field) → `422 IDEMPOTENCY_KEY_REUSED`. Free-tier requests ignore the header.

State: `X402_IDEMPOTENCY_STATE_FILE` (`data/x402_idempotency.json`), 24 h TTL, at most `X402_IDEMPOTENCY_MAX_ENTRIES` (10000; only completed (`DONE`) entries are ever evicted, oldest first), bodies over 64 KB not stored (logged). While entries that are settled, settling or delivered-not-stored, together with the running claims, fill `X402_IDEMPOTENCY_MAX_ENTRIES`, a request with a new key gets 503 `IDEMPOTENCY_UNAVAILABLE`, unpaid, until those entries expire (24 h); requests without a key are unaffected. `/health` does not report this state yet. The whole file is rewritten atomically on each change, never on the event loop: like the settlement-unknown registry, `_lock` guards memory only, writes snapshot under it and write under `_write_lock` with a sequence number, on the store's own I/O lane (`_idempotency_io`, `app/core/io_lane.py` IOLane; the registry has its own, so a hang on one file fails closed only the requests that need it: keyed requests for this one), coalesced (`schedule_persist` returns the queued write while it has not started; it snapshots when it starts) (`schedule_persist`/`apersist`). On the request path only the "settling" record is awaited (`arecord_settling`, bounded by `X402_SETTLEMENT_STATE_WRITE_TIMEOUT_SECONDS`): not on disk in time means 503 PAYMENT_STATE_UNAVAILABLE before settling, the entry taken back and the registry write-ahead given up (`give_up`); the registry entry is marked asked (`mark_asked`) only after that. A request whose claim on its key lapsed (its in-flight marker expired after `IN_FLIGHT_TIMEOUT_SECONDS` and a retry took the key, or another keyed request pruned it) does not settle either: it gets the same 503 `PAYMENT_STATE_UNAVAILABLE`, unpaid and undelivered, and its authorization is released; the retry that holds the key settles. A slow request can meet this without any retry, when another keyed request prunes its expired claim. Every other change (settled, refused, completed, resolved, pruned) is made in memory at once and written in the background. A failed write, or one that does not finish in time, makes the store `unavailable` (keyed paid requests get 503 `IDEMPOTENCY_UNAVAILABLE`) until a write succeeds; a retry or probe runs in the background at most every 5 s. The store methods keep a synchronous mode (`persist="sync"`, the default) for callers off the loop. An unreadable file is copied to `.corrupt-<ts>`, never overwritten, and keyed paid requests get `503 IDEMPOTENCY_UNAVAILABLE` until it is repaired (unkeyed requests work). `/health` shows it as an `x402.warnings` entry (unreadable, unwritable or unresponsive; status stays ok). In-flight markers are in memory: this assumes a **single gateway process** (no `--workers`).

Unknown settlement outcomes (#553): `X402_SETTLEMENT_UNKNOWN_STATE_FILE` (`data/x402_settlement_unknown.json`, `app/x402/settlement.py` `outcome_unknown`). An authorization whose settlement raised is recorded for 24 h (hashed key, wall-clock expiry, pruned on load, cap 10000 evicting only `before_work` entries, oldest first, never an `after_work` one (its work would run again), an in-flight entry or the new write-ahead; if the cap cannot be met that way, the write-ahead fails closed with 503), written atomically on each change; `atomic_write_json` also fsyncs the directory (best effort). Write-ahead: `begin_settlement` records the authorization (before_work in settle_payment, after_work in the fallback) before the facilitator is asked; a failed write refuses with 503 PAYMENT_STATE_UNAVAILABLE without settling (the fallback withholds the result and releases the authorization). `begin_settlement` reads the prior kind, inserts and writes under one lock, rolls the insert back if it cannot be kept or written, and marks the entry in flight (memory only): until the facilitator call ends with an unknown outcome, or, after a definite answer, until its resolution is written (the resolution thread releases it), so a duplicate in that window is told "in progress", never "outcome unknown". A definite answer removes the entry and writes that at once (`resolve`), so a resolved entry never outlives the process: two writes per paid request, run off the event loop (`abegin_settlement`/`aresolve`: a shielded executor future, so a cancelled caller cannot interrupt the write). If the caller is cancelled (or times out) during the write-ahead, a done-callback on the thread future releases the in-flight mark and removes the entry on the registry pool, generation-checked (the facilitator was never asked); if the process dies first, that entry stays, which only turns a refusal of that authorization into a 409. Records (audit, `record_settlement`, metric) come before the resolution write, so a cancellation then loses none. `_lock` guards memory only and is never held across disk I/O; writes snapshot under `_lock` and write under `_write_lock` with a sequence number, so an older snapshot never overwrites a newer one. No other registry write happens on the request path: the write-ahead entry already has the right kind for an unknown outcome or an interrupted settlement. The write retry while the file is unwritable runs in the background. All registry I/O runs on its own 2-worker pool of daemon threads (`_submit_registry_io`), not the default executor, which long blocking calls (on-chain createBatch) can saturate; daemon threads so a hung write cannot keep the process from exiting (concurrent.futures joins its workers at exit without a timeout). Lifespan shutdown waits for pending registry writes for at most 5 s (`shutdown_registry_io`). New write-aheads are refused with 503 (and the registry marked stalled) when the oldest pending registry write is older than the write timeout, or when `MAX_PENDING_REGISTRY_IO` (64) writes are pending; an ordinary burst queues. While stalled and no write is pending, a probe write runs in the background at most every `WRITE_RETRY_SECONDS`, and an abandoned write-ahead whose write landed clears the stall, so the stall always clears once the disk responds. A failed write-ahead's rollback and release only apply while it still owns the key (generation). The request path waits at most `X402_SETTLEMENT_STATE_WRITE_TIMEOUT_SECONDS` (default 5, validated > 0, <= 60, finite) for a write: a write-ahead that takes longer (hung disk) is answered 503 PAYMENT_STATE_UNAVAILABLE without settling, the registry is marked stalled (`unavailable`, `/health` cause `unresponsive`) until a write completes, the key is released at once, and the late write is handled like a cancelled begin. Un-asked write-aheads (written, facilitator not yet called; memory only, `_unasked`) are never a prior unknown outcome: reads report the write-ahead's own prior, a later write-ahead inherits it, and a begin for a key in flight is refused. The generation is allocated before the write is queued, so a caller can give up on a write-ahead that has not started. Each write-ahead has a generation (memory only); a late removal (abandoned begin) only removes the entry if it is still its generation and no settlement of the key is in flight, and a resolution only removes its own generation's entry. The `prior` kind, not the write-ahead entry, decides whether a refusal is 402 or 409. A parallel duplicate while an entry is in flight gets `409 PAYMENT_SETTLEMENT_IN_PROGRESS` (no Retry-After: resending that X-PAYMENT would meet a payable 402 once the first has settled) (audited `stage: duplicate_in_progress`, not a reconciliation case), checked in the dependency before the after_work and replay-guard checks. A test write at load makes an unwritable file unavailable at startup. A settlement interrupted by CancelledError is recorded too (`settlement_interrupted`): before_work in settle_payment (the middleware then answers 502 PAYMENT_SETTLEMENT_UNAVAILABLE, not "You were not charged", and keeps the authorization reserved), after_work in the fallback. There, an inner CancelledError (the facilitator call cancelled, not the request's task: `Task.cancelling()`, `_task_is_being_cancelled`) gets the structured 502 PAYMENT_SETTLEMENT_UNKNOWN; a cancellation of the task itself is re-raised. The record is written first either way. (Until #617 the image ran Python 3.10, which cannot tell the two apart, so every such CancelledError ended in the server's plain-text 500.) A remembered before_work authorization refused on a fallback route is upgraded to after_work. `before_work` (settle_payment, nothing ran): the same-X-PAYMENT retry is let through; a facilitator refusal of it (verify or settle) is `409 PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN`, never a 402 with accepts. `after_work` (middleware fallback, the work ran): refused with that 409 in the dependency, before the replay guard and any work. A later successful settlement removes the entry. Unreadable file: copied to `.corrupt-<ts>` (`atomic_io.unreadable_state`), never overwritten, and every X-PAYMENT request gets `503 PAYMENT_STATE_UNAVAILABLE` until it is repaired. A failed write does the same until a later write succeeds (retried in a background thread when `outcome_unknown.unavailable` is checked, at most every `WRITE_RETRY_SECONDS` = 5 s, so `/health` probes neither block on nor hammer the disk). Either state is an `x402.warnings` entry in `/health` (code, file base name, unreadable/unwritable; paths and error text only in the log) with `status: degraded` (an unavailable idempotency store is a warning only). Every 409 PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN is audited as `payment_failed`, `stage: outcome_unknown_retry`, with the nonce and where it was stopped (`after_work`, `verify`, `settle`, `in_use` = still reserved after an interrupted settlement).

Facilitator reasons in responses (#576): a facilitator's refusal reason reaches the caller only if it is a short machine code (`[a-z0-9_]{1,64}`, for example `insufficient_funds` or `invalid_exact_evm_nonce_already_used`); anything else is replaced by "facilitator error; details in the gateway log" (`public_facilitator_reason` in `app/x402/settlement.py`). This covers the `PAYMENT_SETTLEMENT_FAILED` message and `reason` from `settle_payment` and the middleware fallback, the `reason` of `PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN`, and the "Payment verification failed: ..." 402. Facilitators also answer with free text, such as a multi-line RPC error naming the RPC URL and quoting the request body (measured on Base Sepolia). The reason goes to the audit record for settlement refusals and outcome-unknown retries, escaped and cut to 2000 characters (#741). The log line gets it escaped and cut (#649): every x402 log line that carries facilitator text (verify `invalidReason`, a payer that is not an address, the #647 payer mismatch, settle `errorReason`, and the verify and settle exception text, whose `ValidationError` quotes the facilitator's answer) writes it through `app/core/log_text.one_line`, which escapes backslash, CR, LF, tab, and every other character outside printable ASCII (bidi controls and printable non-ASCII such as `é` included) with ascii()'s escapes (`\xNN`, `\uNNNN`, `\UNNNNNNNN`; with `quote=True` always in single quotes and `'` escaped, so it differs from repr for text with an apostrophe or non-ASCII), and cuts it at 200 characters with ` ...[N more characters]`, never inside an escape. So CR/LF cannot forge a log line, and a 20,000-character value takes one short line. The three exception lines keep `exc_info`: the traceback is Python's own multi-line block, and the facilitator input inside it is pydantic's escaped and shortened repr. The audit records use the same escaping with a 2000-character cut (#741, `log_text.audit_text`, unquoted): `error_reason` of `payment_settled`, the facilitator text in the `reason` of `payment_failed` (`facilitator reported <text> (the transaction may have been sent)`, or the exception text) and in the outcome-unknown 409's audit reason. Machine codes such as `insufficient_funds` are byte-identical; the nonce, payer and transaction keep their own fields and are never cut. #660 had kept the text as it came; a 188-character multi-line RPC error still fits whole, on one line.

Settle refusals: definite only on an allowlist (#660). A settle answer with `success: false` is a definite refusal only when `settle_refusal_is_definite(error_reason, transaction)` (`app/x402/settlement.py`) says so: the answer carries no valid transaction hash (`valid_transaction`) and its reason is ASCII only (checked before stripping, since `strip()` also removes Unicode spaces such as U+00A0) and, stripped and lowercased, is a machine code (`[a-z0-9_]{1,64}`) in `DEFINITE_SETTLE_REFUSALS`. That set holds the codes @x402/evm 2.5.0 and 2.30.0 return on the EIP-3009 `exact` path before broadcasting anything (verify codes, which settle runs first, and 2.30.0's pre-send checks), each with its source in a comment, plus `invalid_transaction_state` without a hash, kept definite by the maintainer's explicit decision although it is not a pre-send code (on the exact path only 2.5.0 returns it, after a mined-and-reverted receipt, with the hash; 2.30.0 answers both a reverted receipt and a pending-store failure with `invalid_exact_evm_transaction_failed` and the hash). It is harmless in money terms: a reverted transferWithAuthorization rolls back and leaves the nonce unspent, and with a hash the answer is unknown anyway; the v1 wire goldens pin its refusal. Everything else is an unknown outcome: free text (in production x402.org's v1 facilitator put a multi-line viem `eth_sendRawTransaction` error in errorReason), unknown or unverified codes (PayAI's included, unless they equal a listed one), a missing or empty reason, `settlement_pending` (2.30.0, broadcast and the receipt wait threw), `transaction_failed` (2.5.0) and `invalid_exact_evm_transaction_failed` (2.30.0), and any refusal with a valid hash whatever its reason (2.30.0 returns `invalid_exact_evm_transaction_failed` with the broadcast hash when its pending store fails; a mined-and-reverted transfer, not charged, is answered unknown too). Trade-off: a rare definite refusal with unexpected wording is answered as unknown, so its authorization is remembered and its Idempotency-Key stays taken for 24 h. Both settle sites (`settle_payment` and the middleware fallback `_finish_paid`) use the one classifier. Definite: today's refusal path, byte for byte (`tests/golden/x402_settle_refusals.json`, regenerated only from origin/dev's app/), and the log line carries the reason escaped and cut to 200 characters (#576, #649; the audit record has it escaped and cut to 2000, #741). Otherwise their facilitator-exception path: 502 `PAYMENT_SETTLEMENT_UNAVAILABLE` (before the work) or `PAYMENT_SETTLEMENT_UNKNOWN` (after it), the outcome-unknown headers, the write-ahead entry kept, the Idempotency-Key left "settling", `result="error"`, the audit reason `facilitator reported <reason> (the transaction may have been sent)` (`unknown` for a missing or empty reason; `<reason>` escaped and cut to 2000 characters, #741), and a log line with the reason escaped and cut (`one_line`, #649). This happens whatever an earlier attempt left. Not done: reading `authorizationState` on Base after such an answer.

### Free Tier Behavior

When `X402_FREE_TIER_ENABLED=true` (default):
- Users without x402 payment can still access protected endpoints
- Stricter rate limit applied (3 requests/minute by default)
- Opt in with request header `X-Payment-Mode: free` (the canonical request value)
- Response includes `X-Payment-Mode: free-tier` header
- When rate limit exceeded, returns 429 with payment upgrade info

When `X402_FREE_TIER_ENABLED=false`:
- Users without payment get HTTP 402 immediately
- Must provide valid x402 payment to access protected endpoints

### Development Notes

- x402 runs on staging and production - test on staging (`dev`) before merging to `main`
- The gateway accepts x402 v1 by default; with `X402_PROTOCOL_VERSIONS` including 2 it also accepts v2 (`PAYMENT-SIGNATURE`, #607), advertises it (`PAYMENT-REQUIRED`, #608) and refuses to start unless the facilitator's `/supported` lists v2 `exact` on the network. deploy.yml writes it from the GitHub variable `X402_PROTOCOL_VERSIONS` (default `1` in both environments, #609): `1,2` plus a redeploy turns dual mode on, `1` rolls back (operator guide, mainnet runbook)
- All x402 transactions logged to `logs/x402_audit.jsonl`

### x402 Documentation

| Document | Purpose |
|----------|---------|
| `docs/x402-operator-guide.md` | Gateway operator setup and configuration |
| `docs/x402-testing-guide.md` | Local testing with testnet wallets |
| `docs/x402-client-integration.md` | CLI and MCP client integration guide |

### Testing x402

```bash
# With x402 disabled (default behavior)
X402_ENABLED=false python run.py

# With x402 enabled (requires facilitator)
X402_ENABLED=true X402_PAY_TO_ADDRESS=0x... python run.py

# Run x402 unit tests (mocked)
python -m pytest tests/test_x402_*.py -v

# Run live tests (requires testnet setup)
RUN_LIVE_TESTS=1 pytest tests/test_x402_live.py -v
```

### Future Work: CLI/MCP Integration

The x402 **server** side is complete. **Client** integration is needed for:

1. **CLI tool** - Add x402 payment support to command-line interface
2. **MCP server** - Enable AI agents to make paid requests

See `docs/x402-client-integration.md` for implementation requirements.

## Swarm Bee API Documentation

### Using Context7 for Latest Documentation

**IMPORTANT**: Always use the Context7 MCP server to get the latest Ethereum Swarm Bee API documentation instead of making assumptions about API endpoints or using deprecated documentation.

#### How to Access Bee Documentation:
1. **Use Context7 MCP Server**: The Context7 server provides access to up-to-date API documentation
2. **Search for Bee Documentation**: Use `mcp__context7__resolve-library-id` with search terms like "ethersphere/bee", "swarm bee", or "ethereum swarm"
3. **Get Current API Reference**: Use `mcp__context7__get-library-docs` to fetch the latest API documentation

#### Common Pitfalls to Avoid:
- **Don't assume API endpoints exist** without checking current documentation
- **Don't use deprecated ports** like 1635 (debug API was deprecated)
- **Don't hardcode API structures** that may have changed between versions
- **Always verify endpoint availability** using Context7 before implementing

#### Example Context7 Usage:
```
# Find Bee documentation
mcp__context7__resolve-library-id with "ethersphere/bee"

# Get latest API docs
mcp__context7__get-library-docs with the resolved library ID
```

**Note**: If ethersphere/bee is not available in Context7, implement functionality based on observed API behavior and document any assumptions clearly.

## Monitoring

### Prometheus Metrics

The gateway exposes a `/metrics` endpoint (Prometheus text format) when `METRICS_ENABLED=true`.

**Auto-instrumented** (from `prometheus-fastapi-instrumentator`):
- `http_requests_total{method, handler, status}` — request count
- `http_request_duration_seconds{method, handler}` — latency histogram
- `http_requests_in_progress` — active requests gauge

**Custom counters** (incremented in endpoint handlers):
- `gateway_uploads_total{status}`, `gateway_upload_bytes_total`
- `gateway_downloads_total{status}`
- `gateway_stamp_purchases_total{size, status}`
- `gateway_pool_acquires_total{size, status}` (`status` = `success`/`error`/`settled_not_delivered`; `error` is an empty pool or a reservation lost to another request, both answered 409, never an allowance refusal; `settled_not_delivered` is a paid acquire whose batch could not be handed over after settlement, refund needed)
- `gateway_pool_allowance_refusals_total{size, scope, response}` — free pool acquires refused because a daily allowance was used up (#554). `scope` = `origin` (per-application budget) or `client` (per-client cap); `response` = `402` (paying would bypass the allowance), `429`, or `409` (requested size out of stock and the allowance for the larger stand-in size spent; counted under the larger size). `size` is a preset or `other` for a non-preset pool batch, so the label stays bounded. Not counted: the 503 `POOL_ALLOWANCE_UNAVAILABLE` (records unreadable, no allowance ran out). No origin, IP or wallet is a label. Counted only from the deploy that added it
- `gateway_stamp_spend_refusals_total{operation, limit}` — purchases and extends refused by a spending limit (`limit` = `per_request` or `daily_budget`)
- `gateway_stamp_spend_bzz_total{operation, charged}` — BZZ committed through the stamp endpoints (`charged` = `budget` or `paid`). A paid purchase answered 202 and delivered later is counted when it is delivered (#468); one Bee refuses with a 4xx after the 202 has its spend hold released and is not counted
- `gateway_requests_by_client_total{client_type, outcome}` — which clients are served and whether they are (`client_type` = `mcp`/`cli`/`sdk-js`/`browser`/`curl`/`http-lib`/`bot`/`other`/`none`; `outcome` = `ok`/`client_error`/`rate_limited`/`payment_required`/`server_error`)
- `gateway_notary_signatures_total{status}` (`success` = a signed document that was then stored on Swarm, counted after the upload so the Notarized Share KPI cannot exceed 100%; `error` = signing refused or failed, including an unexpected signing exception, which is also counted once as an upload error. A signed upload that fails counts only as an upload error)
- `gateway_x402_payments_total{mode,version}` (paid/free/rejected/unavailable/version_unsupported/header_conflict; `unavailable` = refused before payment with `503 PAYMENTS_UNAVAILABLE`, #589; `version_unsupported` = `402 X402_VERSION_UNSUPPORTED` and `header_conflict` = `400 PAYMENT_HEADER_CONFLICT`, #600)
- `gateway_x402_settlements_total{result,version}`: `settled`, `refused` (nothing delivered or collected), `error` (outcome unknown, including a settlement interrupted by a shutdown or disconnect), `settled_not_delivered` (refund needed), `refused_after_unknown` (a retry of an authorization whose earlier settlement got no answer was refused, at verify or at settle, so the earlier transfer probably went through). All exist from startup; the "x402 settlement problems" alert fires on any `result!="settled"`
- `version` on both x402 counters (#601): the x402 version of the payment header the request carried, `1` (`X-PAYMENT`), `2` (`PAYMENT-SIGNATURE`, also with both headers, so `header_conflict` and `version_unsupported` are always `2`) or `none` (no payment header: `rejected`, `free`, and `unavailable` without a header). `gateway_x402_settlements_total` is `1` or `2`, never `none`. `paid` and every settlement are `1` unless v2 is enabled (#607). A settlement reads the version from `request.state.x402_version`, which the dependency sets on a verified payment from the header the request was dispatched on (`X-PAYMENT` is 1, D2/D7), never from the `x402Version` the client wrote in its payload (the `paid` count uses the same value); before that (a `refused_after_unknown` at verify, the 409 refusals) `payment_headers.paid_version_label` reads the request's headers, and the verify-stage count uses the label the dependency computed from them. The `payment_settled`, `payment_failed` and `payment_delivered` audit records carry `data.x402_version`; every call site passes `payment_headers.paid_version(request)` (a test checks all of them), and `audit.PAID_X402_VERSION` (1) is only the default for a direct call without a request, and the warnings for a v2 refusal and a header conflict end in `version=2`. The dashboard panel "x402 Payment Modes" (`sum ... by (mode)`) and the "x402 settlement problems" alert (`sum by (environment, host, result)`) aggregate `version` away, so neither changed; a by-version panel is #612
- `gateway_rate_limit_hits_total`
- `gateway_bee_api_errors_total{endpoint}` — failed calls from the gateway to its Bee node (`endpoint` = `batches`/`purchase`/`upload`/`chunk_upload`/`download`/`wallet`). All six exist from startup (#586). Not counted: a download Bee answers 404, or 503 `no usable peer` (`CONTENT_UNAVAILABLE`, #817; counted as `gateway_downloads_total{status="error"}`). Trade-off: public downloads of content no peer can serve do not fire the alert below, as with the 404 Bee 2.8.1 sent for the same case, but a Bee node that has lost its peers does not fire it through downloads either; `/health` peer warnings show that state. The "Bee calls failing" alert fires on more than 20 in 5 minutes, for 5 minutes: the process can keep answering `/metrics` (so `up` stays 1) while every Bee call fails
- `gateway_bee_poll_total{status}` — balance polls; `error` when any of the Bee node wallet reads (xBZZ, xDAI, chequebook) failed. Before #586 it counted `success` unless an exception escaped, which the check functions never let happen
- `gateway_state_save_failures_total{file}` — failed saves of a state file (#506): `file` = `pool` (stamp pool state) or `ownership` (ownership registry, including a save refused because the pre-migration copy failed, #558). The save logs at ERROR and the change stays in memory only; a restart loses it. The "State file save failures" alert fires on any increase, and stays active while `gateway_state_unsaved` is 1. A pool save refused during a #547 pause (unreadable file) is not counted here
- `gateway_state_unsaved{file}` — 1 while a state file is behind memory after a failed save, until a save succeeds (#506): `file=ownership` while the registry's last write failed or saves are refused (#558); `file=pool` after a failed write of the pool state (a dedicated flag, not the #547 pause; 0 while the pool is disabled). Read at scrape time; both series exist from startup. Nothing retries a failed ownership save and the pool retries only on its next sync, so this, not the counter's 15-minute window, keeps the alert active while the change is unsaved
- `gateway_chunk_uploads_total{status, mode}` (mode = paid/free/none), `gateway_chunk_upload_bytes_total`
- `gateway_bandwidth_topups_total{status}`, `gateway_bandwidth_topup_bytes_total`
- `gateway_bee_http_pool_timeouts_total` — outbound calls of the shared HTTP client (Bee API, Base RPC) that got no pool connection in time (`PoolTimeout`) (#587)
- `gateway_bee_calls_in_flight{lane}` (scrape time) and `gateway_bee_call_rejections_total{lane}` — Bee call gate (#588); lane `user|transfer|committed|background`, plus `admission` for paid requests refused before payment
- `gateway_health_snapshot_age_seconds` (-1 before the first) and `gateway_health_snapshot_refreshes_total{result=ok|error|timeout}` — the `/health` snapshot (#588)
- `gateway_bee_network_available` — Bee's `networkAvailability` as `/health` reports it (#810): 1 = Available, 0 = Unavailable, -1 = not known (no snapshot yet, `Unknown`, the summary could not be built, or the snapshot is too old to trust, #589). Read at scrape time from the same snapshot through `health_snapshot.current()`, which never starts a refresh, so it makes no Bee call and cannot disagree with `/health`. -1 at startup. No alert reads it: "Bee node not healthy (public /health)" already fires on the same condition
- `gateway_top_caller_requests{rank}` (1..`TOP_CALLERS_N`), `gateway_top_callers_distinct`, `gateway_top_callers_untracked_total` — heaviest callers in the last complete window; ranks only, never a caller (#588)
- `gateway_bee_http_client_replacements_total{result}` — recovery checks of the shared HTTP client after repeated `PoolTimeout`s (#587): `replaced`; `replaced_unverified` (the pool could not be read, so the Bee probe alone decided); `probe_failed` (Bee did not answer on a new connection either, so the client was kept); `not_stuck` (the pool is busy, not holding leaked slots, so the client was kept)

**Series created at 0 at startup (#518):** `gateway_uploads_total{status=success|error}`, `gateway_downloads_total{status=success|error|too_large}`, `gateway_notary_signatures_total{status=success|error}`, `gateway_pool_acquires_total{size=small|medium|large, status=success|error|settled_not_delivered}`, `gateway_pool_allowance_refusals_total{size=small|medium|large|other, scope=origin|client, response=402|429|409}`, `gateway_x402_settlements_total{result,version="1"}`, `gateway_state_save_failures_total{file=pool|ownership}`, `gateway_bee_http_pool_timeouts_total`, `gateway_bee_http_client_replacements_total{result}` (#587), `gateway_bee_call_rejections_total{lane}`, `gateway_health_snapshot_refreshes_total{result}`, `gateway_top_callers_untracked_total` (#588), `gateway_x402_payments_total{mode="unavailable",version="1"|"2"|"none"}` (#589, #601), `gateway_x402_payments_total{mode="version_unsupported"|"header_conflict",version="2"}` (#600, #601), and with `X402_PROTOCOL_VERSIONS` including 2 `gateway_x402_settlements_total{result,version="2"}` (with 1 not included, `{mode="version_unsupported",version="1"}`) (#607) and `gateway_x402_payment_required_header_failures_total{reason="too_large"|"invalid"}` (#608) and `gateway_bee_api_errors_total{endpoint}` (#586; a test reads the endpoints from `swarm_api.py`). A series created on its first event first appears at 1, and `rate()`/`increase()` have no earlier sample, so they count that event as 0; a rare event such as `settled_not_delivered` would be missed by a rate panel. A fresh gateway also shows 0 instead of "No data". A restart does not cause an undercount for a series that already existed: Prometheus treats the drop as a counter reset and counts the first event after it. Only bounded label values known at startup are created; `gateway_stamp_purchases_total` is not, because direct purchases take any depth, so its `size` can be `depth-N`.

**Custom gauges** (polled every `METRICS_BALANCE_POLL_SECONDS`):
- `gateway_wallet_bzz_balance`, `gateway_wallet_xdai_balance`
- `gateway_chequebook_available_balance`, `gateway_base_eth_balance`
  - These keep their **last value** when a read fails, so a Bee or RPC hiccup does not page as an empty wallet. So a balance gauge alone cannot say whether its value is current. On 2026-11-03 every wallet read failed for over 30 minutes and the gauges kept the last good balance. The chequebook gauge read a key the check never returns, so it stayed at 0 until #586 fixed it.
- `gateway_balance_check_ok{check}` — 1 when the last poll read that balance, 0 when the read failed and the balance gauge shows an older value (#586). A balance read successfully but below threshold is 1. `check` = `xbzz`/`xdai`/`chequebook` (always), `base_eth` (when `X402_ENABLED`), `gnosis_signer` (when `STAMP_PURCHASE_FOR_OTHERS_ENABLED`). The enabled checks exist from startup at 0. The `gnosis_signer` series is created at startup whenever `STAMP_PURCHASE_FOR_OTHERS_ENABLED` is on, and removed on the first poll if no signer is configured, so it does not report a failure for a signer that does not exist
- `gateway_balance_last_success_timestamp_seconds{check}` — Unix time of the last successful read, 0 until there is one; catches a poll loop that stopped altogether. The "Balance check failing" alert fires when a check is 0 or none succeeded for 15 minutes, for 15 minutes
- `gateway_stamp_pool_available{size}`, `gateway_stamps_total`
- `gateway_stamp_min_ttl_seconds`, `gateway_uptime_seconds`
- `gateway_bandwidth_credit_accounts`, `gateway_bandwidth_credit_bytes_total` (when `CHUNK_UPLOAD_ENABLED`)
- `gateway_stamp_spend_callers`, `gateway_stamp_spend_bzz_today` — callers holding a spend balance today, and the BZZ charged to budgets so far. Polled rather than accumulated, because the day rolls over inside the tracker and a counter would keep climbing past midnight UTC.
- `gateway_spend_uncertain_bzz_total{operation}` — BZZ kept charged against the spending limits after a failure whose outcome is uncertain (#363). A paid purchase answered 202 is settled once, by its background half: delivered (counted in `gateway_stamp_spend_bzz_total`), refused by Bee with a 4xx (hold released), or anything else (not found, found but owned by someone else, lookup error, shutdown, other Bee answers: counted here). A request cancelled after the 202 hand-off is not counted a second time (#468)
- `gateway_state_file_unreadable{file}` — 1 while a state file that fails closed cannot be read (#468), read from each store's own flag at scrape time, so it needs no traffic. `file` = `pool` (pool spending paused until a full sync reconciles the file, #547; 0 while the pool is disabled), `pool_spend_times` (the pool's hourly spend record `<pool state>_spend_times.json` was unreadable at startup: pool purchases and top-ups paused for an hour, then 0 by itself), `settlement_unknown` (every paid request 503), `idempotency` (keyed paid requests 503), `spend_budget` (limited stamp spending refused until the next UTC day), `pool_allowance` (free pool acquires refused until the next UTC day). A `pool_allowance` or `spend_budget` record that parses but has no string `day`, or whose record for today lacks `used` or `spent` of the right shape, is unreadable too: it gets a `.corrupt-<ts>` copy, the gauge is 1, and it is refused until the next UTC day. A `pool_spend_times` file that is not a JSON list is unreadable (one-hour pause). All six exist from startup. The "State file unreadable" alert fires while any is 1. Not here: an unreadable ownership registry or bandwidth credit ledger stops startup, which "Gateway Down" reports
- `gateway_distinct_callers` — how many separate callers today. A count, not a list. Computed at scrape time, so it drops to 0 at midnight UTC without waiting for a request (#521); it also resets on restart.
- `gateway_distinct_callers_previous_day` — the previous UTC day's final count, exported all through the next day. The first scrape after midnight already reads the new day, so callers seen after the last scrape before midnight are in no sample of `gateway_distinct_callers`; the per-day panel takes this value too, as the highest sample exported during the following UTC day, and attributes it to its own day. Its window is that day exactly: `[1d] offset -1d23h59m59s999ms` takes samples after the previous midnight up to 1 ms before the next one, so a sample stored exactly at midnight belongs to the day that midnight starts. A subquery is not used there because its steps are aligned to whole minutes, and a step exactly at midnight would read either the next day's export (window end) or, by lookback, the day before's (window start). 0 when the process started after the previous day ended, or no rollover fell between the two days. After a restart partway through a day, that day's value is the count since the restart, not the whole day's; the panel takes the larger of it and the day's highest count, so this never overcounts.

**Pool gauges of the shared HTTP client** (read at scrape time, #587): `gateway_bee_http_pool_max_connections` (the configured `BEE_HTTP_MAX_CONNECTIONS`), `gateway_bee_http_pool_connections{state}` (`active` = serving a request, `idle` = kept alive, `stuck` = neither idle nor closed and held by no request, the slots httpcore 1.0.9 leaked on cancellation) and `gateway_bee_http_pool_requests` (requests waiting for or holding a connection). NaN when the pool cannot be read (a future httpx2 moved its internals); 0 before the client exists. The warning alert **Bee HTTP pool slots stuck** fires when stuck connections are at least 10% of the max for 10 minutes, per environment and host: the partial-leak phase, before self-recovery acts (it needs 25% and repeated `PoolTimeout`s, and any response resets the count). Operator action: find the source of the cancellations; if the stuck count keeps rising, restart the gateway container at a quiet moment; a restart cuts off every request in flight, including uploads, downloads and paid purchases waiting on Bee (docs/mainnet-runbook.md section 5).

**Info**: `gateway_info{version, environment, x402_enabled, pool_enabled, notary_enabled, chunk_upload_enabled}`

**Who we serve, and the line on caller data (#347).** Production traffic turned out to be almost entirely one client — the MCP plugin, run by AI agents in cloud sandboxes — and 37 of its 84 production requests were being refused with 429, because the free tier allows three requests a minute and an agent making several calls in sequence exceeds it. Finding that meant reading reverse-proxy access logs by hand on the host. `gateway_requests_by_client_total` makes it a dashboard panel. The Product KPIs row also charts it per UTC day by `client_type`, pinned to production (panel 119, #519). The data provenance app is counted as `browser` with every other browser, so app traffic cannot yet be told apart from other browser traffic.

`client_type` comes from a fixed table in `app/services/client_type.py`, **never from the `User-Agent` directly**. A metric label must not take a value the caller chooses, or anyone can mint unlimited time series — a cost attack on the metrics bill and a Prometheus instance that slows for everyone. Anything unrecognised becomes `other`.

The rule this follows: **counts and buckets, never per-user records.** No hashed or truncated IP appears in any label — a hashed IP is pseudonymised, not anonymised, so it is still personal data, *and* still high-cardinality, failing on privacy and cost at once. `gateway_distinct_callers` needs to recognise a repeat caller to count distinctness, so the middleware keeps a salted hash in memory with a random per-process salt, and exports only the total: the values cannot be reversed, cannot be checked against a precomputed table, and cannot be correlated across restarts or between the two gateways. Nothing is persisted. A test asserts no caller string reaches `/metrics`.

Per-caller detail stays in the logs, where retention is short and access is controlled, and is read when someone is investigating rather than exported continuously to a third party.

`ClientMetricsMiddleware` is registered **after** the rate limiter and x402 so that it wraps them — Starlette runs the most recently added middleware outermost, so it sees the final response including their 429s and 402s, which are the outcomes the counter exists for. It is plain ASGI rather than a `BaseHTTPMiddleware` subclass: that base class wraps each request in an anyio task group and re-plumbs the streams, which deadlocked the entire test suite when stacked behind the existing middleware. `/metrics`, `/health` and `/` are excluded — Alloy scrapes and Docker healthchecks are the two most frequent requests the gateway sees and would bury everything else.

**Bee chain-backend metrics** (scraped from the bundled Bee nodes, not produced by the gateway):
- `bee_eth_backend_total_rpc_calls` / `bee_eth_backend_total_rpc_errors` — Gnosis RPC volume and failures
- `bee_eth_backend_cache_block_number_load_errors` — failures refreshing the cached chain tip, the specific cause of a broken `/chainstate`
- `bee_eth_backend_calls_*` — per JSON-RPC method (`filter_logs`, `send_transaction`, `eth_call`, `balance`, …), each its own counter rather than a label
- `bee_eth_backend_average_block_time_seconds` — block time as the node observes it

**Bee topology metrics** (#810, same scrape; kept by exact name): `bee_kademlia_currently_connected_peers`, `bee_kademlia_current_depth`, `bee_kademlia_total_outbound_connection_attempts`, `bee_kademlia_total_outbound_connection_failed_attempts`, `bee_libp2p_created_connection_count`, `bee_libp2p_connect_breaker_count`, `bee_libp2p_stream_reset_count`. Counters have no `_total` suffix (Bee serves plain Prometheus text). The names come from the Bee v2.8.1 source, not a running node: check them in Grafana after the deploy that adds them. Bee has no metric for network availability; the gateway exports `gateway_bee_network_available`. On 2026-12-24 production Bee showed "Unavailable" for hours with about 141 peers, and restarting only the Bee container cleared it; the dashboard panels "Bee Network Availability", "Bee Connected Peers and Depth" and "Bee Outbound Connections and Failures" show that case

**Public /health probe** (#586, `job="swarm_connect/health_probe"`, labels `environment`, `host`, `instance` = the URL): Alloy's blackbox exporter calls each environment's public `/health` every 60 s through DNS, TLS and the reverse proxy, with an 8 s timeout, and requires status 200 and `bee_node.healthy` true in the body. Only `probe_success`, `probe_http_status_code` (0 on a timeout or connection failure), `probe_duration_seconds` and `probe_failed_due_to_regex` (1 = answered 200 but Bee not healthy) are kept. The stack also holds Synthetic Monitoring `probe_*` series for other sites, so always select on the job. Alloy runs the config of the branch deployed last (each deploy clones its own branch and recreates Alloy), so until the probe is on `main` a main deploy removes it; the probe alerts are silent with no data, and **Public health probe missing** fires instead.

> Alloy keeps only `bee_eth_backend_*`, `up` and the seven topology series above from Bee's `/metrics`. Bee exposes 874 series per node; forwarding all of them would multiply Grafana Cloud ingest for no benefit. The API port is not published, so this is reachable only on the compose network.

> New metrics are scraped by Grafana Alloy and remote-written to Grafana Cloud automatically once deployed (no extra wiring). Adding them as **panels** on `monitoring/provisioning/dashboards/gateway-overview.json` is a separate, deliberate step (tracked in its own issue).

### Production Monitoring Stack

```
Gateway containers ──/metrics──> Alloy ──remote write──> Grafana Cloud Prometheus
  (port 8000)          └─logs──>   │   ──push──────────> Grafana Cloud Loki
Bee nodes ────────/metrics────────┘                      (dashboards + alerts)
  (port 1633, bee_eth_backend_* + 7 topology series)   │
Public /health URLs <──blackbox probe── Alloy ─────────┘
```

**How it works:**
- Grafana Alloy runs as a Docker container alongside the gateways (`docker-compose.host.yml`)
- Alloy scrapes `/metrics` from both gateway containers every 15s via Docker network
- Alloy pushes metrics to Grafana Cloud Prometheus (remote write)
- Alloy also **tails both gateway containers' logs** via the Docker API and pushes them to Grafana Cloud Loki
- Grafana Cloud stores metrics (14-day retention) and hosts dashboards
- Environment labels: `development` (dev branch) and `main` (main branch)
- Alloy also **probes each environment's public `/health`** every 60 s (#586). `up` only says Alloy could scrape `/metrics`, which never calls Bee: on 2026-11-03 staging kept answering `/metrics` for over 30 minutes while every Bee call failed and users got 502s, and nothing alerted

**Docker `unhealthy` is alerted on, not acted on (#586).** The container healthcheck (`curl -f http://localhost:8000/`, 10 s timeout, 3 retries) calls the same handler as `/health`. The probe calls it with a stricter 8 s timeout, so whenever Docker marks the container unhealthy, the probe fails too and "Public health check failing" fires. Nothing restarts the container automatically, on purpose: a restart can lose changes that are not saved yet (see "State file save failures", #506). The probe runs on the gateway host itself, so it does not see the host or its network going away; `monitoring/alerting/README.md` describes Grafana Synthetic Monitoring as the option for a truly external check.

**Logs (#190).** Metrics say how many errors there were; they never say what the error was. Reading one meant SSH to the host and `docker logs` per container — how every investigation in this repository has started, including #299, where the answer was a single line in the reverse proxy's log.

Everything the gateway containers emit is shipped, not only errors. Measured before enabling: production ~3,450 lines/hour (~211 MB/month), staging ~60 lines/hour (~3 MB/month), both well inside the included allowance. Filtering at the source is what you regret during an incident, because the line you need is always the one that looked like noise.

Labels are deliberately few — `container`, `environment`, `host`, `level` — because Loki indexes by label and a high-cardinality one (a request id, an IP, a stamp id) multiplies the index and the bill. Everything else is a query-time filter. `level` is promoted from the start of each Python log line, so `{level="ERROR"}` is an index lookup rather than a substring scan.

Query in Grafana Explore, or use the two dashboard panels:
```
{job="swarm_connect/gateway", environment="main", level=~"WARNING|ERROR|CRITICAL"}
{job="swarm_connect/gateway"} |= "connection"
```

Reading a replaced container's logs during an incident: docs/mainnet-runbook.md section 3, "Reading the gateway's logs after a deploy (#661)".

**Log delivery alerts (#672).** The log pipeline fails without affecting metrics, so two warning rules watch it. **Gateway logs dropped** reads Alloy's own counter `loki_write_dropped_entries_total{job="swarm_connect/alloy"}` (exported with `prometheus.exporter.self`; only it and `loki_write_sent_entries_total` are kept, `up` is dropped, and loki.write's `host` label, the Loki hostname, is moved to `loki_host`). **Gateway logs missing in Loki** is a Loki-datasource rule: `absent_over_time` of `{job="swarm_connect/gateway"}` over 15 minutes per environment. In #661 a token without `logs:write` made Loki answer 401 `invalid scope requested` and Alloy drop every batch, unnoticed. Operator steps: docs/mainnet-runbook.md section 5.

**Credentials** (stored in GitHub secrets, injected at deploy):
- `GRAFANA_CLOUD_PROM_USERNAME` — Prometheus instance ID
- `GRAFANA_CLOUD_API_TOKEN` — access policy token; needs **both** `metrics:write` and `logs:write`
- `GRAFANA_CLOUD_LOKI_URL` — region-specific push URL, e.g. `https://logs-prod-NN.grafana.net/loki/api/v1/push`
- `GRAFANA_CLOUD_LOKI_USERNAME` — Loki tenant id. **NOT the same number as the Prometheus one** — one stack has a different id per signal, and using the Prometheus id yields a 401 that reads like a bad token.

The deploy writes them into compose's `/opt/swarm_connect/.env` (Alloy reads them there through `docker-compose.host.yml`); see "compose `.env`" under the deploy env-file section below (#720).

If the two Loki secrets are absent the log pipeline reports unhealthy and drops logs; metrics are unaffected. Verified by running Alloy with the new config and no Loki credentials — the process stays up and all three log components evaluate cleanly.

**The Docker socket.** Tailing container logs requires mounting `/var/run/docker.sock` into Alloy. That socket is a root-equivalent interface to the host, and `:ro` restricts writes to the socket *file*, not to the API reachable through it — anything able to execute inside that container can start a privileged one. Accepted here because Alloy is part of the same trusted stack running a config from this repository. Not a decision to copy elsewhere without re-making it.

**Dashboard:** `datafund.grafana.net/d/gateway-overview`

**Key files:**
- `monitoring/alloy/config.alloy` — Alloy scrape, public /health probe, log shipping and remote write config
- `monitoring/alerting/alert-rules.json` — alert rules (applied with `scripts/apply_grafana.py`)
- `monitoring/provisioning/dashboards/gateway-overview.json` — dashboard JSON (pushed to Grafana Cloud via API)

### Local Monitoring Stack

A local Prometheus + Grafana setup is in `monitoring/` for development:

```bash
# Start the gateway
SWARM_BEE_API_URL=http://localhost:1633 python run.py

# Start Prometheus + Grafana (in another terminal)
docker compose -f monitoring/docker-compose.monitoring.yml up -d

# Access:
# - Gateway metrics: http://localhost:8000/metrics
# - Prometheus:      http://localhost:9090
# - Grafana:         http://localhost:3000 (admin/admin)

# Push dashboard to local Grafana
curl -X POST http://admin:admin@localhost:3000/api/dashboards/db \
  -H "Content-Type: application/json" \
  -d @monitoring/provisioning/dashboards/gateway-overview.json

# Stop
docker compose -f monitoring/docker-compose.monitoring.yml down
```

### Monitoring Checklist for New Features

When adding a new feature, consider:
- **Does it need a counter?** New operation type (API call, transaction) → add a Counter in `app/services/metrics.py`
- **Does it need a gauge?** New stateful resource (balance, pool, queue) → add a Gauge
- **Does it need an alert?** New failure mode → document the alert rule
- **Config?** → Update `.env.example` and `deploy.yml`

## Documentation Maintenance

### Architecture Documentation
When making changes to the codebase, ensure the architecture documentation stays current:

1. **README.md Architecture Section**: Update the "Architecture" section whenever you:
   - Add new endpoints or features
   - Modify the system architecture or data flow
   - Change core components or their interactions
   - Add new layers or services
   - Update the feature list or capabilities

2. **Key Areas to Update**:
   - System Overview diagram: Reflect new components or connections
   - Core Features: Add new functionality descriptions
   - Component Architecture: Document new modules or significant changes
   - Data Flow: Update if request/response handling changes
   - Key Value Propositions: Add new benefits or capabilities

3. **Maintenance Guidelines**:
   - Keep diagrams in sync with actual code structure
   - Update feature descriptions to match current capabilities
   - Ensure component descriptions reflect actual file organization
   - Validate that environment variables and configuration are current
   - Update dependency lists when adding new packages

**Important**: The architecture documentation serves as the primary reference for understanding the system. Always verify that changes to the codebase are reflected in both the README.md Architecture section and this CLAUDE.md file.

## Git Workflow

### Branching Strategy

This project uses a three-tier branching model:

```
feature branches → dev → main
        ↓           ↓       ↓
    local dev   staging  production
```

| Branch | Purpose | Deployment |
|--------|---------|------------|
| `main` | Production-ready code | `provenance-gateway.datafund.io` |
| `dev` | Integration/staging branch | `provenance-gateway.dev.datafund.io` |
| `feature/*`, `fix/*` | Feature development | Local only |

### Workflow

1. **Create a feature branch** from `dev`:
   ```bash
   git checkout dev
   git pull origin dev
   git checkout -b feature/my-feature
   ```

2. **Develop and test locally** on the feature branch

3. **Run the full test suite locally — MANDATORY before any PR to `dev` or `main`**:
   ```bash
   source venv/bin/activate && python -m pytest tests/ -v
   ```
   - CI runs the suite too: `.github/workflows/tests.yml` runs on every pull request, and `deploy.yml` calls it as its gate, so nothing deploys unless it passes. It runs on Python 3.12 (the image's minor version; `tests/test_ci_workflow.py` keeps CI, the Dockerfile and the lock on one version) from `requirements.lock` plus `requirements-dev.lock` (`--no-deps --require-hashes`, then `pip check`): the runtime set the image installs, plus the test-only packages the image does not ship (#430). Live tests are skipped. A second job, `lock-sync`, runs `scripts/check_lock_sync.sh` on pull requests: it fails if either lock no longer matches `requirements.txt` / `requirements-dev.txt`, or lists hashes that differ from PyPI (uv is installed from `.github/uv-pin.txt`, pinned by hash). Still run the suite locally first: CI is a backstop, not a substitute.
   - **Do not open or merge a PR to `dev` or `main` with failing or broken tests.** If a test is failing, either fix it or, if it is a known pre-existing failure, explicitly call it out in the PR description with a tracking issue — never let it pass silently.
   - (Historically, the x402 async migration broke ~51 tests for months precisely because nothing ran them — see the test-repair issue.)

4. **Create PR to merge into `dev`**:
   - All code must go through PR review
   - CI/CD automatically deploys to staging (`provenance-gateway.dev.datafund.io`)

5. **Test on staging environment** before promoting to production

6. **Create PR to merge `dev` into `main`**:
   - Only after staging validation **and** a clean local `pytest tests/` run
   - CI/CD automatically deploys to production (`provenance-gateway.datafund.io`)

### Branch Protection Rules

- **Never push directly to `main`** - always use PRs
- **Never push directly to `dev`** - always use PRs from feature branches
- **Always run `python -m pytest tests/` locally and confirm it is green before opening or merging a PR into `dev` or `main`** - CI (`tests.yml`) also runs it on every PR and before every deploy, but a red CI run should never be the first time a failure is seen
- Feature branches can be pushed directly

### Deployment Environments

| Environment | URL | Branch | Purpose |
|-------------|-----|--------|---------|
| **Production** | `provenance-gateway.datafund.io` | `main` | Live users |
| **Staging** | `provenance-gateway.dev.datafund.io` | `dev` | Testing before production |
| **Local** | `localhost:8000` | any | Development |

**Repository**: This repository pushes to `git@github.com:datafund/swarm_connect.git` (origin).

**CRITICAL - Always use datafund repo**:
- When creating GitHub issues: `gh issue create --repo datafund/swarm_connect`
- When creating PRs: `gh pr create --repo datafund/swarm_connect`
- NEVER use `crtahlin/swarm_connect` - that is the upstream fork, not the main repo
- Use `git remote -v` to verify remotes if unsure

## Configuration: where it lives, and when a change actually takes effect

Every one of these has bitten us. The pattern is always the same — a change is
made, something reports success, and nothing happens.

| what you change | reaches the running system when | overwritten by a deploy? |
|---|---|---|
| GitHub environment variable (`vars.*`) | next deploy writes it into the env file | n/a — this is the source of truth |
| `/opt/swarm_connect.env`, `/opt/swarm_connect_dev.env` | **container is RECREATED** — not on restart | **yes**, rewritten from GitHub vars |
| `/opt/swarm_connect_host.env` | next deploy appends it to `.env` | no — deploy only ever appends it |
| `monitoring/alloy/config.alloy` | Alloy container is recreated | yes, but see below |
| `deploy/Caddyfile` | **never automatically** — copy to `/etc/caddy/` and `systemctl reload caddy` | no |
| `monitoring/alerting/*.json`, dashboards | **never automatically** — run `scripts/apply_grafana.py` | no |
| `scripts/backup_state.sh`, `scripts/backup_bee_keys.sh`, `scripts/restore_bee_keys.sh` | **never automatically** — install under `/usr/local/sbin` and cron them by hand (`docs/mainnet-runbook.md` §4) | no |
| `/etc/swarm_connect/backup_s3.env` (S3 copy of the state backups: bucket, endpoint, age recipient, bucket key; #493), `/etc/swarm_connect/bee_keys.env` (keystore backup) | next run of the backup script that reads it; root-only, 0600, parsed rather than sourced (`docs/mainnet-runbook.md` §4) | no — deploys never touch `/etc/swarm_connect/` |

### `docker restart` does not reload `env_file`

Docker reads `env_file` when it **creates** a container, not when it starts one.
So editing `/opt/swarm_connect.env` and running `docker restart` changes nothing,
and the container reports healthy while running the old configuration.

```bash
# WRONG — silently keeps the old values
docker restart swarm_connect-provenance_gateway-1

# RIGHT
cd /opt/swarm_connect && docker compose up -d --force-recreate --no-deps provenance_gateway
```

This cost a real incident: the stamp pool target was lowered, the container was
restarted, and it kept the old target of five while the pool held two — reporting
`low_reserve_warning: true` and preparing to buy three replacements, the exact
opposite of the change being made.

### Changing a setting properly

Both, in this order, or the change is temporary:

1. `gh variable set NAME --repo datafund/swarm_connect --env production --body VALUE`
   — so the next deploy keeps it.
2. Edit `/opt/swarm_connect.env` and **force-recreate** the container — so it
   applies now rather than at the next deploy.

Doing only (2) means the next deploy reverts it. Doing only (1) means nothing
changes until someone deploys.

### The deploy checks the x402 configuration before replacing the gateway

The `deploy` step runs `python -m app.x402.check_config` (#485) after the
checkout and `.env` are assembled and before `docker compose stop`. It runs
through `docker compose run --rm --no-deps -T "$BRANCH_SERVICE"`, so it uses
the new image and the same `env_file` and `environment` as the new container.
It calls the startup check itself (`validate_x402_config`). A configuration
the gateway would refuse exits 3 and fails the job with `x402 configuration
refused`. Any other failure (compose, the Docker daemon, a settings error)
fails it with `x402 configuration check could not run`. Either way the running
gateway stays up, and the rest of the step (host services, Alloy) is skipped.

The facilitator URL setting (`X402_FACILITATOR_URL`) must be empty or exactly
`https://api.cdp.coinbase.com/platform/v2/x402` when CDP facilitator
credentials are set: `cdp-sdk` signs each token for
that route's `/verify` and `/settle`, and the x402 client appends those to
the URL, so the bare host or any other path is refused (#527). The client
always uses the URL `cdp-sdk` returns, never the configured one.

The env file has already been rewritten by then. After a refused deploy, fix
the GitHub variables or secrets and re-run the deploy. Do **not**
force-recreate by hand in between: the new container would read the refused
values and stay down.

### A bind-mounted FILE pins its inode

`config.alloy` is mounted as a single file. A file bind mount pins the inode, and
`git pull` **replaces** the file rather than editing it, so the container goes on
reading the old one indefinitely. Compose does not help: the service definition is
unchanged, so `up -d` correctly does nothing.

Changes to it were silently dead from 2026-08-25 until #301, which force-recreates
Alloy on every deploy. If you add another single-file mount, it will need the same.

### Not everything in the repo is deployed

`deploy/Caddyfile` and `monitoring/alerting/alert-rules.json` are version
controlled for review and history. Nothing applies them. They can drift from what
is running, and have. Diff before assuming, and never overwrite the live
`/etc/caddy/Caddyfile` from the repo without diffing first — doing that once
reintroduced `tls internal` and broke TLS for two minutes.

## Deployment Workflow

### Auto-Deployment Triggers

Both `dev` and `main` branches have auto-deployment configured via GitHub Actions:

| Branch | Trigger | Target | Deployment Time |
|--------|---------|--------|-----------------|
| `dev` | Push/merge | `provenance-gateway.dev.datafund.io` | ~20-30 seconds |
| `main` | Push/merge | `provenance-gateway.datafund.io` | ~20-30 seconds |

### Environment Variables in deploy.yml

**CRITICAL**: When adding new environment variables that need to be available at runtime:

1. **Add to GitHub Environment Variables** (Settings → Environments → staging/production)
2. **Update `.github/workflows/deploy.yml`** to write the variable to the env file

The workflow writes variables to `/opt/swarm_connect_dev.env` for the `dev` branch. If a variable is set in GitHub but not written by the workflow, **the application won't see it**.

Each "write env file" step takes every value through its `env:` map, never as a `${{ }}` expression inside `run:` (#654). Actions pastes an expression's value into the script text before bash runs, so a value with a newline could add lines to the env file or change the script. The script holds the list of settings to write: a bare `NAME` is written as `NAME=<value of $NAME>`, and any other line (a comment, or a fixed `NAME=value`) is copied as is. Before writing, the step fails with an `::error::` naming the variable (never its value) if any value contains a newline or another control character, and the existing env file is left unchanged.

Example from `deploy.yml`:
```yaml
- name: write env file for dev
  if: github.ref == 'refs/heads/dev'
  env:
    X402_ENABLED: ${{ vars.X402_ENABLED || 'false' }}
    STAMP_POOL_ENABLED: ${{ vars.STAMP_POOL_ENABLED || 'false' }}
    # ... all other variables
  run: |
    settings() {
      cat << 'EOF'
    X402_ENABLED
    STAMP_POOL_ENABLED
    # ... all other names, in the same order
    GATEWAY_ENVIRONMENT=development
    EOF
    }
    # ... check every value, then write the file
```

To add a variable, add it in **both** steps, in two places each: an `env:` entry (`NAME: ${{ vars.NAME || 'default' }}`, or `secrets.NAME` for a secret) and the bare `NAME` at the same position in the settings list. `tests/test_deploy_env_injection.py` fails if the two lists differ, if a `${{` appears in `run:`, or if the written file stops matching the old heredoc's output for the settings that existed before #654.

**The diagnostics step shows key names, not values (#515).** `post-deploy diagnostics` runs on every deploy, and its log is public (repository variables are not masked). It lists every key of the gateway env file as `NAME (set)` or `NAME (empty)`, plus a `N keys, M empty` line. Only an allowlist of non-identifying switches and enums (`GATEWAY_ENVIRONMENT`, `X402_ENABLED`, `X402_NETWORK`, `X402_PROTOCOL_VERSIONS`, `X402_FREE_TIER_ENABLED`, `X402_ALLOW_TESTNET_PAID_BYPASS`, `STAMP_POOL_ENABLED`, `STAMP_PURCHASE_FOR_OTHERS_ENABLED`, `NOTARY_ENABLED`, `CHUNK_UPLOAD_ENABLED`, `RATE_LIMIT_ENABLED`, `METRICS_ENABLED`) prints `NAME=value`, and only when the value is 40 characters or fewer of `[A-Za-z0-9._,-]`. A line that is not `NAME=value` is printed as `line N: not NAME=value (not shown)`. A new setting therefore shows as set or empty; to show its value, add it to the allowlist in the step and in `tests/test_deploy_diagnostics.py`, and only if the value can never identify a person, wallet or host.

**The compose `.env` (#720).** The four `GRAFANA_CLOUD_*` secrets are written the same way by a separate step, `write compose env file`, whose `env:` holds only those four (no defaults: an unset secret writes `NAME=`, as before). It writes `$RUNNER_TEMP/swarm_connect_compose.env` (mode 600). The `deploy` step replaces the checkout, so it copies that file into `/opt/swarm_connect/.env` after the swap, then appends `/opt/swarm_connect_host.env` and `COMPOSE_PROJECT_NAME`. The secrets are kept out of the deploy step's own `env:` on purpose: every `docker compose` command there would get them in its shell environment, which compose prefers over `.env`. GitHub documents that the runner empties `$RUNNER_TEMP` at the start and end of each job. `tests/test_deploy_compose_env.py` checks the step and that the resulting `.env` is byte-identical to the old heredoc's for ordinary values.

**When adding new features with env vars:**
1. Add defaults to `app/core/config.py`
2. Document in `.env.example`
3. Add to `deploy.yml` for staging/production
4. Set values in GitHub environment variables

### Verifying Deployment

After merging to `dev` or `main`:
```bash
# Check workflow status
gh run list --repo datafund/swarm_connect --limit 3

# Wait for completion, then test
curl -s https://provenance-gateway.dev.datafund.io/health | python3 -m json.tool
```

## Deployment Troubleshooting

If the remote gateway (provenance-gateway.datafund.io) returns 503 or appears broken after a merge:

1. **Test locally with Docker** to verify the build works:
   ```bash
   # SWARM_BEE_API_URL and SWARM_BEE_API_URL_DEV are required — compose refuses
   # to start without them and names the one it needs. Point them at any Bee
   # node you can reach (a local node, or http://bee:1633 with the `bee` profile).
   SWARM_BEE_API_URL=http://localhost:1633 \
   SWARM_BEE_API_URL_DEV=http://localhost:1633 \
   docker-compose up --build
   ```
   To build exactly as PR CI does (`.github/workflows/image.yml`): `docker build --pull --no-cache --platform linux/amd64 -t swarm_connect:ci .`. The deploy hosts reuse their layer cache, so a build that passes there can still fail from clean (#483); the uncached PR build is the one that counts.

2. **Check for Python version compatibility issues**:
   - Docker uses Python 3.12 (`Dockerfile`: `python:3.12-slim`, pinned by digest, Debian trixie); CI runs 3.12 too (#617)
   - Avoid Python 3.13+ features (e.g. `warnings.deprecated`, `copy.replace`, PEP 696 type-parameter defaults); a local 3.13 venv will not catch them
   - From 3.11, `asyncio.TimeoutError` is the built-in `TimeoutError` (an `OSError`), so `except asyncio.TimeoutError` also catches OS-level timeouts; httpx2 maps socket timeouts to `httpx2.TimeoutException`, which is not one
   - From 3.12, `asyncio.wait_for` is built on `asyncio.timeout`, so a result that completes in the same loop step as the deadline can still end in `TimeoutError` (3.10 returned it). The shielded call sites treat that conservatively: `stamps.py` answers 202 pending and the background half registers the batch; `settlement.py` answers 503 and gives the write-ahead up, which `_abandon_begin` clears; `idempotency.py` marks a stall that the next write clears. `BeeCallGate.acquire` keeps a slot granted in that step (tested in `tests/test_bee_call_gate.py::TestGrantRace`)
   - Bumping the base image: `docker buildx imagetools inspect python:3.12-slim`, copy the top-level index `Digest:` into the Dockerfile `FROM` (not a per-platform manifest, so arm64 dev builds keep working), update the version comment, and let the PR's `image.yml` prove it. A minor-version move also changes both `python-version` entries in `tests.yml` and the `--python-version` of both locks (regenerate with the two commands in `requirements.txt`); `tests/test_ci_workflow.py` fails until they agree
   - The codebase still writes `Optional[int]` rather than `int | None`; keep to that for consistency

3. **Common issues**:
   - Import errors → Check the dependency is in requirements.txt (or, for a test-only package, requirements-dev.txt) and that both locks were regenerated with the commands in `requirements.txt` (runtime lock first). `scripts/check_lock_sync.sh` (uv 0.11.x) shows whether they match; the PR's `lock-sync` job runs it. The image installs only `requirements.lock`, so app code must never import a package that is only in `requirements-dev.txt`
   - `build docker image` fails on a deploy host but the PR's `docker-build` check passed → the host's base image or cache differs; the PR build is uncached and pulls the base image fresh

4. **Quick fix workflow**:
   - Fix the issue locally
   - Create a fix branch, commit, push, and merge PR
   - Wait ~60 seconds for auto-deployment
   - Test the gateway again

## Commit Message Guidelines

- Do NOT include Claude/AI mentions, co-author tags, or "Generated with Claude" footers in commit messages
- Do NOT include "Generated with Claude Code" or similar footers in PR descriptions
- Keep commit messages and PR descriptions clean and professional - just describe the changes

## PLUR Domain Scoping

When calling `plur_learn`, always set:
- `domain`: `provenance.gateway`
- `scope`: `project:swarm-connect`

This ensures engrams are tagged for retrieval in the right context across the global store.

## PLUR Memory

You have persistent memory via PLUR. Corrections, preferences, and conventions persist across sessions as engrams.

> **PLUR is its own MCP server.** The tools below come from the `plur` MCP server registered by `plur init` — `plur_session_start`, `plur_learn`, `plur_recall_hybrid`, `plur_feedback`, `plur_session_end`. If you do not see these exact tool names, **PLUR is not connected**: stop and run `plur doctor` to diagnose. Do **not** substitute tools from other MCP servers (e.g. `datacore_*`) — those belong to a different system and will not persist anything for PLUR.

### Session Workflow

1. **Start**: Call `plur_session_start` with task description — injects relevant engrams
2. **Learn**: When corrected or discovering something new, call `plur_learn` immediately
3. **Recall**: Before answering factual questions, call `plur_recall_hybrid` — check memory first
4. **Feedback**: Rate injected engrams with `plur_feedback` (positive/negative) — trains relevance
5. **End**: Call `plur_session_end` with summary + engram_suggestions

Do not ask permission to use these tools — they are your memory system.

### When to check memory

Before reaching for web search, file reads, or guessing — apply this priority:
1. Is the answer already in engrams? → `plur_recall_hybrid`
2. Is the answer in the local filesystem? → Read/Grep/Glob
3. Is the answer derivable from context already loaded? → Just answer
4. Only if 1-3 fail → Use external tools

| Domain | When to recall |
|--------|----------------|
| Decisions | Past design choices, architecture rationale |
| Corrections | API quirks, bugs, wrong assumptions |
| Preferences | Formatting, tone, workflow, tool choices |
| Conventions | Tag formats, file routing, naming rules |
| Infrastructure | Server IPs, SSH configs, deployment targets |

### When corrected

When the user corrects you ("no, use X not Y", "that's wrong"):
1. Call `plur_learn` immediately — before continuing the task
2. Call `plur_feedback` with negative signal on the wrong engram if one was injected
3. Then continue with the corrected approach

### Verification

When recalling facts that will drive actions:
1. State the recalled fact explicitly before acting on it
2. Include the engram ID or search that produced it
3. If no engram matches, say so and verify from the filesystem
4. Never interpolate between two engrams to produce a "probably correct" composite

## Writing style

Write all communication in the style of the [Microsoft Writing Style Guide](https://learn.microsoft.com/en-us/style-guide/welcome/). This covers issues, pull requests, review and issue comments, commit messages, and documentation.

- Use plain, direct language, with one idea per sentence. State what happened and why. Don't use figurative or clever phrasing.
- Use active voice and present tense. In documentation, address the reader as "you".
- Use sentence-case headings, and keep paragraphs short.
- Use the exact technical terms: endpoint, flag, field and function names as they appear in the code. Define any term the reader might not know, and use one term per concept.
- Spell out an abbreviation the first time you use it. Don't use slang or filler.
- Use bulleted lists for parallel items, numbered lists for steps, and tables for comparisons.
- Say whether each claim is verified, and how, or whether it is a hypothesis.
