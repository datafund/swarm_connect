# Chunk Forwarding Guide (pre-stamped uploads + prepaid bandwidth)

**Flow A** lets a client that **controls its own postage stamp** (e.g. an AI agent) upload **pre-stamped chunks** through the gateway. The client stamps each chunk locally; the gateway is a thin forwarder to the Bee node's `POST /chunks`. The client's postage batch pays for **storage**; the gateway bills only for **bandwidth**.

> The client must own a postage batch it can sign with. It can buy one itself on Gnosis, or (future, Flow B / #225) have the gateway create a batch owned by the client's address.

---

## Operator guide

### Enabling

The feature is **off by default**. The router is always mounted but returns `404` until enabled.

| Variable | Default | Purpose |
|----------|---------|---------|
| `CHUNK_UPLOAD_ENABLED` | `false` | Master switch for the whole feature. |
| `CHUNK_UPLOAD_MAX_BYTES_PER_REQUEST` | `4104` | Hard cap per chunk body (8-byte span + 4096 payload). |
| `CHUNK_UPLOAD_FREE_TIER_ENABLED` | `true` | Allow free uploads within a daily quota. |
| `CHUNK_UPLOAD_FREE_TIER_MB_PER_DAY` | `100` | Free bytes per IP per UTC day. |
| `X402_BANDWIDTH_USD_PER_GB` | `0.10` | Price per GB used to convert a top-up payment into credit. |
| `BANDWIDTH_CREDIT_MIN_TOPUP_MB` | `100` | Minimum top-up so one payment clears the price floor. |
| `BANDWIDTH_CREDIT_STATE_FILE` | `data/bandwidth_credit.json` | Prepaid-credit ledger persistence. |

Billing is governed by the global `X402_ENABLED`:

- **Pure forwarder (unmetered)** — `CHUNK_UPLOAD_ENABLED=true`, `X402_ENABLED=false`. Anyone with a valid pre-stamped chunk can upload; no payment, no credit, no quota.
- **Paid + free** — `CHUNK_UPLOAD_ENABLED=true`, `X402_ENABLED=true`, `CHUNK_UPLOAD_FREE_TIER_ENABLED=true`. Clients either top up bandwidth credit or use the free daily quota.
- **Paid only** — as above with `CHUNK_UPLOAD_FREE_TIER_ENABLED=false`. Free requests get `402`.
- **Disabled** — `CHUNK_UPLOAD_ENABLED=false`. The endpoints return `404`.

These compose independently of the stamp/data x402 free tier (`X402_FREE_TIER_*`).

### Rate limiting and body size

The global per-IP limit (`RATE_LIMIT_PER_MINUTE` + `RATE_LIMIT_BURST`, default 60 + 10 a minute) applies to chunk uploads, with one exception: with x402 on, an upload to `POST /api/v1/chunks/` (that exact path) that presents an `X-Bandwidth-Credit-Token` whose balance is at least its declared `Content-Length` (at least 1 byte when it declares none), and is not on the free path, is not counted when it is billed. Prepaid credit bounds those. The check is two in-memory lookups; it neither debits nor reads the body (#696).

Each such upload takes a slot in a separate per-IP budget, the same size as the global limit, before it runs; when no slot is free it gets `429` without reaching Bee. A billed upload gives its slot back once it is answered. One that ends without being billed (refused, for example a malformed stamp, or not accepted by Bee, `502`), or that fails or is cut off, keeps it for the rest of the window. The budget is separate from the address's budget for other requests. Because the slot is taken before the upload runs, concurrent requests cannot go over it.

The trade-off: one address can have at most that many credit-token uploads in flight at once (70 at the defaults). Uploads beyond that get `429` even when they would have been billed; retry them after `Retry-After`, or keep fewer uploads in flight.

Everything else counts against the global limit: no token, an unknown or rotated token, a balance too low for the declared length, and every free-path upload (`X-Payment-Mode: free`). A free-path client is therefore held to the global per-IP rate, about 70 chunks a minute at the defaults (roughly 290 KB a minute of 4104-byte chunks), as well as its daily byte quota. With x402 off every chunk upload counts.

The handler does not buffer the body past the limit plus one part (below). A `Content-Length` over `CHUNK_UPLOAD_MAX_BYTES_PER_REQUEST` is refused with `413 CHUNK_TOO_LARGE` before any of the body is read. Without a `Content-Length` (chunked transfer encoding), the body is read as the server delivers it and reading stops at the first part that takes the total over the limit, so the gateway holds at most the limit plus that one part. The part size is the ASGI server's choice, not the gateway's. Uvicorn, with either of its HTTP parsers (httptools, which the lock file installs and uvicorn picks by default, or h11), hands over everything it has buffered since the previous read and stops reading from the socket once that buffer passes 64 KiB (`HIGH_WATER_LIMIT`), so with uvicorn one part is at most 64 KiB plus one socket read. That bound is per in-flight request, on top of whatever the server itself buffers per connection. The size check comes before any credit debit or free-quota use.

### How billing works

- A chunk upload carries **no per-request payment**. Only the top-up does.
- `POST /api/v1/chunks/credit?mb=N` is x402-protected: the client pays once (priced from `mb` at `X402_BANDWIDTH_USD_PER_GB`), credit is bound to the **verified x402 payer wallet**, and a **bearer token** is returned.
- Each `POST /api/v1/chunks/` presents that token (`X-Bandwidth-Credit-Token`); the chunk's byte length is debited (atomic; refunded if the Bee forward fails).
- The free tier debits a per-IP daily byte quota instead.

### Monitoring

Exposed on `/metrics` (scraped by Alloy → Grafana Cloud automatically once deployed):

- `gateway_chunk_uploads_total{status, mode}`, `gateway_chunk_upload_bytes_total`
- `gateway_bandwidth_topups_total{status}`, `gateway_bandwidth_topup_bytes_total`
- `gateway_bandwidth_credit_accounts`, `gateway_bandwidth_credit_bytes_total`
- `gateway_info{...,chunk_upload_enabled}`

Dashboard panels are tracked separately (#234).

### Local end-to-end testing

Against a local Bee node, run the gateway as a pure forwarder and point the live test suite at it:

```bash
SWARM_BEE_API_URL=http://localhost:1633 CHUNK_UPLOAD_ENABLED=true \
    X402_ENABLED=false PORT=8011 python run.py

CHUNK_LIVE_GATEWAY_URL=http://127.0.0.1:8011 \
    python -m pytest tests/test_chunks_live.py -v
```

`tests/test_chunks_live.py` sends real chunks through the gateway to Bee and asserts validation, forwarding, error surfacing, **and a full signed round-trip** (Bee accepts → `201` → chunk reads back byte-for-byte). It skips when `CHUNK_LIVE_GATEWAY_URL` is unset, so the normal `pytest tests/` run stays hermetic.

The round-trip mints a **real** stamp without any private key by using the Bee node's `POST /envelope/{address}` endpoint (the node signs a presigned stamp with a batch it owns); `tests/tools/swarm_stamp.py` computes the Swarm BMT chunk address, fetches the envelope, and marshals the 113-byte `Swarm-Postage-Stamp`. This validates the **gateway + Bee** path locally. The **production agent flow** — the client signs with *its own* key against a client-owned batch (e.g. `Cafe137/chunkstorm` or bee-js `Stamper`) — requires creating a batch with the client's address as owner on Gnosis and is covered by the Flow B spike (#226).

---

## Client guide

### 1. Have a postage batch you own

You need a postage batch whose **owner key you control**, so you can sign stamps Bee will accept. (Buy one on Gnosis yourself, or use Flow B once available.)

### 2. Stamp chunks locally

Split the payload into Swarm chunks (≤ 4096 bytes of data, with the 8-byte span), compute each chunk address (BMT), and produce a **marshaled postage stamp** per chunk — 113 bytes hex: `batchID[0:32] + index[32:40] + timestamp[40:48] + signature[48:113]`, signed by the batch owner key. A Swarm SDK (e.g. `bee-js`) does this for you.

### 3. (If billing is on) top up bandwidth credit

```bash
# Pay once via x402 for, say, 100 MB of bandwidth. Returns a bearer token.
curl -X POST "$GATEWAY/api/v1/chunks/credit?mb=100" \
     -H "X-PAYMENT: <x402 payment payload>"
# -> { "address": "0x..", "token": "<credit-token>", "credited_bytes": 100000000, "balance_bytes": ... }
```

### 4. Upload chunks

```bash
# Paid: spend prepaid credit
curl -X POST "$GATEWAY/api/v1/chunks/" \
     -H "Content-Type: application/octet-stream" \
     -H "Swarm-Postage-Stamp: <226-hex marshaled stamp>" \
     -H "X-Bandwidth-Credit-Token: <credit-token>" \
     --data-binary @chunk.bin
# -> { "reference": "...", "bytes_charged": 4104, "credit_balance_bytes": ... }

# Free tier (within daily quota)
curl -X POST "$GATEWAY/api/v1/chunks/" \
     -H "Swarm-Postage-Stamp: <stamp>" \
     -H "X-Payment-Mode: free" \
     --data-binary @chunk.bin

# Deferred (faster response, async network sync)
curl -X POST "$GATEWAY/api/v1/chunks/?deferred=true" ...
```

Default is **non-deferred** (direct upload): the gateway answers once the chunk has reached the network. On Bee 2.8.4 and later a direct upload can also fail with `502 UPLOAD_SYNC_FAILED` when Bee could not get enough network nodes to confirm storage, or with `502 UPLOAD_TIMEOUT` when Bee did not answer within 60 seconds. Retry later, or use `deferred=true`, which does not wait for that confirmation.

With `deferred=true` the gateway answers as soon as the Bee node has stored the chunk, and the node syncs it to the network afterwards; a later sync failure is not reported back to you. For a deferred chunk the gateway creates a Bee tag, sends it with the chunk, and deletes it afterwards, because Bee defers a pre-stamped chunk only when a tag is sent. If the tag cannot be created, the chunk is not sent, nothing is charged, and you get `502` (Bee error), `503 BEE_BUSY` (the gateway's Bee node is busy; retry after `Retry-After`) or `500` (Bee answered without a tag id). The gateway does not verify your stamp — an invalid stamp fails at the Bee node (`502` from the gateway).

### Error reference

| Status | `code` | Meaning |
|--------|--------|---------|
| 404 | — | Feature disabled (`CHUNK_UPLOAD_ENABLED=false`). |
| 400 | `MISSING_STAMP` / `INVALID_STAMP` / `EMPTY_CHUNK` | Bad/absent stamp header or empty body. |
| 413 | `CHUNK_TOO_LARGE` | Body exceeds `CHUNK_UPLOAD_MAX_BYTES_PER_REQUEST` (refused from `Content-Length` before the body is read). |
| 402 | `CREDIT_REQUIRED` / `INVALID_CREDIT_TOKEN` / `INSUFFICIENT_CREDIT` | Missing/unknown/rotated token, or balance too low — top up. |

**Rotating the token.** Tokens do not expire. If one may have leaked, `POST /api/v1/chunks/token/rotate` with the current token in `X-Bandwidth-Credit-Token` returns a new one and revokes the old one immediately. If someone else rotated it first (your token now gets `INVALID_CREDIT_TOKEN`), top up with `POST /api/v1/chunks/credit?mb=N&rotate_token=true`: the payment proves you control the wallet, and you get a fresh token that nobody else has. A plain top-up returns the account's *current* token.
| 402 | `FREE_TIER_DISABLED` | Free mode requested but disabled. |
| 429 | `FREE_QUOTA_EXCEEDED` | Daily free quota exhausted — top up for more. |
| 429 | `RATE_LIMIT_EXCEEDED` | Global per-IP rate limit. Applies to every chunk upload that does not present a credit token with enough balance, the free path included, and to credit-token uploads when one address has the limit's worth in flight or ended unbilled in the window. Wait `Retry-After` seconds. |
| 502 | — | Bee rejected the chunk (often an invalid stamp) or is unavailable; any debit is refunded. |
| 502 | `UPLOAD_SYNC_FAILED` | Bee answered "could not sync chunk" (Bee 2.8.4+): not enough network nodes confirmed storage. Retry later, or use `deferred=true`. The debit is handled as in the row above. |
| 502 | `UPLOAD_TIMEOUT` | Bee took the chunk but did not answer within 60 seconds. The chunk may or may not be stored. The debit is handled as in the row above. |
