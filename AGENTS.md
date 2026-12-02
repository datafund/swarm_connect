# AGENTS.md

Instructions for AI agents that use or change this repository.

## Using this package

The Provenance Gateway is a FastAPI service in front of a Swarm Bee node. It sells postage stamps, stores and returns data, adds an optional notary signature to uploads, and takes payment with x402. To call it over HTTP, follow the skill in [skills/swarm-provenance-gateway/SKILL.md](skills/swarm-provenance-gateway/SKILL.md). Production x402 payments are real USDC on Base mainnet.

Safe defaults:

- Start with verification: downloading and checking a notary-signed receipt needs no wallet and no payment.
- Then use the free tier (`X-Payment-Mode: free`) or the staging gateway (`https://provenance-gateway.dev.datafund.io`, Base Sepolia test USDC).
- Never spend (an x402 payment, a stamp purchase or an on-chain transaction) without the user's explicit approval of the amount.
- Always set a per-payment cap in your client, and refuse any 402 above it.
- Never put a private key in a command line, in a file in the repository or in the conversation. Read it from an environment variable, such as `X402_PRIVATE_KEY` in the samples in `docs/samples/`.
- Alpha software; anchoring is on Base Sepolia (testnet); see the Status and Regulations sections of the skill, including the rule on personal data.

## Working on this repository

Run the tests as CI does (Python 3.12) before you propose a change. They are hermetic: no live gateway is contacted.

```bash
python -m pip install --no-deps --require-hashes -r requirements.lock -r requirements-dev.lock
python -m pip check
SWARM_BEE_API_URL=http://localhost:1 python -m pytest -q
```

For setup, branches, architecture and conventions, read [CLAUDE.md](CLAUDE.md).
