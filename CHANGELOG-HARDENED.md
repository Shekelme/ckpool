# Hardened fork changelog

## Unreleased (2027-01-02)

- Fix IPC cache ownership link dependency in reject_stats and test cleanup.
- Keep mining when an explicitly configured donation address cannot be
  validated or encoded: warn and use the validated network default, or disable
  donation if no usable recipient exists. Missing mainnet opt-in remains off.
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

The core patches were exercised in Regtest; the public snapshot and donation
change require full build and additional Regtest qualification.
