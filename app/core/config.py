# app/core/config.py
import ipaddress
import os
from typing import Optional, List
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, AnyHttpUrl, field_validator, model_validator
from functools import lru_cache
from dotenv import load_dotenv

# Load .env file if it exists
load_dotenv()


# Networks where the currency is free from a faucet, so a settled payment is
# not evidence that value changed hands. Matched on a normalised name rather
# than an exact list membership, because x402 network identifiers vary by
# version ("base-sepolia", "base_sepolia", "sepolia") and a name we fail to
# recognise must be treated as a testnet: guessing wrong in that direction
# refuses a real payment, guessing wrong the other way gives batches away.
# x402 v2 uses CAIP-2 ids ("eip155:8453"), so each mainnet name below has
# its CAIP-2 id here too; eip155:84532 (Base Sepolia) stays a testnet (#598).
_MAINNET_NETWORKS = {
    "base", "base-mainnet", "ethereum", "mainnet", "polygon", "avalanche",
    "eip155:8453",   # Base
    "eip155:1",      # Ethereum
    "eip155:137",    # Polygon
    "eip155:43114",  # Avalanche C-Chain
}


def is_testnet_network(network: str) -> bool:
    """Whether an x402 network identifier names a test network.

    Anything not explicitly recognised as a mainnet counts as a testnet.
    """
    if not network:
        return True
    return network.strip().lower().replace("_", "-") not in _MAINNET_NETWORKS


def parse_x402_protocol_versions(value) -> tuple:
    """X402_PROTOCOL_VERSIONS as a sorted tuple of ints (#607).

    Comma-separated, each 1 or 2, at least one, no repeats; whitespace and
    order do not matter. Raises ValueError otherwise.
    """
    if not isinstance(value, str):
        raise ValueError("X402_PROTOCOL_VERSIONS must be text: 1, 1,2 or 2")
    tokens = [t.strip() for t in value.split(",")]
    if not tokens or any(t not in ("1", "2") for t in tokens) or len(set(tokens)) != len(tokens):
        raise ValueError("X402_PROTOCOL_VERSIONS must be 1, 1,2 or 2")
    return tuple(sorted(int(t) for t in tokens))


# The peers allowed to say who the caller is through X-Forwarded-For (#723):
# loopback and the private ranges, the same list as Caddy's `private_ranges`.
# The hosted proxy reaches the gateway either over loopback or, inside the
# container, from the Docker bridge gateway (a 172.16.0.0/12 address by
# default); both are covered. Which of the two the hosted peer actually is has
# not been measured (hypothesis).
DEFAULT_TRUSTED_PROXY_CIDRS = "127.0.0.0/8,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7"

# TRUSTED_PROXY_CIDRS value meaning "any peer, or none": the behaviour before #723.
TRUST_ANY_PEER = "*"


def parse_trusted_proxy_cidrs(value):
    """TRUSTED_PROXY_CIDRS as TRUST_ANY_PEER or a tuple of ip_network (#723).

    Comma-separated networks or bare addresses (a bare address is one host);
    whitespace and empty entries are ignored, so the tuple can be empty. `*` on
    its own trusts any peer. Raises ValueError for anything else: a network
    with host bits set ("10.0.0.1/8", strict parsing, so a typo is not silently
    widened), `*` mixed with networks, a zone id, an IPv4-mapped IPv6 network
    ("::ffff:10.0.0.0/104": a mapped peer is matched as IPv4, so such an entry
    could never match), or text that is not a network.
    """
    if not isinstance(value, str):
        raise ValueError("TRUSTED_PROXY_CIDRS must be text: comma-separated networks, or *")
    entries = [e.strip() for e in value.split(",") if e.strip()]
    if TRUST_ANY_PEER in entries:
        if len(entries) != 1:
            raise ValueError("TRUSTED_PROXY_CIDRS: * means any peer and cannot be combined with networks")
        return TRUST_ANY_PEER
    networks = []
    mapped = ipaddress.ip_network("::ffff:0:0/96")
    for entry in entries:
        try:
            if "%" in entry:
                raise ValueError("zone id")
            net = ipaddress.ip_network(entry, strict=True)
        except ValueError:
            raise ValueError(
                f"TRUSTED_PROXY_CIDRS: {entry[:64]!r} is not a network such as 10.0.0.0/8 "
                "or an address (host bits must be zero)"
            ) from None
        if net.version == 6 and net.subnet_of(mapped):
            ipv4 = ipaddress.ip_network(
                (int(net.network_address) & 0xFFFFFFFF, net.prefixlen - 96))
            raise ValueError(
                f"TRUSTED_PROXY_CIDRS: {entry[:64]!r} is an IPv4-mapped IPv6 network, which "
                f"never matches (mapped peers are checked as IPv4); use {ipv4} instead"
            )
        networks.append(net)
    return tuple(networks)


class Settings(BaseSettings):
    PROJECT_NAME: str = "Provenance Gateway"
    # Where the alpha notice (ALPHA_NOTICE.md) is published; shown on / as
    # terms_url (#383) and linked from /docs and from the messages to a caller
    # who may have paid for nothing. By decision (#685) the alpha notice stands
    # in for full terms. Empty: null on /, and not linked.
    TERMS_URL: str = ""
    # Contact for feedback and problem reports to the developers and the
    # organisation (#686), e.g. an email address. Shown on / as support_contact
    # and named in the messages to a caller who may have paid for nothing. Not
    # a refund channel. Empty: null on /, and the messages say "the gateway
    # operator".
    SUPPORT_CONTACT: str = ""
    API_V1_STR: str = "/api/v1"
    SWARM_BEE_API_URL: AnyHttpUrl  # validates that it's a URL

    # === x402 Core Settings ===
    X402_ENABLED: bool = False  # Master switch - gateway works as today when false
    X402_FACILITATOR_URL: str = "https://x402.org/facilitator"  # Testnet facilitator
    X402_PAY_TO_ADDRESS: Optional[str] = None  # Wallet address for USDC receipts (Base)
    # Optional facilitator authentication (#369), one of the two. CDP needs the
    # cdp-sdk package; store the CDP secret on a single line in env files.
    X402_FACILITATOR_CDP_API_KEY_ID: Optional[str] = None
    X402_FACILITATOR_CDP_API_KEY_SECRET: Optional[str] = None
    X402_FACILITATOR_BEARER_TOKEN: Optional[str] = None
    # PayAI facilitator API key (#662): the key ID and its secret, a base64
    # PKCS#8 Ed25519 private key that signs a short-lived JWT per request.
    # Unset: PayAI's shared free lane. The secret is kept out of repr.
    X402_FACILITATOR_PAYAI_API_KEY_ID: Optional[str] = None
    X402_FACILITATOR_PAYAI_API_KEY_SECRET: Optional[str] = Field(None, repr=False)
    X402_NETWORK: str = "base-sepolia"  # Network identifier (v1 style)
    # The x402 protocol versions a payment is accepted in (#607, D3 in #596):
    # "1" (default), "1,2" (dual mode) or "2". Anything else stops startup.
    # v1 pays with X-PAYMENT, v2 with PAYMENT-SIGNATURE; with 2 enabled every
    # 402 with an offer carries PAYMENT-REQUIRED, and startup requires the
    # facilitator's /supported to list v2 exact on the network (#608). "2"
    # alone refuses X-PAYMENT.
    X402_PROTOCOL_VERSIONS: str = "1"

    # === x402 Pricing Settings ===
    X402_BZZ_USD_RATE: float = 0.50  # Manual BZZ/USD rate (1 BZZ = $0.50)
    X402_MARKUP_PERCENT: float = 50.0  # Markup percentage
    X402_MIN_PRICE_USD: float = 0.01  # Minimum charge per request
    # Optional market price feed for BZZ/USD, used only to watch for drift
    # (#364): prices stay on the configured X402_BZZ_USD_RATE, reviewed by a
    # person, and an alert fires when the market price is above 90% or below 20%
    # of the configured rate.
    # Any JSON endpoint whose first numeric "usd" field is the price works, e.g.
    # https://api.coingecko.com/api/v3/simple/price?ids=swarm-bzz&vs_currencies=usd
    X402_BZZ_PRICE_FEED_URL: str = ""
    X402_BZZ_PRICE_FEED_INTERVAL_SECONDS: int = 900

    # === x402 Threshold Settings (Gnosis wallet - warnings) ===
    X402_XBZZ_WARN_THRESHOLD: float = 10.0  # Warn if xBZZ < threshold
    # xDAI pays Gnosis transaction gas. Advisory only — nothing is gated on it —
    # but at zero the node cannot submit anything and stamp purchases fail with
    # errors that do not mention funding, so it is worth warning well before
    # that. 0.1 is many thousands of transactions' worth at Gnosis gas prices.
    X402_XDAI_WARN_THRESHOLD: float = 0.1  # Warn if xDAI < threshold
    # The chequebook is a SPENDING balance — it pays other nodes for bandwidth
    # via SWAP, so it falls as the node is used. A threshold equal to whatever
    # was deposited means the warning returns on the first cheque written, which
    # makes it noise rather than a signal. Set below the funded level so it fires
    # when the balance has actually been drawn down.
    X402_CHEQUEBOOK_WARN_THRESHOLD: float = 4.0  # Warn if chequebook < threshold

    # === x402 Limits ===
    # Hard ceiling on what a single purchase or extend may cost the gateway.
    #
    # This setting existed from the start and was referenced nowhere — a cap
    # that appears in configuration and enforces nothing, which is worse than an
    # absent one because it reads as protection during review. It is enforced as
    # of #102, on POST /stamps/ and PATCH /stamps/{id}/extend alike.
    # Zero or negative disables it.
    X402_MAX_STAMP_BZZ: float = 5.0  # Max single stamp purchase in BZZ

    # Daily BZZ a single caller may spend through the stamp endpoints, keyed on
    # client IP. -1 disables the bound. See app/services/spend_budget.py for why
    # this counts money rather than batches, and why the key is the IP.
    #
    # 0.5 BZZ is roughly 25 small 24-hour batches a day, which is far more than
    # any observed legitimate caller and far less than the wallet.
    STAMP_DAILY_BZZ_PER_CALLER: float = 0.5
    STAMP_SPEND_BUDGET_STATE_FILE: str = "data/stamp_spend_budget.json"
    # Ceiling on everything the gateway spends in one UTC day, across every
    # path: direct purchases and extensions (paid or not), pool purchases and
    # top-ups, and batches bought for an external owner (#363). Every other
    # limit is per caller, per origin or per hour; this one bounds the total,
    # including through any bypass not yet found. -1 disables it.
    GATEWAY_DAILY_BZZ_CEILING: float = 20.0
    # Part of that ceiling open to unpaid spending (free-tier purchases and
    # extensions, and testnet-paid ones). Keeps headroom for the pool's own
    # purchases and top-ups, so free callers cannot starve it. -1 disables.
    GATEWAY_DAILY_BZZ_FREE_CEILING: float = 10.0

    # Paid purchase that Bee does not answer in time (#400). Bee's POST /stamps
    # waits for the on-chain transaction and names the batch only once it has
    # the receipt, on the request's own context: closing the connection early
    # leaves an unlabelled ("recovered") batch. So a paid purchase keeps Bee's
    # request open for up to STAMP_PURCHASE_BEE_TIMEOUT_SECONDS, answers 202
    # after SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS (the free tier's Bee timeout
    # too), and registers the batch when Bee answers. Only if that request
    # itself fails without an answer does the gateway look for the batch by its
    # label: STAMP_PURCHASE_LOOKUP_SECONDS in the request, then up to
    # STAMP_PURCHASE_BACKGROUND_LOOKUP_SECONDS in the background.
    SWARM_STAMP_PURCHASE_TIMEOUT_SECONDS: float = 120.0
    STAMP_PURCHASE_BEE_TIMEOUT_SECONDS: float = 900.0
    # Paid purchases waiting on Bee at once. Each holds a connection of the
    # shared Bee client (BEE_HTTP_MAX_CONNECTIONS) for up to STAMP_PURCHASE_BEE_TIMEOUT_SECONDS; the
    # cap keeps a hung Bee from starving uploads and health checks. Checked
    # before the payment is settled: a caller refused here is not charged.
    STAMP_MAX_CONCURRENT_PAID_PURCHASES: int = 10
    # On shutdown, how long to let paid purchases still waiting on Bee finish
    # before cutting them off. Keep the container's stop grace period (docker
    # stop_grace_period, systemd TimeoutStopSec) above uvicorn's graceful
    # shutdown timeout plus this.
    SHUTDOWN_PENDING_PURCHASE_GRACE_SECONDS: float = 25.0
    STAMP_PURCHASE_LOOKUP_SECONDS: float = 30.0
    STAMP_PURCHASE_BACKGROUND_LOOKUP_SECONDS: float = 900.0
    X402_RATE_LIMIT_PER_IP: int = 10  # Requests per minute per IP (for paying users)

    # === x402 Free Tier Settings ===
    # When enabled, users without x402 payment can still access with stricter rate limits
    X402_FREE_TIER_ENABLED: bool = True  # Allow non-paying users with rate limits
    X402_FREE_TIER_RATE_LIMIT: int = 3  # Requests per minute for free tier (lower than paid)

    # === x402 Access Control ===
    X402_BLACKLIST_IPS: str = ""  # Comma-separated blocked IPs
    X402_WHITELIST_IPS: str = ""  # Comma-separated free-access IPs

    # === x402 Audit Settings ===
    # Under data/, which is the persistent volume in docker-compose: logs/ was
    # inside the container and lost on every deploy (#375).
    X402_AUDIT_LOG_PATH: str = "data/x402_audit.jsonl"

    # Stored results of paid requests sent with an Idempotency-Key, kept 24 h
    # so a retry after a client timeout is not charged again (#359).
    X402_IDEMPOTENCY_STATE_FILE: str = "data/x402_idempotency.json"
    # Bound on stored entries; the oldest completed ones are evicted first.
    X402_IDEMPOTENCY_MAX_ENTRIES: int = 10000
    # Payment authorizations whose settlement got no answer, kept 24 h so a
    # retry of a possibly collected payment is never answered with a payable
    # 402, and work that already ran is not run again, across restarts (#553).
    X402_SETTLEMENT_UNKNOWN_STATE_FILE: str = "data/x402_settlement_unknown.json"
    # Longest wait for a write of that file on the request path. A write-ahead
    # that takes longer (a hung disk) refuses the payment with 503, unsettled.
    # Validated: > 0, at most 60, finite (nan would break the event loop's
    # timeout handling); anything else stops the gateway at startup.
    X402_SETTLEMENT_STATE_WRITE_TIMEOUT_SECONDS: float = Field(5.0, gt=0, le=60, allow_inf_nan=False)

    # === Base Chain Settings (for monitoring USDC receipts) ===
    BASE_RPC_URL: str = "https://sepolia.base.org"

    # The pay-to wallet's Base ETH balance is read for /health and the
    # gateway_base_eth_balance gauge as information only: the facilitator pays
    # settlement gas, so the wallet needs no ETH (#663). X402_BASE_ETH_WARN_THRESHOLD
    # and X402_BASE_ETH_CRITICAL_THRESHOLD were removed; set ones are ignored.

    # === Stamp Pool Settings ===
    # Stamp pool maintains pre-purchased stamps for low-latency provisioning.
    # When enabled, clients can request stamps immediately without waiting for
    # blockchain confirmation (~1 minute).
    STAMP_POOL_ENABLED: bool = False  # Master switch for stamp pool feature

    # Reserve configuration by depth level (JSON string or dict)
    # Format: {"depth": count} - depth 17=small, 20=medium, 22=large
    # Default: 1 small (depth 17), 1 medium (depth 20), 0 large (depth 22)
    STAMP_POOL_RESERVE_SMALL: int = 1   # Number of depth-17 stamps to keep in reserve
    STAMP_POOL_RESERVE_MEDIUM: int = 1  # Number of depth-20 stamps to keep in reserve
    STAMP_POOL_RESERVE_LARGE: int = 0   # Number of depth-22 stamps to keep in reserve

    # Pool monitoring settings
    STAMP_POOL_CHECK_INTERVAL_SECONDS: int = 900  # How often to check pool (15 minutes)
    # A batch the pool bought but Bee has not listed yet (Bee lists it only
    # after its chain listener processes BatchCreated, some blocks behind the
    # tip) is held, not dropped, for this long after the purchase. After that
    # it is treated as gone and removed with its ownership record.
    STAMP_POOL_UNLISTED_GRACE_SECONDS: int = Field(900, gt=0)
    # While any batch is held (bought, not usable yet), the background task
    # re-runs the TTL check this often instead of waiting for the next full
    # check, so the batch becomes available soon after Bee lists it usable.
    STAMP_POOL_HELD_RECHECK_SECONDS: int = Field(30, gt=0)
    # Hard ceiling on how many batches the pool may buy in a rolling hour,
    # across every depth and every code path.
    #
    # This is not a tuning knob, it is a blast radius. A staging node once bought
    # 82 batches against a target of 5 and spent ~8.9 BZZ; one mechanism was found
    # and fixed, and it accounts for five per restart, not seventy. The rest was
    # never identified (#271). A ceiling makes the cause irrelevant: whatever the
    # defect, it cannot spend past this.
    #
    # 10/hour is far above any legitimate need — a target of five, fully drained
    # and rebought, is five — and far below what an unbounded loop costs.
    STAMP_POOL_MAX_PURCHASES_PER_HOUR: int = 10

    # Daily allowance of pooled batches per calling origin.
    # Format: "https://app.example=50,https://dev.app.example=20"
    #
    # The pool pre-buys batches and pays to keep them alive, and /pool/acquire had
    # no gate at all — 3,866 acquire calls in a day drove 40 replacement purchases
    # on staging. The main consumer is a static browser app with no backend and no
    # identity of its own, so there is no address to allow-list and no key it could
    # sign with; an origin with a budget is the control that fits.
    #
    # Origin is attribution, not authentication. A browser will not let one site
    # forge another's, so this does stop other WEBSITES spending your postage. Any
    # non-browser client can claim any origin, so the BUDGET is what protects you —
    # a forged origin consumes that origin's allowance and no more.
    POOL_DAILY_ALLOWANCES: str = ""
    # Allowance for origins not listed above, including callers that send no
    # Origin at all: CLIs, SDKs, server-to-server.
    #
    # -1 means unlimited, which is the behaviour before this existed, and is the
    # default so that deploying changes nothing until allowances are deliberately
    # configured. A limit that arrives unannounced breaks callers.
    POOL_DEFAULT_DAILY_ALLOWANCE: int = -1
    # Most batches of one size a single client (IPv4 address, or IPv6 /64)
    # may take per day within any origin's allowance (#366). The Origin header is
    # set by the caller, so without this one client can spend a partner app's
    # whole allowance, or the shared one. -1 = no per-address limit.
    POOL_ALLOWANCE_PER_IP: int = -1
    POOL_ALLOWANCE_STATE_FILE: str = "data/pool_allowance.json"
    # Premium charged for taking a pre-bought batch from the pool instead of
    # buying one, as a percentage on top of what the batch itself costs.
    # 0 = at cost, 100 = double.
    #
    # The pool is not the same product as a purchase. The operator has already
    # spent the capital, is paying to keep the batch alive whether or not anyone
    # takes it, and carries the risk of it expiring unused — in exchange the
    # caller waits seconds instead of a minute. That convenience is the thing
    # being sold, and it has a real cost behind it.
    X402_POOL_MARKUP_PERCENT: int = 100

    # Whether a settled x402 payment is allowed to bypass the pool's daily
    # allowance. A bypass is only defensible when the payment is worth
    # something: on a testnet, USDC is free from a faucet, so honouring it
    # would replace a bounded giveaway with an unbounded one.
    #
    # Production ran X402_NETWORK=base-sepolia against the public x402.org
    # facilitator when paid pool access was written, so shipping the bypass
    # unguarded would have made the allowance meaningless there — capped only
    # by STAMP_POOL_MAX_PURCHASES_PER_HOUR, about 4 BZZ a day against a wallet
    # holding 16.
    #
    # Set this true only where the paid path needs exercising against a testnet
    # (staging). It has no effect on a mainnet network, where the bypass is
    # always honoured.
    X402_ALLOW_TESTNET_PAID_BYPASS: bool = False
    STAMP_POOL_MIN_TTL_HOURS: int = 24  # Top up if TTL below this
    STAMP_POOL_TOPUP_HOURS: int = 168   # How much TTL to add (1 week)
    STAMP_POOL_LOW_RESERVE_THRESHOLD: int = 1  # Alert when reserve drops to this level

    # Stamp duration for new pool stamps (in hours)
    STAMP_POOL_DEFAULT_DURATION_HOURS: int = 168  # 1 week default for pool stamps

    # Immediate replenishment: when true, purchasing a replacement stamp starts
    # immediately (async) when a stamp is released from the pool
    STAMP_POOL_IMMEDIATE_REPLENISH: bool = True

    # State persistence: file path for persisting pool state across restarts
    STAMP_POOL_STATE_FILE: str = "data/pool_state.json"

    # Stamp ownership: file path for persisting stamp ownership records
    STAMP_OWNERSHIP_FILE: str = "data/stamp_owners.json"
    # When a batch is absent from the ownership registry, may any caller use it?
    #
    # False (the default) fails closed. True restores the pre-#312 behaviour and
    # exists for one situation: the registry file is lost, every batch becomes
    # untracked at once, and legitimate owners would be locked out of batches
    # they paid for. Turn it on to recover, re-register, and turn it off again.
    STAMP_OWNERSHIP_ALLOW_UNTRACKED: bool = False

    # === Debug Proxy (read-only Bee diagnostics, signature-gated) ===
    # Comma-separated 0x addresses allowed to read Bee diagnostics via
    # GET /api/v1/debug/bee/{path}. Access requires an EIP-191 signature from one
    # of these addresses over "swarm-connect-debug:<unix_ts>" (headers
    # X-Debug-Address optional, X-Debug-Timestamp, X-Debug-Signature). Empty =>
    # endpoint disabled (404). Addresses are public identifiers, not secrets.
    DEBUG_ALLOWED_ADDRESSES: str = ""
    DEBUG_SIG_MAX_AGE_SECONDS: int = 300  # signature freshness window (replay guard)

    # Addresses permitted to trigger POST /api/v1/pool/check, which SPENDS BZZ
    # by purchasing postage batches. Deliberately a separate list from
    # DEBUG_ALLOWED_ADDRESSES: reading the node's diagnostics and spending the
    # gateway's money are different privileges, and an operator trusted with the
    # former is not automatically trusted with the latter.
    # Empty => the endpoint answers 404. That is the safe default, and it closes
    # the exposure on any deployment that has not configured it.
    POOL_ADMIN_ADDRESSES: str = ""

    # === Flow B: Gnosis chain client (buy postage batches for an external owner) ===
    # Signs/sends approve + createBatch on Gnosis so a batch can be owned by an
    # arbitrary address. The signing key is SENSITIVE — handle like NOTARY_PRIVATE_KEY
    # (env/secret, never logged). Drives POST /api/v1/stamps/for-owner (#228).
    GNOSIS_RPC_URL: Optional[str] = None
    GNOSIS_PRIVATE_KEY: Optional[str] = None  # funded Gnosis wallet (xBZZ + xDAI), pays for batches
    GNOSIS_CHAIN_ID: int = 100  # 100 = Gnosis mainnet, 11155111 = Sepolia testnet
    # Contract/token addresses default per chain id when unset (see gnosis_chain.py).
    POSTAGE_STAMP_CONTRACT_ADDRESS: Optional[str] = None
    BZZ_TOKEN_ADDRESS: Optional[str] = None

    # === Flow B: buy postage batch for an external owner — endpoint (#228) + guards (#230) ===
    # POST /api/v1/stamps/for-owner. SPENDS the gateway's Gnosis funds, so it is OFF by
    # default and gated by an owner allow-list + hard alpha caps.
    STAMP_PURCHASE_FOR_OTHERS_ENABLED: bool = False  # master toggle (router 404s when off)
    STAMP_FOR_OTHERS_REQUIRE_WHITELIST: bool = True   # require owner in the allow-list
    STAMP_FOR_OTHERS_OWNER_WHITELIST: str = ""        # comma-separated 0x owner addresses allowed
    STAMP_FOR_OTHERS_MAX_DEPTH: int = 22              # cap batch depth (capacity)
    STAMP_FOR_OTHERS_MAX_BZZ: float = 1.0             # cap BZZ spent per batch
    STAMP_FOR_OTHERS_MAX_DURATION_HOURS: int = 168    # cap TTL (1 week)
    STAMP_FOR_OTHERS_FREE_TIER_ENABLED: bool = False  # free creation OFF by default (real BZZ spend)
    # Signer (GNOSIS_PRIVATE_KEY) wallet thresholds for preflight + metrics (#231).
    GNOSIS_XDAI_CRITICAL_THRESHOLD: float = 0.005     # block (503) if xDAI below this (no gas)
    GNOSIS_XDAI_WARN_THRESHOLD: float = 0.05
    GNOSIS_XBZZ_WARN_THRESHOLD: float = 0.5           # warn if xBZZ (BZZ units) below this

    # === Notary/Provenance Signing Settings ===
    # The notary feature allows the gateway to sign documents with an authoritative timestamp.
    # This provides proof that a document existed at a specific time, signed by the gateway.
    NOTARY_ENABLED: bool = False  # Master switch for notary signing feature
    NOTARY_PRIVATE_KEY: Optional[str] = None  # Hex-encoded private key for signing (without 0x prefix)
    # Deepest nesting of objects and arrays accepted in a document sent with
    # sign=notary (#695). Separate from MAX_JSON_DEPTH (20, for JSON request
    # bodies): notary documents are user content and can nest further. The
    # upper bound keeps signing within Python's recursion limit: the signed
    # document is re-encoded with json.dumps(indent=2), whose pure-Python
    # encoder recurses once per level. A RecursionError there is answered
    # 400 JSON_TOO_DEEP as well, never 500.
    NOTARY_MAX_JSON_DEPTH: int = Field(64, ge=1, le=1000)

    # === Stamp Propagation Timing ===
    STAMP_PROPAGATION_SECONDS: int = 120  # Expected propagation delay after purchase (~2 minutes)

    # === Upload Limits ===
    MAX_UPLOAD_SIZE_MB: int = 10  # Maximum file upload size in megabytes
    # Largest body GET /data/{ref} will fetch from Bee and return (#353). The
    # download is buffered to detect the content type, and it can be any Swarm
    # reference, not only ones uploaded here, so without a cap a few requests
    # for large content could exhaust memory and the chequebook.
    MAX_DOWNLOAD_SIZE_MB: int = Field(25, ge=1)
    # Limits on the TAR archive of POST /data/manifest (#694). It is parsed
    # before the payment is settled, so these keep a refused archive cheap.
    # The archive must be uncompressed, so its content is bounded by
    # MAX_UPLOAD_SIZE_MB; these bound what that content may describe.
    MANIFEST_MAX_MEMBERS: int = Field(10_000, ge=1)       # entries of any type
    MANIFEST_MAX_PATH_BYTES: int = Field(1024, ge=1)      # one entry's path, UTF-8
    MANIFEST_MAX_PATH_DEPTH: int = Field(64, ge=1)        # path components
    # One PAX extended header or GNU long name/link header, in bytes. Global PAX
    # headers and sparse entries are refused whatever their size.
    MANIFEST_MAX_EXTENDED_HEADER_BYTES: int = Field(64 * 1024, ge=512)
    # Total time allowed for fetching one download from Bee. httpx2 timeouts
    # apply per read, so a slow trickle could otherwise hold the request open.
    DOWNLOAD_TIMEOUT_SECONDS: int = Field(120, ge=1)

    # === Shared outbound HTTP client (Bee API, Base RPC) ===
    # Connection limits of the shared httpx2 client (app/services/http_client.py).
    # The defaults are httpx2's own defaults, written out.
    BEE_HTTP_MAX_CONNECTIONS: int = Field(100, ge=1)
    BEE_HTTP_MAX_KEEPALIVE_CONNECTIONS: int = Field(20, ge=0)
    BEE_HTTP_KEEPALIVE_EXPIRY_SECONDS: float = Field(5.0, ge=0, allow_inf_nan=False)
    # Self-recovery of the shared client (#587), a backstop since the switch
    # to httpcore2 (#595), which fixed the leak. httpcore 1.0.9 kept a
    # connection slot forever when a request is cancelled right after the pool
    # gives it a new connection, so cancellations under load can fill the pool
    # with slots that hold no request, and every call then fails with
    # PoolTimeout. The client is replaced only when all three hold: this many
    # PoolTimeouts in a row, at least BEE_HTTP_POOL_STUCK_FRACTION of
    # BEE_HTTP_MAX_CONNECTIONS held by such stuck connections, and a probe of
    # Bee's /health on a new connection answering. Attempts are at least
    # BEE_HTTP_POOL_RECOVERY_COOLDOWN_SECONDS apart.
    BEE_HTTP_POOL_RECOVERY_THRESHOLD: int = Field(3, ge=1)
    BEE_HTTP_POOL_STUCK_FRACTION: float = Field(0.25, gt=0, le=1, allow_inf_nan=False)
    BEE_HTTP_POOL_RECOVERY_COOLDOWN_SECONDS: float = Field(60.0, ge=0, allow_inf_nan=False)

    # === Flood resilience (#588) ===
    # Cap on Bee calls in flight at once through the shared client
    # (app/services/bee_gate.py). Only calls to SWARM_BEE_API_URL are counted;
    # Base RPC is not. A call made while serving a request waits at most
    # BEE_CALL_SLOT_WAIT_SECONDS for a slot, then the request gets
    # 503 BEE_BUSY with Retry-After instead of queueing behind the pool.
    # BEE_RESERVED_BACKGROUND_CALLS slots are kept for work outside requests
    # (the /health snapshot, stamp pool, metrics poller), so a flood cannot
    # starve it. Uploads and downloads (bzz, bytes, chunks) made by requests
    # hold at most BEE_MAX_CONCURRENT_TRANSFERS slots, so long transfers cannot
    # starve short calls. Bee work of a request whose payment has settled waits
    # up to BEE_BACKGROUND_SLOT_WAIT_SECONDS, like background work.
    # Left unset, the three sizes follow BEE_HTTP_MAX_CONNECTIONS at 64%, 8%
    # and 24% of it (64/8/24 of the default 100; 26/3/10 of 40), so lowering
    # the pool keeps a valid gate. Set explicitly, they are used as given. The
    # resulting cap must be below BEE_HTTP_MAX_CONNECTIONS; the gateway refuses
    # to start otherwise (a pool of 1 leaves no room for a gate: turn it off).
    # The proportions are a judgement, not measured.
    BEE_CALL_GATE_ENABLED: bool = True
    BEE_MAX_CONCURRENT_CALLS: Optional[int] = Field(None, ge=1)
    BEE_RESERVED_BACKGROUND_CALLS: Optional[int] = Field(None, ge=0)
    BEE_MAX_CONCURRENT_TRANSFERS: Optional[int] = Field(None, ge=1)
    BEE_CALL_SLOT_WAIT_SECONDS: float = Field(2.0, ge=0, le=60, allow_inf_nan=False)
    BEE_BACKGROUND_SLOT_WAIT_SECONDS: float = Field(30.0, ge=0, le=600, allow_inf_nan=False)
    BEE_BUSY_RETRY_AFTER_SECONDS: int = Field(5, ge=1, le=3600)
    # /health and / are served from a snapshot of the Bee node summary and the
    # wallet balances, rebuilt at most once per HEALTH_SNAPSHOT_TTL_SECONDS by a
    # single background refresh. A stale snapshot is served while it refreshes.
    # A refresh is abandoned after HEALTH_SNAPSHOT_REFRESH_TIMEOUT_SECONDS. With
    # no snapshot yet (just after startup) a request waits at most
    # HEALTH_SNAPSHOT_FIRST_WAIT_SECONDS for the first one; keep this below the
    # Docker healthcheck timeout (10 s).
    HEALTH_SNAPSHOT_TTL_SECONDS: float = Field(15.0, gt=0, le=3600, allow_inf_nan=False)
    HEALTH_SNAPSHOT_REFRESH_TIMEOUT_SECONDS: float = Field(20.0, gt=0, le=600, allow_inf_nan=False)
    HEALTH_SNAPSHOT_FIRST_WAIT_SECONDS: float = Field(5.0, ge=0, le=60, allow_inf_nan=False)
    # A snapshot whose last refresh failed and that is older than this is too
    # old to trust (#589): /health reports `degraded` and paid requests are
    # refused before payment. Never less than TTL + refresh timeout.
    HEALTH_SNAPSHOT_MAX_TRUSTED_AGE_SECONDS: float = Field(60.0, gt=0, le=86400, allow_inf_nan=False)
    # Heaviest callers, per window, without exposing who they are: callers are
    # keyed by a keyed hash of their grouped address (IPv6 by /64). Metrics carry
    # only ranks; the WARNING log line carries the hash tag. The hash key is
    # random per process unless TOP_CALLERS_HASH_KEY is set (a secret: set it in
    # the environment only), in which case an operator can compute the tag of a
    # suspected address and tags stay the same across restarts.
    TOP_CALLERS_ENABLED: bool = True
    TOP_CALLERS_WINDOW_SECONDS: int = Field(60, ge=5, le=3600)
    TOP_CALLERS_N: int = Field(5, ge=1, le=20)
    TOP_CALLERS_MAX_TRACKED: int = Field(10000, ge=10, le=1000000)
    TOP_CALLERS_LOG_MIN_REQUESTS: int = Field(300, ge=1)
    TOP_CALLERS_HASH_KEY: str = ""

    # === Chunk Upload (stamped-chunk forwarding, Flow A) ===
    # When enabled, the gateway forwards a single client-supplied PRE-STAMPED chunk
    # to the Bee node's POST /chunks endpoint using the Swarm-Postage-Stamp header.
    # The client controls the postage stamp; the gateway is a thin forwarder and does
    # NOT verify the stamp signature/owner (Bee does that).
    CHUNK_UPLOAD_ENABLED: bool = False  # Master switch for chunk forwarding feature
    # A single Swarm chunk is at most an 8-byte span prefix + 4096 bytes of payload.
    CHUNK_UPLOAD_MAX_BYTES_PER_REQUEST: int = 4104  # Hard cap on the chunk body size
    # Free tier for chunk uploads: a per-IP daily byte quota, independent of the
    # x402 (stamp/data) free tier. Opt in per request with header X-Payment-Mode: free.
    CHUNK_UPLOAD_FREE_TIER_ENABLED: bool = True  # Allow free chunk uploads within a daily quota
    CHUNK_UPLOAD_FREE_TIER_MB_PER_DAY: int = 100  # Free bytes per IP per UTC day (1 MB = 10^6 bytes)

    # === Bandwidth Credit Ledger ===
    # Prepaid, byte-denominated credit balances keyed by client address. One x402
    # payment tops up a balance; each chunk upload debits bytes from it. This avoids
    # the per-request minimum-price floor collapsing onto every tiny chunk.
    BANDWIDTH_CREDIT_STATE_FILE: str = "data/bandwidth_credit.json"  # Ledger persistence path
    # Bandwidth price used to convert an x402 top-up payment into byte credit.
    X402_BANDWIDTH_USD_PER_GB: float = 0.10  # USD per GB of upload bandwidth (1 GB = 10^9 bytes)
    # Minimum top-up so a single x402 payment clears the per-request price floor.
    BANDWIDTH_CREDIT_MIN_TOPUP_MB: int = 100  # Minimum credit top-up in MB (1 MB = 10^6 bytes)
    # Upper bound on a single top-up. The amount is priced before it is credited,
    # so economics already discourage an absurd request — but that guarantee
    # depends on the pricing and crediting paths agreeing about the number, which
    # is exactly what could not be assumed before they were made to share one
    # parser. A ceiling makes any future divergence bounded rather than unbounded.
    # 1 TB, far above any legitimate top-up.
    BANDWIDTH_CREDIT_MAX_TOPUP_MB: int = 1_000_000

    # === Request Body Limits ===
    MAX_JSON_BODY_BYTES: int = 1_048_576  # Maximum request body size, any Content-Type except upload routes (1 MB, #717)
    MAX_JSON_DEPTH: int = 20  # Maximum JSON nesting depth

    # === Global Rate Limiting ===
    # Number of proxies between the internet and this application, used to
    # locate the caller in X-Forwarded-For. See app/core/client_ip.py.
    #
    # 1 is correct for the standard deployment: Caddy terminates TLS and
    # forwards to the gateway's port published on host loopback (inside the
    # container the peer is then believed to be the Docker bridge address; not
    # measured on the hosts). Raise it if a CDN or load balancer is
    # added in front, and set it to 0 if the application is exposed directly, in
    # which case forwarding headers are ignored rather than half-trusted.
    #
    # Too LOW (fewer than the real number of proxies) reads an address one of
    # our own proxies added, so every caller behind it shares one budget, which
    # over-limits and is visible as complaints. Too HIGH reads an entry further
    # left, which the caller wrote, so a caller who sends the header picks their
    # own identity, which under-limits and is visible as nothing at all. A
    # header with fewer entries than the setting falls back to the direct peer.
    TRUSTED_PROXY_HOPS: int = 1

    # The connection peers whose X-Forwarded-For is read (#723), and whose
    # X-Forwarded-Proto sets the request scheme (#721), comma-separated
    # networks or addresses. From any other peer the header is ignored and the
    # peer itself is the caller, so a caller who reaches the gateway without
    # going through the proxy cannot pick a new identity per request. The
    # default is loopback plus the private ranges (DEFAULT_TRUSTED_PROXY_CIDRS),
    # meant to cover the hosted Docker setup whichever peer it presents (that
    # the hosted peer is in it is a hypothesis, not measured on the hosts); a
    # peer outside it is logged once. `*` trusts any peer, the behaviour before
    # #723. Not used when TRUSTED_PROXY_HOPS is 0, but still validated: an
    # invalid entry fails at startup whatever the hops, an empty list only
    # with hops above 0. IPv4-mapped IPv6 entries are refused; use IPv4.
    TRUSTED_PROXY_CIDRS: str = DEFAULT_TRUSTED_PROXY_CIDRS

    RATE_LIMIT_ENABLED: bool = True  # Enable global rate limiting
    RATE_LIMIT_PER_MINUTE: int = 60  # Requests per minute per IP
    RATE_LIMIT_BURST: int = 10  # Extra burst capacity above per-minute limit

    # === Metrics/Monitoring ===
    METRICS_ENABLED: bool = True  # Expose /metrics endpoint for Prometheus
    METRICS_BALANCE_POLL_SECONDS: int = 60  # How often to poll wallet balances for metrics
    GATEWAY_ENVIRONMENT: str = "development"  # Environment label (development/staging/production)

    # === CORS Settings ===
    # Enable CORS for browser-based SDK usage (e.g., React/Vite frontends)
    CORS_ALLOWED_ORIGINS: str = "*"  # Comma-separated origins or "*" for all
    CORS_ALLOW_CREDENTIALS: bool = False  # Must be False when using "*" origins

    def get_cors_origins(self) -> List[str]:
        """Parse CORS allowed origins from comma-separated string.

        Returns ["*"] for wildcard, or list of specific origins.
        """
        if self.CORS_ALLOWED_ORIGINS == "*":
            return ["*"]
        return [origin.strip() for origin in self.CORS_ALLOWED_ORIGINS.split(",") if origin.strip()]

    @field_validator("X402_NETWORK", "X402_FACILITATOR_URL", "X402_PAY_TO_ADDRESS", mode="before")
    @classmethod
    def strip_x402_strings(cls, v):
        """Normalise once, so the startup check and the payment code see the
        same value: a trailing space passed validation and then broke every
        payment with a KeyError (#370)."""
        return v.strip() if isinstance(v, str) else v

    @field_validator("X402_PROTOCOL_VERSIONS", mode="before")
    @classmethod
    def check_x402_protocol_versions(cls, v):
        """Normalise to "1", "1,2" or "2"; refuse anything else (#607)."""
        return ",".join(str(n) for n in parse_x402_protocol_versions(v))

    def x402_protocol_versions(self) -> tuple:
        """The accepted x402 versions as sorted ints, for example (1, 2)."""
        return parse_x402_protocol_versions(self.X402_PROTOCOL_VERSIONS)

    @model_validator(mode="after")
    def check_bee_call_gate(self):
        """The Bee call cap must sit below the client's connection limit (#588).

        At or above it, a flood fills the pool before the gate refuses
        anything, which is the PoolTimeout the gate exists to replace.
        """
        pool = self.BEE_HTTP_MAX_CONNECTIONS
        if self.BEE_MAX_CONCURRENT_CALLS is None:
            self.BEE_MAX_CONCURRENT_CALLS = max(1, min(pool - 1, round(pool * 0.64)))
        calls = self.BEE_MAX_CONCURRENT_CALLS
        if self.BEE_RESERVED_BACKGROUND_CALLS is None:
            self.BEE_RESERVED_BACKGROUND_CALLS = min(calls - 1, max(1, round(pool * 0.08)))
        reserved = self.BEE_RESERVED_BACKGROUND_CALLS
        if self.BEE_MAX_CONCURRENT_TRANSFERS is None:
            self.BEE_MAX_CONCURRENT_TRANSFERS = max(1, min(calls - reserved, round(pool * 0.24)))
        if not self.BEE_CALL_GATE_ENABLED:
            return self
        problems = []
        if self.BEE_MAX_CONCURRENT_CALLS >= self.BEE_HTTP_MAX_CONNECTIONS:
            problems.append("BEE_MAX_CONCURRENT_CALLS must be below BEE_HTTP_MAX_CONNECTIONS")
        if self.BEE_RESERVED_BACKGROUND_CALLS >= self.BEE_MAX_CONCURRENT_CALLS:
            problems.append("BEE_RESERVED_BACKGROUND_CALLS must be below BEE_MAX_CONCURRENT_CALLS")
        elif self.BEE_MAX_CONCURRENT_TRANSFERS > self.BEE_MAX_CONCURRENT_CALLS - self.BEE_RESERVED_BACKGROUND_CALLS:
            problems.append("BEE_MAX_CONCURRENT_TRANSFERS must be at most "
                            "BEE_MAX_CONCURRENT_CALLS - BEE_RESERVED_BACKGROUND_CALLS")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @field_validator("TRUSTED_PROXY_CIDRS", mode="before")
    @classmethod
    def check_trusted_proxy_cidrs(cls, v):
        """Fail at startup on an invalid entry; store the entries stripped (#723)."""
        parsed = parse_trusted_proxy_cidrs(v)
        if parsed == TRUST_ANY_PEER:
            return TRUST_ANY_PEER
        return ",".join(e.strip() for e in v.split(",") if e.strip())

    @model_validator(mode="after")
    def check_trusted_proxies_listed(self):
        """An empty list with hops above 0 is refused (#723).

        It would ignore every X-Forwarded-For and put every caller behind the
        proxy in one bucket. It is more likely an empty variable than intent;
        TRUSTED_PROXY_HOPS=0 says "ignore the headers" explicitly.
        """
        if self.TRUSTED_PROXY_HOPS > 0 and parse_trusted_proxy_cidrs(self.TRUSTED_PROXY_CIDRS) == ():
            raise ValueError(
                "TRUSTED_PROXY_CIDRS is empty but TRUSTED_PROXY_HOPS is above 0: list the "
                "proxy's network, use * for any peer, or set TRUSTED_PROXY_HOPS=0 to ignore "
                "forwarding headers"
            )
        return self

    @field_validator("X402_BLACKLIST_IPS", "X402_WHITELIST_IPS", mode="before")
    @classmethod
    def empty_str_to_empty(cls, v: str) -> str:
        """Ensure empty strings remain empty, not None."""
        return v if v else ""

    def get_blacklist_ips(self) -> List[str]:
        """Parse blacklist IPs from comma-separated string."""
        if not self.X402_BLACKLIST_IPS:
            return []
        return [ip.strip() for ip in self.X402_BLACKLIST_IPS.split(",") if ip.strip()]

    def get_whitelist_ips(self) -> List[str]:
        """Parse whitelist IPs from comma-separated string."""
        if not self.X402_WHITELIST_IPS:
            return []
        return [ip.strip() for ip in self.X402_WHITELIST_IPS.split(",") if ip.strip()]

    def get_stamp_for_others_whitelist(self) -> List[str]:
        """Parse the for-owner allow-list into lowercased 0x addresses."""
        if not self.STAMP_FOR_OTHERS_OWNER_WHITELIST:
            return []
        return [a.strip().lower() for a in self.STAMP_FOR_OTHERS_OWNER_WHITELIST.split(",") if a.strip()]

    def get_debug_allowed_addresses(self) -> List[str]:
        """Parse the debug allow-list into lowercased 0x addresses."""
        if not self.DEBUG_ALLOWED_ADDRESSES:
            return []
        return [a.strip().lower() for a in self.DEBUG_ALLOWED_ADDRESSES.split(",") if a.strip()]

    def get_pool_daily_allowances(self) -> dict:
        """Parse POOL_DAILY_ALLOWANCES into {normalised_origin: limit}."""
        out = {}
        if not self.POOL_DAILY_ALLOWANCES:
            return out
        from urllib.parse import urlparse
        for entry in self.POOL_DAILY_ALLOWANCES.split(","):
            entry = entry.strip()
            if not entry or "=" not in entry:
                continue
            origin, _, raw = entry.rpartition("=")
            try:
                limit = int(raw.strip())
            except ValueError:
                continue
            p = urlparse(origin.strip())
            if p.scheme and p.hostname:
                out[f"{p.scheme.lower()}://{p.hostname.lower()}"] = limit
        return out

    def paid_bypass_is_honoured(self) -> bool:
        """Whether a settled x402 payment may bypass the pool daily allowance.

        True on a mainnet network, or on a testnet when the operator has
        explicitly opted in. Testnet USDC costs nothing to obtain, so a payment
        settled there is not evidence that anyone paid for anything.
        """
        if self.X402_ALLOW_TESTNET_PAID_BYPASS:
            return True
        return not is_testnet_network(self.X402_NETWORK)

    def get_pool_admin_addresses(self) -> List[str]:
        """Parse the pool-admin allow-list into lowercased 0x addresses."""
        if not self.POOL_ADMIN_ADDRESSES:
            return []
        return [a.strip().lower() for a in self.POOL_ADMIN_ADDRESSES.split(",") if a.strip()]

    def get_stamp_pool_reserve_config(self) -> dict:
        """Get stamp pool reserve configuration as {depth: count} dict.

        Only includes depths with count > 0.
        Maps: small=17, medium=20, large=22
        """
        config = {}
        if self.STAMP_POOL_RESERVE_SMALL > 0:
            config[17] = self.STAMP_POOL_RESERVE_SMALL
        if self.STAMP_POOL_RESERVE_MEDIUM > 0:
            config[20] = self.STAMP_POOL_RESERVE_MEDIUM
        if self.STAMP_POOL_RESERVE_LARGE > 0:
            config[22] = self.STAMP_POOL_RESERVE_LARGE
        return config

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",  # Ignore extra fields from .env
        # A validation error otherwise echoes its input, and for a missing
        # required field that input is every setting, signing keys included.
        # Startup errors end up in container logs and the deploy job's log tail.
        hide_input_in_errors=True,
    )


@lru_cache()  # Cache the settings object for performance
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
