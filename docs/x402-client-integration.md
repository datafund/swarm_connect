# x402 Client Integration Guide

This document describes how to integrate x402 payment support into CLI tools and MCP servers that interact with the Swarm Connect gateway.

> ⚠️ **Real money.** The hosted gateway at `provenance-gateway.datafund.io` charges real USDC on Base mainnet. The software is alpha: there are no guarantees and refunds should not be expected. Spend small amounts, set a per-payment cap in your client, and test on staging (`provenance-gateway.dev.datafund.io`, see [Testing without real money: staging](#testing-without-real-money-staging)) or the free tier first. See the [alpha notice](../ALPHA_NOTICE.md). Feedback and problem reports: info@datafund.io (a feedback contact, not a refund contact).

> **Data retention.** What you pay for is a stamp with a limited lifetime, not permanent storage. Upload and stamp responses include `expires_at`; after that, data can disappear unless the stamp is extended. See the [alpha notice](../ALPHA_NOTICE.md).

## Protocol Version

**The gateway accepts x402 v1 and v2 (both hosted gateways).** A self-hosted gateway accepts v1 only unless its operator enables v2 (`X402_PROTOCOL_VERSIONS`); `GET /health` lists the accepted versions under `x402.versions`. v1 is described first, v2 below.

Key v1 characteristics:
- Uses string network identifiers: `"base-sepolia"`, `"base"` (not CAIP-2 format like `eip155:84532`). This holds also when the operator configured the gateway with the CAIP-2 id: v1 output always carries the v1 name
- Response includes `"x402Version": 1`
- Payment scheme: `"exact"` with EIP-3009 `transferWithAuthorization`
- Asset: USDC on Base chain

Clients should check the `x402Version` field in 402 responses to confirm compatibility.

### x402 v2 (both hosted gateways; opt-in on a self-hosted one)

An operator can also accept x402 v2 (`X402_PROTOCOL_VERSIONS`; `GET /health` lists the accepted versions under `x402.versions`). Then:

- Send the v2 payment base64-encoded in `PAYMENT-SIGNATURE` (never together with `X-PAYMENT`). Its `accepted` must be the gateway's offer copied unchanged, with the CAIP-2 network (`eip155:84532`, `eip155:8453`) and `amount` equal to the v1 offer's `maxAmountRequired`. Any difference, even `00020000` for `20000` or another letter case in an address, is refused with 402 `PAYMENT_OFFER_MISMATCH` before anything is charged.
- Only `exact` with EIP-3009 is accepted. Permit2 is refused with 402 `PAYMENT_METHOD_UNSUPPORTED`.
- The receipt comes in `PAYMENT-RESPONSE` (base64 JSON `SettleResponse`) instead of `X-PAYMENT-RESPONSE`.
- An `Idempotency-Key` retry must use the same version as the first request. Otherwise it gets 409 `IDEMPOTENCY_KEY_VERSION_MISMATCH` and is not charged.
- Every 402 that offers a payment carries the `PAYMENT-REQUIRED` header: standard base64 of the compact JSON x402 v2 `PaymentRequired` (`x402Version` 2, `error`, `resource` with `url`, `description` and `mimeType`, and `accepts`). `@x402/core` clients read it before the body, and pay its offer in `PAYMENT-SIGNATURE`. Decode it with `JSON.parse(atob(value))`, or `decodePaymentRequiredHeader` from `@x402/core/http`. Its `accepts` are the body's offers in v2 form: the CAIP-2 `network` and `amount` instead of `maxAmountRequired`. Copy the offer unchanged into `accepted`. The header is readable cross-origin (CORS exposes it).
- With `1,2` the JSON body stays the x402 v1 Payment Required body, so a v1 client keeps working unchanged. With `2` alone the body is the JSON copy of the v2 `PaymentRequired` (`x402Version` 2), plus `code`, `message` and the other fields, at the top level and under `detail`.
- A 402 without the header, while `/health` lists 2, means the offer could not be put in a header: it would exceed 8192 characters, or it cannot be expressed in x402 v2 (the operator sees `reason="too_large"` or `reason="invalid"` in `gateway_x402_payment_required_header_failures_total`). Such a 402 always keeps the v1 body, also with `X402_PROTOCOL_VERSIONS=2`, so a v1 client can still pay it.
- `@x402/core` 2.30.0's `x402Client` refuses any payment over $1 by default (`spendControls.maxAmountPerPayment`). Larger stamp purchases need that limit raised in the client. The provenance SDK sets its own cap.

An `X-PAYMENT` must carry `x402Version: 1`. Any other value is refused with 400 `PAYMENT_HEADER_INVALID`.

## Overview

When the gateway has `X402_ENABLED=true`, protected endpoints require payment via the x402 protocol. Clients must:

1. Detect HTTP 402 responses
2. Parse payment requirements
3. Sign a payment authorization
4. Retry with `X-PAYMENT` header
5. Treat any **2xx** as success. `POST /api/v1/stamps/` answers **201 Created**, and uploads answer 200. A client that checks only for 200 treats a successful purchase as a failure and may pay a second time.

Runnable versions of the samples in this guide are in [`docs/samples/`](samples/):

| Sample | What it does |
|--------|--------------|
| [`x402_client.py`](samples/x402_client.py) | Python: buy a stamp, upload, download. Free tier, or `--paid` with the `x402` SDK |
| [`x402_client.mjs`](samples/x402_client.mjs) | The same in Node.js (18+). `--paid` uses the `x402` npm package |
| [`x402_curl.sh`](samples/x402_curl.sh) | curl + jq: show the 402, then the free-tier round trip |

## Protected Endpoints

These endpoints require payment (when x402 is enabled and free tier exhausted):

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/v1/stamps/` | Purchase postage stamps |
| POST | `/api/v1/data/` | Upload data to Swarm |
| POST | `/api/v1/data/manifest` | Upload TAR as manifest |
| PATCH | `/api/v1/stamps/{id}/extend` | Top up an existing batch, priced at the batch's own depth |

An extend of a batch the gateway's Bee node does not list gets `404` before
any `402`: there is nothing to sign, and an `X-PAYMENT` or
`X-Payment-Mode: free` sent with it is neither verified nor counted. If the
gateway cannot reach its Bee node for that lookup, it answers `503` (not
`404`, since it cannot tell) before any offer; retry later.

**Free endpoints** (never require payment):
- `GET /api/v1/stamps/` - List stamps
- `GET /api/v1/stamps/{id}` - Get stamp details
- `GET /api/v1/data/{ref}` - Download data

## HTTP 402 Response Format

When payment is required, the gateway returns a 402 whose body is the x402
payment request. **Where the body sits depends on the gateway version:**

- The x402 v1 spec puts `x402Version`, `accepts`, `error` and `freeTier` at the **top level** (shown below). Standard x402 clients read it there.
- Current gateway releases nest the same object under `detail`: `{"detail": {"x402Version": 1, "accepts": [...], ...}}`.

Read the top level first and fall back to `detail`. That works with both:

```python
body = response.json()
accepts = body["accepts"] if "accepts" in body else body["detail"]["accepts"]
```

The spec shape:

```http
HTTP/1.1 402 Payment Required
Content-Type: application/json

{
  "x402Version": 1,
  "accepts": [
    {
      "scheme": "exact",
      "network": "base-sepolia",
      "maxAmountRequired": "10000",
      "resource": "http://gateway.example.com/api/v1/stamps/",
      "description": "Stamp purchase",
      "payTo": "0x1234567890abcdef1234567890abcdef12345678",
      "maxTimeoutSeconds": 300,
      "asset": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
      "extra": {
        "name": "USDC",
        "version": "2"
      }
    }
  ],
  "error": "Payment required. Use X-PAYMENT header for paid access or X-Payment-Mode: free for free tier.",
  "freeTier": {
    "available": true,
    "requestsRemaining": 3,
    "requestsLimit": 3,
    "windowSeconds": 60,
    "instruction": "Add header 'X-Payment-Mode: free' to use free tier"
  }
}
```

### Key Fields

| Field | Description |
|-------|-------------|
| `maxAmountRequired` | Price in smallest units (USDC has 6 decimals, so 10000 = $0.01) |
| `network` | Blockchain network (`base-sepolia` for testnet, `base` for mainnet) |
| `payTo` | Gateway's receiving wallet address |
| `asset` | USDC contract address on the network |
| `extra` | EIP-712 domain `name` and `version` of that USDC contract. Build the signing domain from these, never from a constant: the name is `"USDC"` on `base-sepolia` but `"USD Coin"` on `base` |

The price is at least the gateway's minimum (`X402_MIN_PRICE_USD`, $0.01 by
default), so sign exactly `maxAmountRequired`, never less.

An upload's price covers the request body plus the parity chunks Bee adds at
the upload's `redundancy` level (default 2). A higher level costs more once the
price is above the minimum. To learn the price before you upload, call
`GET /api/v1/pricing?upload_bytes=<body size>&redundancy=<level>`. Read each
quote's `amount`; its `max_amount_required` is the same value and is deprecated.
`GET /health` lists the x402 versions the gateway accepts in `x402.versions`
(`[1, 2]` on both hosted gateways).

**Authorization lifetime (#646).** Sign the payment right before you send
it, and set the EIP-3009 `validBefore` to the signing time plus the offer's
`maxTimeoutSeconds` (300), and `validAfter` to a time before signing (or `0`).
The x402 Python SDK 1.0.0 does exactly this (`validAfter` 60 s before
signing), and so does the `@x402/evm` client, as read in its 2.17.0 source:
`validAfter` `0` and `validBefore` signing time plus `maxTimeoutSeconds`
(2.5.0 sets `validAfter` 600 s before signing). `validAfter` and
`validBefore` must be JSON strings holding a uint256 in decimal (0 to
2^256 − 1, at most 78 digits). In an x402 v1 `X-PAYMENT`, a value that is not
a JSON string (a number, for example) makes the header unreadable: the
existing `402` "Invalid X-PAYMENT header format". A string that is not such a
decimal (hex, a sign, spaces, empty, too long or too large) is
`400 PAYMENT_HEADER_INVALID` in both versions. Nothing is charged in either
case. The gateway refuses, before any work and without
charging, an authorization with less than **120 seconds** left before its
`validBefore` (`402 PAYMENT_AUTHORIZATION_EXPIRES_TOO_SOON`) or one that is
not valid yet (`402 PAYMENT_AUTHORIZATION_NOT_YET_VALID`). Both answers carry
a fresh `accepts`: sign a new authorization for it, with the full lifetime,
and check your clock. So a payment made with a shorter window than 120 s, or
signed more than about 180 s before it reaches the gateway, is refused.
The facilitator checks the window at verify as well; whether it also refuses
an authorization close to expiry is not verified (hypothesis).

**Before signing, check `network` and `asset`** against the chain you mean to
pay on, and `payTo` if you know the gateway's address. A client signs whatever
the 402 names: pointed at a mainnet gateway, a key you think of as testnet-only
pays real USDC. The samples refuse any entry that is not USDC on the expected
network (`base-sepolia` unless told otherwise).

| Network | USDC `asset` |
|---------|--------------|
| `base-sepolia` | `0x036CbD53842c5426634e7929541eC2318f3dCF7e` |
| `base` | `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913` |

## Payment Flow

### Using the x402 Python SDK

The SDK is `x402` 1.0.0 (`pip install "x402==1.0.0"`, which is the version the
gateway pins). There is no `X402Client` class. The pieces a client needs are:

- `x402.clients.requests.x402_requests(account)`: a `requests.Session` that answers 402s automatically. It parses the 402 at the **top level**, so it only works with gateways that return the spec shape. Against a gateway that nests the body under `detail`, it raises `PaymentError`.
- `x402.clients.base.x402Client(account).create_payment_header(requirements, 1)`: signs one payment. Use this when you handle the 402 yourself, which works with both shapes.

Automatic, for spec-shape gateways:

```python
import os

from eth_account import Account
from x402.clients.requests import x402_requests

from x402.clients.base import x402Client

NETWORK = "base-sepolia"                       # the chain you mean to pay on
USDC = {"base-sepolia": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
        "base": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"}


def pinned(accepts, network_filter=None, scheme_filter=None, max_value=None):
    """Only USDC on NETWORK; the SDK's own selector then applies max_value."""
    ok = [a for a in accepts if a.network == NETWORK and a.asset.lower() == USDC[NETWORK].lower()]
    return x402Client.default_payment_requirements_selector(ok, None, "exact", max_value)


key = os.environ["X402_PRIVATE_KEY"]           # never a key written in the code
session = x402_requests(Account.from_key(key), max_value=100_000,  # refuse > $0.10
                        payment_requirements_selector=pinned)
response = session.post(
    "https://gateway.example.com/api/v1/stamps/",
    json={"size": "small", "duration_hours": 25},
)
assert response.status_code == 201
```

### Handling the 402 yourself

This works with both 402 shapes. It is the core of
[`samples/x402_client.py`](samples/x402_client.py):

```python
import requests
from x402.clients.base import x402Client
from x402.types import PaymentRequirements

USDC_UNITS = 1_000_000  # "10000" means $0.01
NETWORK = "base-sepolia"  # the chain you mean to pay on
USDC = {"base-sepolia": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
        "base": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"}


def payment_requirements(resp):
    body = resp.json()
    return body["accepts"] if "accepts" in body else body["detail"]["accepts"]


def choose(accepts, pay_to=None):
    """The `exact` USDC entry on NETWORK (and to pay_to, if given), or refuse."""
    for a in accepts:
        if (a["scheme"] == "exact" and a["network"] == NETWORK
                and a["asset"].lower() == USDC[NETWORK].lower()
                and (pay_to is None or a["payTo"].lower() == pay_to.lower())):
            return a
    raise RuntimeError(f"no USDC payment option on {NETWORK}; refusing to sign")


def paid_request(method, url, account, max_usd=0.10, pay_to=None, **kwargs):
    resp = requests.request(method, url, **kwargs)
    if resp.status_code != 402:
        resp.raise_for_status()          # any 2xx is success (purchase is 201)
        return resp

    requirement = choose(payment_requirements(resp), pay_to)
    price = int(requirement["maxAmountRequired"]) / USDC_UNITS
    if price > max_usd:
        raise RuntimeError(f"price ${price} above budget ${max_usd}")

    header = x402Client(account).create_payment_header(PaymentRequirements(**requirement), 1)
    headers = {**kwargs.pop("headers", {}), "X-PAYMENT": header}
    resp = requests.request(method, url, headers=headers, **kwargs)
    resp.raise_for_status()
    return resp
```

`create_payment_header` fills in the EIP-3009 authorization (payer, `payTo`,
`maxAmountRequired`, validity window, random nonce) and signs it with the USDC
EIP-712 domain from `extra`. Each call makes a new nonce. Never reuse a header.

### Node.js

With the `x402` npm package (`npm install x402@1.2.0 viem`; 1.x speaks x402 v1):

```js
import { createPaymentHeader } from "x402/client";
import { createSigner } from "x402/types";

const NETWORK = "base-sepolia";                      // the chain you mean to pay on
const USDC = { "base-sepolia": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
               base: "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913" };

const body = await res.json();                       // the 402
const requirement = (body.accepts ?? body.detail.accepts).find((a) =>
  a.scheme === "exact" && a.network === NETWORK &&
  a.asset.toLowerCase() === USDC[NETWORK].toLowerCase());
if (!requirement) throw new Error(`no USDC payment option on ${NETWORK}; refusing to sign`);
const signer = await createSigner(NETWORK, process.env.X402_PRIVATE_KEY);
const header = await createPaymentHeader(signer, 1, requirement);
res = await fetch(url, { ...init, headers: { ...init.headers, "X-PAYMENT": header } });
if (!res.ok) throw new Error(`HTTP ${res.status}`);  // 2xx is success
```

See [`samples/x402_client.mjs`](samples/x402_client.mjs) for the full flow.

### Request bodies

- **Stamp purchase** (`POST /api/v1/stamps/`): send `size` (`small`, `medium` or `large`) or `depth`, and `duration_hours` (at least 24). The gateway computes the amount. The legacy `amount` field is in PLUR per chunk, and small values produce a batch that expires almost at once, so avoid it.
- **Upload** (`POST /api/v1/data/?stamp_id=...`): a `multipart/form-data` body with the content in a field named `file`. A JSON body such as `{"data": "..."}` is rejected with 422.

## CLI Integration Requirements

A CLI tool should:

### 1. Store Wallet Configuration

```bash
# Config file: ~/.swarm-connect/config.yaml
x402:
  enabled: true
  private_key_env: "SWARM_CONNECT_PRIVATE_KEY"  # Read from env var
  network: "base-sepolia"
  auto_pay: true  # Automatically pay without prompting
  max_auto_pay_usd: 1.00  # Max amount to auto-pay
```

### 2. Handle 402 Responses

```python
def upload_data(file_path, stamp_id):
    with open(file_path, "rb") as f:          # binary, multipart field "file"
        content = f.read()
    files = {"file": (os.path.basename(file_path), content)}
    params = {"stamp_id": stamp_id}
    response = api.post("/api/v1/data/", params=params, files=files)

    if response.status_code == 402:
        requirement = choose(payment_requirements(response))   # pinned network + USDC
        price_usd = int(requirement["maxAmountRequired"]) / 1_000_000

        if not (config.auto_pay and price_usd <= config.max_auto_pay_usd):
            if not click.confirm(f"Payment required: ${price_usd:.4f} USDC. Pay?"):
                raise click.Abort()
        header = x402Client(account).create_payment_header(PaymentRequirements(**requirement), 1)
        response = api.post("/api/v1/data/", params=params, files=files,
                            headers={"X-PAYMENT": header})

    response.raise_for_status()                # any 2xx is success
    return response
```

### 3. Provide Wallet Commands

```bash
# Setup wallet
swarm-connect wallet setup

# Check balance
swarm-connect wallet balance

# Show configured address
swarm-connect wallet address
```

### 4. Show Payment Status

```bash
$ swarm-connect upload myfile.txt --stamp-id abc123
Uploading myfile.txt...
Payment required: $0.05 USDC
Paying... ✓
Upload complete: bzzr://xyz789...
```

## MCP Server Integration

For MCP (Model Context Protocol) servers, x402 support enables AI agents to make paid requests.

### MCP Tool Definition

```json
{
  "name": "swarm_upload",
  "description": "Upload data to Swarm (may require x402 payment)",
  "inputSchema": {
    "type": "object",
    "properties": {
      "data": {"type": "string", "description": "Data to upload"},
      "stamp_id": {"type": "string", "description": "Stamp ID to use"},
      "allow_payment": {"type": "boolean", "default": false}
    }
  }
}
```

### MCP Handler

```python
async def handle_swarm_upload(data: str, stamp_id: str, allow_payment: bool = False):
    # Uploads are multipart with the content in the "file" field (not JSON).
    files = {"file": ("data.txt", data.encode(), "text/plain")}
    params = {"stamp_id": stamp_id, "content_type": "text/plain"}
    response = await gateway_client.post("/api/v1/data/", params=params, files=files)

    if response.status_code == 402:
        requirement = choose(payment_requirements(response))   # pinned network + USDC
        if not allow_payment:
            return {
                "error": "payment_required",
                "price_usd": int(requirement["maxAmountRequired"]) / 1_000_000,
                "message": "Set allow_payment=true to authorize payment"
            }
        header = x402Client(account).create_payment_header(PaymentRequirements(**requirement), 1)
        response = await gateway_client.post("/api/v1/data/", params=params, files=files,
                                             headers={"X-PAYMENT": header})

    response.raise_for_status()                # any 2xx is success
    return {"reference": response.json()["reference"]}
```

### Budget Controls

MCP servers should implement budget controls:

```python
class X402Budget:
    def __init__(self, max_per_request: float, max_per_session: float):
        self.max_per_request = max_per_request
        self.max_per_session = max_per_session
        self.session_spent = 0.0

    def can_spend(self, amount_usd: float) -> bool:
        if amount_usd > self.max_per_request:
            return False
        if self.session_spent + amount_usd > self.max_per_session:
            return False
        return True

    def record_spend(self, amount_usd: float):
        self.session_spent += amount_usd
```

## Free Tier Handling

When `X402_FREE_TIER_ENABLED=true` on the gateway, clients can choose between paid and free access. A request with neither `X-PAYMENT` nor `X-Payment-Mode: free` gets HTTP 402 with both the payment requirements and the free tier availability. A client that already knows it wants the free tier can send `X-Payment-Mode: free` on the first request.

### Client Decision Flow

```
1. Make request to protected endpoint
   ↓
2. Receive HTTP 402 with:
   - Payment requirements (accepts[])
   - Free tier info (freeTier{})
   ↓
3. Client chooses:
   a) Paid: Retry with X-PAYMENT header
   b) Free: Retry with X-Payment-Mode: free header
```

### Using Free Tier

To use free tier, add the `X-Payment-Mode: free` header (`free-tier`, the value responses echo, is accepted too):

```python
# Check 402 response for free tier availability
if response.status_code == 402:
    data = response.json()
    data = data if "accepts" in data else data["detail"]   # top level or detail
    free_tier = data.get("freeTier", {})

    if free_tier.get("available") and free_tier.get("requestsRemaining", 0) > 0:
        # Use free tier
        headers = {**kwargs.pop("headers", {}), "X-Payment-Mode": "free"}
        response = requests.post(url, headers=headers, **kwargs)
    else:
        # Must pay - no free tier or exhausted
        response = paid_request("POST", url, account, **kwargs)
```

### Free Tier Response

Successful free tier responses (2xx: 201 for a stamp purchase, 200 for an upload) include rate limit headers:

```
HTTP/1.1 201 Created
X-Payment-Mode: free-tier
X-RateLimit-Limit: 3
X-RateLimit-Remaining: 2
X-RateLimit-Reset: 60
```

CLI should display free tier status:

```python
if response.headers.get("X-Payment-Mode") == "free-tier":
    remaining = response.headers.get("X-RateLimit-Remaining", "?")
    limit = response.headers.get("X-RateLimit-Limit", "?")
    print(f"Free tier request ({remaining}/{limit} remaining)")
```

### Rate Limit Exceeded (429)

When free tier rate limit is exhausted (the body is under `detail`):

```json
{
  "detail": {
    "error": "Rate limit exceeded",
    "detail": "Rate limit exceeded (free tier): 4/3 requests per minute",
    "message": "Free tier rate limit exceeded. Use x402 payment for higher limits.",
    "payment_info": {
      "price_usd": 0.01,
      "network": "base-sepolia",
      "pay_to": "0x..."
    }
  }
}
```

### Recommended Client Logic

```python
def smart_request(url, prefer_free=True, **kwargs):
    """Make request with intelligent payment/free tier handling."""
    response = requests.post(url, **kwargs)

    if response.status_code != 402:
        return response

    data = response.json()
    data = data if "accepts" in data else data["detail"]   # top level or detail
    free_tier = data.get("freeTier", {})

    # Try free tier first if available and preferred
    if prefer_free and free_tier.get("available") and free_tier.get("requestsRemaining", 0) > 0:
        headers = {**kwargs.get("headers", {}), "X-Payment-Mode": "free"}
        response = requests.post(url, **{**kwargs, "headers": headers})
        if response.ok:              # 2xx: a purchase answers 201, not 200
            return response
        if response.status_code != 429:
            response.raise_for_status()  # a real error: paying would not help
        # Free tier just ran out: fall through to payment

    # Make paid request
    return paid_request("POST", url, account, **kwargs)
```

## Uploading to Your Own Stamp

A stamp bought with a payment (`POST /api/v1/stamps/`, paid `POST /api/v1/pool/acquire`)
belongs to the paying wallet (`accessMode: "owned"`), and only that wallet may upload to it.
There are two ways to show it is you:

1. **Pay for the upload** from the same wallet. The x402 payer is the owner.
2. **Sign an owner proof** and use the free tier. No payment; the free-tier rate limit applies.

```python
import time
from eth_account import Account
from eth_account.messages import encode_defunct

ts = int(time.time())
message = f"swarm-connect-owner-upload:{stamp_id.lower()}:{ts}"
signature = Account.sign_message(encode_defunct(text=message), private_key=key).signature.hex()

requests.post(
    f"{gateway}/api/v1/data/?stamp_id={stamp_id}",
    headers={
        "X-Payment-Mode": "free",
        "X-Owner-Timestamp": str(ts),
        "X-Owner-Signature": signature,
    },
    files={"file": ("data.json", payload)},
)
```

- The timestamp must be within 5 minutes of the gateway's clock.
- Each proof buys one upload. Sign a new one for every upload.
- A proof is used up only when Bee stores the upload. If the request is refused or
  fails before that, you can retry with the same proof while it is still fresh.
  This covers a proof from a wallet that does not own the stamp, a later
  validation error (stamp not usable, file too large, invalid TAR), a Bee node that
  cannot be reached, and a Bee 4xx refusal. A Bee 4xx (for example "batch
  overissued") can follow a partial store. A retry with the same proof still gives
  you at most one successful upload, but it may use some stamp capacity again.
- If the outcome at Bee is unknown (a timeout, a Bee 5xx, or a connection closed
  during the upload), the proof stays used, because the data may have been stored.
  Sign a new proof to retry.
- While one request is using a proof, a second request with the same proof is
  refused with `401 OWNER_PROOF_INVALID` ("in use by another request").
- A proof signed before the gateway last restarted is refused; sign a new one.
- A proof is a **bearer credential** for one upload to that stamp. It is not bound to the
  file, so whoever presents it first gets the upload. Send it only over HTTPS, and do not
  log or share it.
- The proof names the stamp, so it cannot be used for any other stamp.
- Errors: `401 OWNER_PROOF_INVALID` (malformed, stale, in use or already used proof);
  `403 STAMP_OWNERSHIP_DENIED` (valid proof, but the signer does not own the stamp).
- Owner addresses are compared case-insensitively.

Applies to `POST /api/v1/data/` and `POST /api/v1/data/manifest`.

## Dependencies

Required packages for x402 client:

Python:

```
x402==1.0.0     # pulls in eth-account; the gateway speaks x402 v1
requests
```

Node.js (18+):

```
npm install x402@1.2.0 viem   # the version the samples were tested with
```

## Testing

### Running the samples

Point the samples at a local gateway (see the [Testing Guide](./x402-testing-guide.md)):

```bash
python docs/samples/x402_client.py --gateway http://localhost:8000            # free tier
read -rs X402_PRIVATE_KEY && export X402_PRIVATE_KEY   # only for --paid: paste the key, then Enter
python docs/samples/x402_client.py --gateway http://localhost:8000 --paid
node docs/samples/x402_client.mjs http://localhost:8000 [--paid]
docs/samples/x402_curl.sh http://localhost:8000
```

Do not type the key on the command line, where the shell history saves it, and
use a separate wallet with a small balance. `read -rs` (bash or zsh) reads the
key without showing it or saving it.

Each one buys a stamp, waits for it to become usable, uploads a small file,
downloads it and compares the bytes. It exits non-zero on any failure, so it
can be used as a smoke test. `--paid` spends real (testnet or mainnet) USDC
through the gateway's facilitator, and signs only for USDC on the expected
network: `base-sepolia` by default, `--network base` (Python) or
`--network=base` (Node) for mainnet. `--pay-to` (Python) or `PAY_TO` (Node)
also pins the payee. A run makes two payments (stamp and upload). `--max-usd`
/ `MAX_USD` caps each one, and `--max-total-usd` / `MAX_TOTAL_USD` caps the
run. The curl script never pays, and stops rather than probe a gateway that
does not answer with a 402.

### Testing without real money: staging

Use the staging gateway, `https://provenance-gateway.dev.datafund.io`, for integration testing:
- Network `base-sepolia` (`eip155:84532`), test USDC `0x036CbD53842c5426634e7929541eC2318f3dCF7e` (EIP-712 name `"USDC"`)
- Free testnet USDC from [Circle Faucet](https://faucet.circle.com/)
- No real money involved; x402 v1 and v2, and the same free tier as production
- It stores on the real Swarm network, and is for integration testing only

### Paying on mainnet (production)

The production gateway, `https://provenance-gateway.datafund.io`, charges real USDC on Base mainnet:
- Network `base` (`eip155:8453`), USDC `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`, EIP-712 domain name `"USD Coin"`, version `"2"` (build the domain from the 402's `extra`, as above)
- The wallet needs USDC and no ETH: the facilitator pays the gas
- **Always set a per-payment cap**: `max_value` (x402 Python SDK), `--max-usd` (Python sample) / the `MAX_USD` constant (Node sample), `maxAmount` (the provenance SDK)
- Optionally pin `payTo` to the gateway's address (`--pay-to` / `PAY_TO` in the samples), so a changed 402 cannot redirect your payment
- The software is alpha: refunds should not be expected. See the [alpha notice](../ALPHA_NOTICE.md)

## Retries and Idempotency-Key

A paid stamp purchase can take a minute or more (Bee buys the batch on-chain, then the payment settles). A client that times out earlier and retries with a new payment can pay twice and get two batches. To retry safely:

1. Generate a unique `Idempotency-Key` (a UUID) per logical operation and send it on every paid POST (`/api/v1/stamps/`, `/api/v1/stamps/for-owner`, `/api/v1/data/`, `/api/v1/data/manifest`, `/api/v1/chunks/credit`, `/api/v1/pool/acquire`).
2. On a timeout, retry with the **same key and the same request**, signing a fresh `X-PAYMENT` as usual.
3. Set client timeouts well above the gateway's worst case for stamp purchases, e.g. 180 s: the gateway waits up to 120 s for the node after settling the payment, and then answers `202` (see below).

What the gateway does with the key (payments with `X-PAYMENT` only; the free tier ignores it):

| Situation | Response |
|-----------|----------|
| First request with the key | Processed and paid as normal; a 2xx result is stored for 24 h |
| Same key, same payer, same request, first one finished | The stored response, with `Idempotent-Replayed: true`. The new payment is verified (to prove it is the same payer) but **never settled** |
| Same key while the first is still running | `409` `IDEMPOTENCY_KEY_IN_PROGRESS`, `Retry-After: 5`. Not charged; retry with the same key |
| Same key, different body or query | `422` `IDEMPOTENCY_KEY_REUSED`. Not charged |
| Key longer than 255 characters or not printable ASCII | `400` `IDEMPOTENCY_KEY_INVALID`. Not charged |
| First request paid, but failed or was interrupted afterwards (including a gateway restart) | `409` `IDEMPOTENCY_KEY_SETTLED_PENDING` with the `transaction`. Not charged again; report it, with that transaction, to the gateway's support contact (`support_contact` on `GET /`) |
| The first payment was sent for settlement but no answer came back (facilitator error or timeout, or the request was cut off while waiting) | `409` `IDEMPOTENCY_KEY_SETTLEMENT_UNKNOWN` with the first authorization's `nonce`, for 24 h, also when the retry presents the first `X-PAYMENT`, except that the same `X-PAYMENT` gets `409` `PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN` instead when the first request's work had already run (`PAYMENT_SETTLEMENT_UNKNOWN`) or the facilitator rejects that authorization at verify. Not charged. The first payment may or may not have been collected, and this key will not complete. Check the `nonce` on-chain; if it was used, report it, with the nonce, to the gateway's support contact. If it was not, the facilitator may still submit it later, so before signing a new payment either wait until its `validBefore` has passed or cancel it on-chain with EIP-3009 `cancelAuthorization`. Then pay with a new key |
| First request succeeded, but its response was too large to keep (over 64 KB) | `409` `IDEMPOTENCY_KEY_DELIVERED_NOT_STORED` with the `transaction`. It was delivered and paid once; look the result up through the resource itself |
| The facilitator refused the first payment, or the request failed before settlement | Nothing stored; a retry is a new, paid attempt |
| The retry presents the same `X-PAYMENT` that paid for the original | `402`: sign a new payment. Only a new, unused authorization gets the stored result. Not when the original's settlement got no answer: that is the `409` `IDEMPOTENCY_KEY_SETTLEMENT_UNKNOWN` above |
| The gateway cannot read or write its idempotency store (or its storage does not respond) | `503` `IDEMPOTENCY_UNAVAILABLE`. Not charged; retry later with the same key |

Keys are scoped to the payer (the verified signer of `X-PAYMENT`), the method and the path, so another wallet's request with the same key is unaffected. The payer the facilitator reports at verify must be that signer, on every paid request with or without a key; if it is not, the request is refused with `502 PAYMENT_FACILITATOR_PAYER_MISMATCH` (no `accepts`) before anything is settled or run.

What to know about the retry's payment:

- **It must still pass verification.** The facilitator verifies the retry's payment (that is what proves it comes from the same payer), and verification checks the amount against the current price and the wallet's balance. If the first purchase drained the wallet, or the price has risen since, the retry gets a `402` instead of the stored result. You are not charged; sign again from that `402` (at the new price) with the same key, or top up the wallet.
- **Credit top-ups.** A replayed `POST /api/v1/chunks/credit` response carries the account's **current** bearer token (the gateway does not store the token, and a replay never issues or rotates one).
- **It is not spent.** A replayed response leaves the retry's signed authorization unsettled but valid until its `validBefore`. Keep `validBefore` short. `Idempotent-Replayed: true` means the response, including its `X-PAYMENT-RESPONSE` and `X-Payment-Transaction`, belongs to the **original** payment; do not treat it as proof that the retry's authorization settled.

## Stamp labels

`label` on `POST /api/v1/stamps/` is optional: up to 100 characters, no control characters, not `recovered` and not starting with `paid-`, `pool-` or `synced-`. Labels are stored on the Bee node and **appear in public stamp listings**: do not put anything identifying in them. For a paid purchase the gateway appends `-<12 hex characters>` so the batch can be found if the node's answer is lost.

## 202 Accepted from a paid stamp purchase

If the Bee node has not confirmed a paid purchase within the gateway's deadline (120 s by default), the gateway, having already collected the payment, answers `202` with `code: PURCHASE_PENDING`, the payment `transaction`, and the batch `label`. The batch is registered to the paying wallet as soon as the node reports it: list `GET /api/v1/stamps/?wallet=<your address>` (any casing; an invalid address is `422`) and look for that label, or retry with the same `Idempotency-Key`, which returns the `201` with the `batchID` once it is found (or, if it is never found within 15 minutes, `500 DELIVERY_FAILED_AFTER_PAYMENT` with the transaction to report). Do not pay again. A `202` is not a failure. A `503` with `code: PURCHASE_CAPACITY` means too many purchases are waiting on the node; nothing was charged, retry shortly.

## Payment settlement errors

The gateway settles your payment just before it does the work. If settlement does not succeed, the response is one of these. Full detail is in [error-codes.md](error-codes.md#payments-and-pricing).

| Code | Status | Were you charged? | Safe next step |
|------|--------|-------------------|----------------|
| `PAYMENT_SETTLEMENT_FAILED` | 402 | No: the facilitator refused the payment, and nothing was delivered | Fix what `reason` or `message` names (usually funds or an expired authorization) and pay again |
| `PAYMENT_SETTLEMENT_UNAVAILABLE` | 502 | **Maybe**: the facilitator gave no answer. Nothing was delivered. Its `x402_status` is `settlement_failed`, the same as a refusal: branch on `code` | Without an `Idempotency-Key`: retry with the **same** `X-PAYMENT` while it is valid; it is settled at most once. With a key: the key cannot complete (every retry with it gets `409`, not charged); check `detail.nonce` (below), then use a new key. Do not sign a new authorization until you have checked `detail.nonce` |
| `PAYMENT_SETTLEMENT_UNKNOWN` | 502 | **Maybe**: the work ran, then the facilitator gave no answer. The result is withheld | Do not retry the same `X-PAYMENT`: for 24 hours it is answered `409` before any work runs. Check `nonce` on-chain (below), then pay with a new authorization and, if you use one, a new key |
| `PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN` | 409 | This request: no. The earlier request with this authorization: **maybe**, and probably yes if the facilitator refused this one | Do not pay from it. Check `detail.nonce` on-chain (below) |

Checking a nonce: look up the USDC contract's `authorizationState(payer, nonce)` (or the payer's USDC transfers). If the nonce was used, the earlier payment was collected: report it, with the nonce, to the gateway's support contact (`support_contact` on `GET /`), and do not pay again. Refunds should not be expected (alpha software). If it was not used, the facilitator may still submit that authorization, so before signing a new payment either wait until its `validBefore` has passed or cancel it on-chain with EIP-3009 `cancelAuthorization`. With an `Idempotency-Key`, the old key stays taken for 24 hours (`409 IDEMPOTENCY_KEY_SETTLEMENT_UNKNOWN`), so pay again with a new one.

None of the three "maybe" answers is a `402` or carries `accepts`, so an x402 client that pays automatically on `402` does not pay again from them. Keep it that way in your own client: never sign a new payment from a response with `x402_status: settlement_unknown` or the code `PAYMENT_SETTLEMENT_UNAVAILABLE`. A settlement cut off in a particular way (an inner cancellation, on a paid route that settles after its work) is answered `502 PAYMENT_SETTLEMENT_UNKNOWN` like any other unknown outcome. Gateways before the move to Python 3.12 (#617) answered it with the server's generic `500 Internal Server Error` instead (plain text, no `code`). **A `500` without a JSON error code to a paid request can still mean an unknown outcome**, since any unexpected crash after settlement started ends that way: treat it like `PAYMENT_SETTLEMENT_UNKNOWN` and do not pay again until you have checked the nonce.

**Branch on `code`, not on `x402_status`:** `PAYMENT_SETTLEMENT_UNAVAILABLE` carries `x402_status: settlement_failed`, the value a refusal has, for compatibility. Its headers do say it: `X-Payment-Mode: failed` and `X-Payment-Status: settlement_unknown`, as on the other two "maybe" answers.

The gateway keeps these authorizations on disk for 24 hours, across restarts. After that, a refusal of the same authorization is an ordinary `402` with `accepts` again. So after a `PAYMENT_SETTLEMENT_UNAVAILABLE` or `PAYMENT_SETTLEMENT_UNKNOWN`, do not let your client pay automatically from a later `402` for the same authorization until you have checked its nonce.

**Never send the same `X-PAYMENT` in parallel.** One authorization buys one delivery: of concurrent requests carrying it, at most one is settled. A duplicate that arrives while the first is being settled gets `409 PAYMENT_SETTLEMENT_IN_PROGRESS` (no `accepts`, not charged, no `Retry-After`). Do not resend that `X-PAYMENT`: once the first has settled it gets `402` "already used" with `accepts`, and paying from that charges twice. Wait for that request's answer; if it was interrupted (it ended without a settled result, for example with a `500` or `502`), treat the payment as an unknown outcome and check the nonce before paying again. With an `Idempotency-Key`, get a stored result by sending the same key with a newly signed payment (returned as stored, not charged). Without a key there is no safe way to fetch it again. One that arrives before or after that gets `402` "This payment authorization has already been used. Sign a new payment." with `accepts`. Treat that answer as "this authorization may already have been settled": check its nonce before signing a new payment, rather than paying from it automatically.

If the gateway cannot read or write its record of these authorizations, every paid request gets `503 PAYMENT_STATE_UNAVAILABLE`, uncharged; retry later with the same `X-PAYMENT`. (On a paid route that settles after its work, that retry runs the work again; you are charged at most once. No such route exists today.) Free-tier requests are unaffected.

## Error Handling

| Error | Cause | Resolution |
|-------|-------|------------|
| 402 Payment Required | No payment or free tier exhausted | Make x402 payment |
| 429 Too Many Requests | Free tier rate limit | Wait or make payment |
| 404 on `PATCH /stamps/{id}/extend` | The batch is not on the gateway's Bee node | Check the batch ID; do not pay. Nothing was charged or counted |
| "Insufficient balance" | Wallet lacks USDC | Fund wallet |
| "Invalid signature" | Wrong private key or network | Check configuration |
| "Payment verification failed" | Facilitator rejected | Check payment amount |
| 502 `PAYMENT_FACILITATOR_PAYER_MISMATCH` | The facilitator verified the payment for a different wallet than the one that signed it. No `accepts`: paying again cannot help. Checked on every paid request, with or without an `Idempotency-Key`. This request was not settled or charged. (A retry of an authorization whose earlier settlement got no answer gets `409 PAYMENT_AUTHORIZATION_OUTCOME_UNKNOWN` instead, since that earlier attempt may have been charged.) | Your payment is not at fault: do not sign a new payment because of this answer. Retry later; if it repeats, report it to the gateway's support contact |
| 409 `IDEMPOTENCY_KEY_IN_PROGRESS` | Retry of a paid request still running | Retry with the same key after `Retry-After` |
| 409 `IDEMPOTENCY_KEY_SETTLEMENT_UNKNOWN` | The first payment's settlement returned no answer | This key cannot complete: it keeps answering `409` for 24 h. Check the nonce as in [Payment settlement errors](#payment-settlement-errors), then pay with a new key |
| 409 `IDEMPOTENCY_KEY_DELIVERED_NOT_STORED` | The first request succeeded; its response was too large to replay | Look up the result; do not pay again |
| 422 `IDEMPOTENCY_KEY_REUSED` | Same `Idempotency-Key` for a different request | Use a new key |
| 409 `IDEMPOTENCY_KEY_SETTLED_PENDING` | The first request was paid but produced no stored result | Report it, with the `transaction`, to the gateway's support contact |
| 503 `IDEMPOTENCY_UNAVAILABLE` | The gateway's idempotency store is unreadable, unwritable or not responding | Retry later; not charged |
| 503 `PAYMENTS_UNAVAILABLE` | The gateway cannot accept payments right now (its Bee node is unreachable or its wallet cannot be read). Returned instead of the `402` and before any payment is verified | This request was not charged; retry after `Retry-After`, or use the free tier. A retry of an earlier charged request (same `Idempotency-Key` with a stored result, or an authorization whose settlement is in progress or whose work already ran) is not refused by this check, but it is still priced before verification, so while the gateway cannot price (Bee down) it can get `503` "Failed to calculate price" or `BEE_BUSY` instead of its stored result or `409`; retry it later unchanged |

## References

- [x402 Protocol Specification](https://x402.org/spec)
- [x402 Python SDK](https://pypi.org/project/x402/)
- [EIP-3009: Transfer With Authorization](https://eips.ethereum.org/EIPS/eip-3009)
- [Gateway Operator Guide](./x402-operator-guide.md)
- [Testing Guide](./x402-testing-guide.md)
