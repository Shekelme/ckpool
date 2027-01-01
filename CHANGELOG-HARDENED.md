# Hardened fork changelog

## Unreleased (2027-01-02)

- Fix IPC cache ownership link dependency in reject_stats and test cleanup.
- Default to 2% and the fork maintainer's mainnet address; explicit numeric
  zero disables donations. Valid positive percentage and recipient overrides
  remain supported.
- Invalid supplied donation fields restore both default settings, with a
  warning. Continue mining with a validated default; never silently disable
  an enabled donation because of an invalid override.
- Allow the Regtest block audit to use a separate config and verify fallback.

## 1.9.2-hardened.1 (experimental snapshot, 2027-01-01)

Based on CKPool 1.9.2 at c7f288b121c8c25bb48a3dab3a2b46a42afa802c.

- Exact Regtest target comparison for local SV1 solutions.
- Cache complete IPC templates for fallback block reconstruction.
- Persist pending blocks before submission.
- Retry unresolved RPC delivery, with bounded retry rounds.
- Distinguish known blocks and active-chain confirmation.
- Include Regtest miner, replay, block audit and mempool load scripts.
- Make fork donations opt-in with explicit mainnet recipient; retain upstream
  attribution and donation option.
- Document lab evidence and known limitations in HARDENING.md.

The core patches were exercised in Regtest. The initial public snapshot
passed all 21 stock tests after the link fix; blocks 122–124 passed payout
audits. The revised default/fallback policy requires fresh qualification.
