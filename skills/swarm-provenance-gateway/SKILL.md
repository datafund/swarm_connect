---
name: swarm-provenance-gateway
description: Call the Provenance Gateway REST API directly to verify a notary-signed receipt, buy a Swarm postage stamp, upload and download data, and pay with x402 within a set limit; use it when you work with the gateway over HTTP without the SDK, CLI or MCP server.
---

# Provenance Gateway REST API

The Provenance Gateway is a FastAPI service in front of a Swarm Bee node. It sells postage stamps, stores and returns data, adds an optional notary signature to uploads, and takes payment with the x402 protocol. This skill covers calling it with plain HTTP (for example `curl`).

| | Production | Staging |
|---|---|---|
| URL | `https://provenance-gateway.datafund.io` | `https://provenance-gateway.dev.datafund.io` |
| x402 network | `base` (Base mainnet) | `base-sepolia` (test USDC) |

## Status

- This toolkit is **alpha** software. There are no guarantees, and refunds should not be expected. Spend small amounts, and test on the staging gateway or the free tier first.
- Payments on the production gateway are **real USDC on Base mainnet**.
- On-chain anchoring uses the DataProvenance contract on **Base Sepolia, a testnet**. Testnet gas has no monetary value, and a testnet has no guarantee that it or its records will last. No DataProvenance contract is deployed on Base mainnet yet, so do not present an anchor as a permanent mainnet record.
- Swarm keeps data only while its postage stamp is valid. A new stamp bought with the default settings lasts about 25 hours. The expiry time is an estimate at the current storage price, and a stamp from the gateway's pool has whatever validity it has left. After the stamp expires, the data may no longer be retrievable.

See the [alpha notice](../../ALPHA_NOTICE.md). To confirm the network of any gateway before you pay, read `network` and `asset` from `GET /api/v1/pricing`.

## Regulations

Provenance records are evidence: a content hash, a time, a signer, and links between versions of the data. Such records can help an organization document where data came from and how it was prepared. Some EU rules ask for this kind of documentation. Examples:

- The EU AI Act (Regulation (EU) 2024/1689). Article 10(2) asks for data governance practices for the training data of high-risk AI systems, including the origin of the data and how it was prepared. Article 53(1)(d) asks providers of general-purpose AI models to publish a sufficiently detailed summary of the content used for training.
- The EU Data Act (Regulation (EU) 2023/2854), on fair access to and use of data, including data from connected products and related services. Article 33(1)(a) asks participants in data spaces to describe their datasets, including how the data was collected.

Using this toolkit does not make anyone compliant with these or other laws, and this skill is not legal advice. Do not tell the user that it does.

**Personal data.** Do not upload personal data without the user's explicit decision. Content on Swarm cannot be deleted on request. It stays retrievable until its stamp expires, and copies can remain after that. This makes it hard to meet the right to erasure in the GDPR (Regulation (EU) 2016/679, Article 17). An on-chain anchor stores only a hash, not the data, and the hash cannot be removed from the chain. Under the GDPR, a hash of personal data is generally still personal data, because anyone who holds the original data can link the hash to it (Article 4(5) and Recital 26; EDPB Guidelines 02/2025 on blockchain, paragraph 52).

## Safe defaults

Follow these rules in every session:

1. Start with verification (step 1). It needs no wallet and no payment.
2. Then use the free tier (`X-Payment-Mode: free`) or the staging gateway.
3. Never spend without the user's explicit approval of the amount. Spending means an x402 payment, a stamp purchase or any on-chain transaction. Show the price from `GET /api/v1/pricing` or from the 402 first.
4. Always set a payment cap in your client and refuse any 402 above it. The gateway has no cap of its own for you.
5. Never put a private key in a command line, in a file in a repository or in the conversation. Read it from an environment variable (the samples use `X402_PRIVATE_KEY`) that the user sets outside the conversation.

## Step 1: verify a receipt

A receipt is a JSON document uploaded with `sign=notary`. The gateway adds an entry to its `signatures` array with `type` `"notary"`, `signer`, `timestamp`, `data_hash`, `signature`, `hashed_fields` (`["data"]`) and `signed_message_format` (`"{data_hash}|{timestamp}"`). `data_hash` is the SHA-256 hex of the `data` field serialized with Python `json.dumps(data, sort_keys=True, separators=(",", ":"))`. The signature is an EIP-191 `personal_sign` of the text `<data_hash>|<timestamp>`.

The gateway has no verify endpoint. Download the receipt (downloads are free) and check it yourself. You need Python 3 and `pip install eth-account`.

<!-- TODO(datafund/provenance#33): replace <REFERENCE> with the published demo receipt. -->
```bash
python3 - https://provenance-gateway.datafund.io <REFERENCE> <<'EOF'
import hashlib, json, sys, urllib.request
from eth_account import Account
from eth_account.messages import encode_defunct

gw, ref = sys.argv[1], sys.argv[2]
doc = json.load(urllib.request.urlopen(f"{gw}/api/v1/data/{ref}"))
notary = json.load(urllib.request.urlopen(f"{gw}/api/v1/notary/info"))
sig = [s for s in doc["signatures"] if s.get("type") == "notary"][-1]  # the most recent
canonical = json.dumps(doc["data"], sort_keys=True, separators=(",", ":")).encode("utf-8")
signature = sig["signature"] if sig["signature"].startswith("0x") else "0x" + sig["signature"]
recovered = Account.recover_message(
    encode_defunct(text=f"{sig['data_hash']}|{sig['timestamp']}"), signature=signature)
print(json.dumps({
    "hash_ok": hashlib.sha256(canonical).hexdigest() == sig["data_hash"],
    "signature_ok": recovered.lower() == sig["signer"].lower(),
    "signer_is_current_notary": sig["signer"].lower() == (notary.get("address") or "").lower(),
    "timestamp": sig["timestamp"],
}))
EOF
```

The script checks the last notary signature in the array, as the gateway's own verifier does. A verified receipt prints `"hash_ok": true`, `"signature_ok": true` and `"signer_is_current_notary": true`, with the signing time in `timestamp`. A `false` in `hash_ok` means the `data` field changed after signing. If only `signer_is_current_notary` is `false`, the document may predate a notary key rotation: `GET /api/v1/notary/info` returns only the current `address`, so compare `signer` with the previous notary addresses the operator publishes. See [Verifying signatures](../../docs/notary-guide.md#verifying-signatures).

## Check prices without paying

`GET /api/v1/pricing` is free and never returns 402. When `x402_enabled` is `true`, it returns `x402_enabled`, `currency`, `network`, `asset`, `pay_to`, `min_price_usd`, `free_tier` and `quotes`. When it is `false`, nothing is charged and the response has only `x402_enabled` and an empty `quotes`.

```bash
curl -s "https://provenance-gateway.datafund.io/api/v1/pricing?size=small&duration_hours=25&upload_bytes=4096&redundancy=2"
```

Each quote (`stamp_purchase`, `data_upload`, and `pool_acquire` or `bandwidth_credit` when the gateway enables them) has `method`, `path`, `price_usd`, `amount` and `description`. `amount` is the price in USDC smallest units (6 decimals, so `"10000"` is $0.01). `max_amount_required` carries the same value and is deprecated. Set `upload_bytes` to the size of the whole multipart request body. Prices follow the chain price, so a quote is current, not guaranteed.

## Buy a stamp and upload with the free tier

Send `X-Payment-Mode: free` on a paid route to use the free tier. The limit is 3 requests per minute per client on both hosted gateways; above it you get `429`. Free-tier responses carry `X-Payment-Mode: free-tier` and `X-RateLimit-Limit`, `X-RateLimit-Remaining` and `X-RateLimit-Reset`.

A free-tier stamp is shared: anyone can upload to it. Do not use it for data that must stay under your control.

```bash
GW=https://provenance-gateway.dev.datafund.io
curl -s -X POST "$GW/api/v1/stamps/" -H "X-Payment-Mode: free" \
     -H "Content-Type: application/json" -d '{"size": "small", "duration_hours": 25}'
```

- The body takes `size` (`small`, `medium` or `large`) or `depth` (16 to 32), and `duration_hours` (at least 24, default 25). An optional `label` (up to 100 characters) appears in public stamp listings, so put nothing identifying in it.
- Success is **201** with `batchID`, `message` and `expires_at`. A paid purchase can also answer **202** `PURCHASE_PENDING`, without a `batchID` (see [Handle a 402](#handle-a-402-x402)). Never treat a 2xx as a failure.
- A new stamp is not usable at once. Poll `GET /api/v1/stamps/{batchID}` until `usable` is `true`.

Upload as `multipart/form-data` with the content in a field named `file`:

```bash
curl -s -X POST "$GW/api/v1/data/?stamp_id=<BATCH_ID>&sign=notary" \
     -H "X-Payment-Mode: free" -F "file=@receipt.json"
```

- Query parameters: `stamp_id` (required, 64 hex characters), `content_type` (default `application/json`), `redundancy` (0 to 4, default 2), `deferred` (default `false`), `validate_stamp` (default `false`), `include_timing` (default `false`) and `sign`.
- `sign=notary` adds the notary signature. The file must be a JSON object with a `data` field, and can have a `signatures` array. Other content gets `400 INVALID_DOCUMENT_FORMAT`. Check `GET /api/v1/notary/info` first: `available` must be `true`.
- Success returns `reference`, `message` and `expires_at`, the stamp's estimated expiry (see [Status](#status)). Extend the stamp to keep the data longer.

## Download

```bash
curl -s "$GW/api/v1/data/<REFERENCE>" -o out.bin
```

Downloads are always free and need no headers. `GET /api/v1/data/{reference}/json` returns the data base64-encoded in JSON instead. To verify a notary-signed document, use step 1.

## Handle a 402 (x402)

A paid route without a payment header and without `X-Payment-Mode: free` answers **402**. The x402 v1 body is at the top level (and a copy under `detail`):

- `x402Version` (`1`), `error`, `accepts`, and `freeTier` when the gateway has the free tier on. `freeTier.requestsRemaining` tells you whether a free-tier request would be accepted now; at `0`, a request with `X-Payment-Mode: free` gets `429`.
- Each `accepts` entry has `scheme` (`exact`), `network`, `maxAmountRequired`, `resource`, `description`, `payTo`, `maxTimeoutSeconds` (300), `asset` and `extra` (the EIP-712 domain `name` and `version` of the USDC contract).
- When the gateway accepts x402 v2, the 402 also has a `PAYMENT-REQUIRED` header: base64 JSON of the v2 offer, with a CAIP-2 `network` (for example `eip155:8453`) and `amount`. `GET /health` lists the accepted versions in `x402.versions`.

What you do with a 402:

1. Compare the price (`maxAmountRequired`, USDC smallest units) with your cap. Above the cap, stop. Below it, still get the user's approval of the amount.
2. Check that `network` and `asset` are the chain you mean to pay on. A key you think of as testnet-only pays real USDC when a mainnet gateway asks.
3. Sign an EIP-3009 USDC authorization for exactly that offer, with an x402 client library, right before you send it. Leave at least 120 seconds of validity when it reaches the gateway. Gateways that enforce this answer a shorter one with `402 PAYMENT_AUTHORIZATION_EXPIRES_TOO_SOON` (not charged).
4. Retry the same request with the payment in `X-PAYMENT` (v1) or `PAYMENT-SIGNATURE` (v2). Never send both: that is `400 PAYMENT_HEADER_CONFLICT`. Sign a new payment for each new request. Resend the same payment header only when the gateway's error message tells you to (for example `503 PAYMENT_STATE_UNAVAILABLE`, or `502 PAYMENT_SETTLEMENT_UNAVAILABLE` without an `Idempotency-Key`), and never send the same header in parallel.
5. A paid success carries `X-Payment-Mode: paid`, `X-Payment-Transaction` and the receipt in `X-PAYMENT-RESPONSE` (v1) or `PAYMENT-RESPONSE` (v2).

The client libraries and runnable samples are in the [x402 client integration guide](../../docs/x402-client-integration.md) and [`docs/samples/`](../../docs/samples/). The Python sample caps each payment with `--max-usd` (default 0.10) and the run with `--max-total-usd` (default 0.25), reads the key from `X402_PRIVATE_KEY` and signs only for USDC on `--network` (default `base-sepolia`).

Send an `Idempotency-Key` (a UUID per operation) on every paid POST. After a timeout, retry with the same key, the same request and a newly signed payment. A paid stamp purchase can take more than a minute, so set client timeouts of about 180 seconds. A **202** with `code` `PURCHASE_PENDING` means the payment was collected and the batch is still on its way. Do not pay again: list `GET /api/v1/stamps/?wallet=<your address>` and look for its `label`, or retry with the same key.

`502 PAYMENT_SETTLEMENT_UNAVAILABLE` and `502 PAYMENT_SETTLEMENT_UNKNOWN` mean you may have been charged. Do not sign a new payment from such a response. Do this instead:

1. Check on-chain whether the authorization's nonce (`detail.nonce`) was used, for example with the USDC contract's `authorizationState(payer, nonce)`.
2. If it was used, the payment was collected. Do not pay again. Report it, with the nonce, to the gateway's support contact: the `support_contact` field on gateways whose `GET /` answer has one; otherwise the feedback contact in the [README](../../README.md).
3. If it was not used, the facilitator can still submit it. Wait until its `validBefore` has passed (at most `maxTimeoutSeconds` after you signed it), or cancel it on-chain with EIP-3009 `cancelAuthorization`. Only then pay again, with a **new** `Idempotency-Key` and a newly signed payment. The old key cannot complete: every retry with it gets `409` (not charged), and it stays taken for 24 hours.

Apply the same three steps whenever the outcome of a payment is unknown: a `409 PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN` or `409 IDEMPOTENCY_KEY_SETTLEMENT_UNKNOWN`, a `500` without a JSON `code` to a paid request, a request that was cut off without an answer and that you cannot retry with the same `Idempotency-Key`, and a `402` saying the authorization was already used. The guide lists every case.

## Upload to your own stamp with an owner proof

You need Python 3 and `pip install eth-account requests`. A stamp bought with an x402 payment belongs to the paying wallet (`accessMode` `"owned"`). Only that wallet may upload to it. Either pay for each upload from that wallet, or send an owner proof with the free tier:

- `X-Owner-Timestamp`: the current unix time in seconds. It must be within 5 minutes of the gateway's clock.
- `X-Owner-Signature`: an EIP-191 `personal_sign`, with the private key of the wallet that paid for the stamp, of the text `swarm-connect-owner-upload:<stamp_id in lowercase>:<timestamp>`.

```python
import os, time, requests
from eth_account import Account
from eth_account.messages import encode_defunct

stamp_id = "<BATCH_ID>".lower()
ts = int(time.time())
message = f"swarm-connect-owner-upload:{stamp_id}:{ts}"
signature = Account.sign_message(
    encode_defunct(text=message), private_key=os.environ["X402_PRIVATE_KEY"]).signature.hex()
r = requests.post(
    f"https://provenance-gateway.datafund.io/api/v1/data/?stamp_id={stamp_id}&sign=notary",
    headers={"X-Payment-Mode": "free", "X-Owner-Timestamp": str(ts), "X-Owner-Signature": signature},
    files={"file": ("receipt.json", open("receipt.json", "rb"))})
r.raise_for_status()
print(r.json()["reference"])
```

Success returns `reference`, `message` and `expires_at`.

- Each proof buys one upload. Sign a new one for every upload, and after a gateway restart.
- The proof is a bearer credential for one upload to that stamp. Send it only over HTTPS. Do not log or share it.
- `401 OWNER_PROOF_INVALID`: the proof is malformed, stale, in use or already used. `403 STAMP_OWNERSHIP_DENIED`: the proof is valid, but the signer does not own the stamp.
- The same headers work on `POST /api/v1/data/manifest`.

## Errors

Every error has `code` and `message` at the top level, next to `detail`. Branch on `code`. The codes are in [docs/error-codes.md](../../docs/error-codes.md).

## More

- [README](../../README.md): endpoints and configuration.
- [Notary guide](../../docs/notary-guide.md), [x402 client integration](../../docs/x402-client-integration.md), [stamp pool guide](../../docs/stamp-pool-guide.md).
- The interactive API reference is at `/docs` on each gateway, and the OpenAPI schema at `/api/v1/openapi.json`.
