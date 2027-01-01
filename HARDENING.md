# CKPool Hardened — experimental snapshot

Modified 2027-01-01 and 2027-01-02. Upstream: Con Kolivas and contributors, CKPool 1.9.2,
commit [c7f288b](https://github.com/ckolivas/ckpool/commit/c7f288b121c8c25bb48a3dab3a2b46a42afa802c).
The original copyright, AUTHORS and GPLv3 license are retained.

**Not production-qualified.** The five core changes below were tested together
incrementally in an isolated Bitcoin Core 32.1 Regtest lab. The initial public snapshot subsequently compiled with Mining IPC and SV2;
all 21 stock tests passed after a test-only IPC cleanup link fix. Normal
zero, default-recipient 0.5%, and custom-recipient 0.5% payouts were verified
on blocks 122–124 before the latest donation policy. The revised 2% default
and invalid-input fallback still require fresh Regtest qualification. No real BTC was mined, no mainnet deployment
has been tested, and no claim of exhaustive security review is made.

## Changes and rationale

1. **Regtest proof of work.** Compare SHA256d against the job's compact target
   on Regtest; network difficulty accounting is floored at 1 and otherwise
   prevents easy Regtest solutions from reaching the submission path. The
   mainnet solution-detection rule is unchanged.
2. **IPC template cache.** Retain serialized template bytes with the workbase
   before advertising a job. If the Mining IPC connection disappears, rebuild
   the complete block from the cached template and the original solved coinbase
   and submit over JSON-RPC, rather than fetching the missing remote template.
3. **Persistent pending blocks.** Save the full local candidate before
   submission as a mode-0600 hex file with a height and hash in the name.
   Write a temporary file, fsync, rename, fsync the directory. A write failure
   does not prevent an otherwise possible network submission.
4. **RPC submission retries.** Attempt configured nodes during the retry loop,
   including when the current node is unavailable. Use monotonic time and
   exponential backoff capped at ten seconds, with a 300-second retry budget.
   The budget is NOT a hard bound on individual synchronous RPC calls.
5. **Active-chain verification.** Distinguish RPC duplicate from acceptance.
   Verify the exact block hash at the expected height on a configured node
   before reporting a local SV1 block as confirmed. Known non-active blocks
   remain distinct from blocks on the active chain; this is a snapshot, not
   permanent finality.
6. **Independent recovery (lab only).** The included Python Replay 0.3
   validates candidates, retries A/B in parallel, retains pending files until
   both nodes know the block, archives active/side branches, and tracks reorgs.
   It uses only fixed, local Regtest endpoints, not production RPC.
7. **Donation policy (2027-01-02).** The default is 2% to the fork maintainer
   on mainnet; explicit numeric zero disables it. Valid positive percentages
   (0.1–99.9) and valid recipients are configurable. Missing individual
   settings select their defaults. Invalid supplied values restore both 2%
   and the validated network default, with a warning. Existing test network
   default recipients remain unchanged. Internal failure to obtain a usable
   script prevents publication of jobs rather than silently dropping the payout.
   Scope: pool-generated coinbases; existing SV2 Job Declaration is unchanged.

## Evidence from the lab, 2027-01-01

Linux x86_64, Bitcoin Core 32.1, three connected Regtest nodes A/B/C;
CKPool uses A (IPC/RPC) and B (backup RPC); C is a P2P-only observer.
One software miner speaks SV1 and computes real SHA256d using the received job.
The assigned share difficulty was 1,000,000; a Regtest-network-valid block
can legitimately produce an ordinary share rejection ("Above target").

| Scenario | Observed result |
| --- | --- |
| Standard IPC, block 106 | A/B/C same active block; audited reward and commitments |
| A stopped after job issued, pre-cache build | Candidate lost: IPC submission and template fetch failed |
| Same failure after cache patch, block 107 | Backup B accepted, C matched |
| Both A/B down, CKPool SIGKILL, block 108 | Durable wire bytes verified; manual recovery accepted on B/C |
| Both down, Replay, block 109 | Independent retry recovered on B/C |
| Retry budget exhausted, block 110 | Pending candidate retained and later recovered |
| B returned during retry window, block 111 | CKPool accepted/verified without Replay; ~15 s from candidate to acceptance |
| Stale candidate 112, before status correction | Duplicate falsely logged as confirmed; Core only knew header |
| Normal 114, stale 115, after status correction | 114 verified; 115 not reported confirmed |
| Network partition/reorg, block 117 | Initially active, later displaced; Replay classified as reorged |
| 2401-tx block 120 with A unavailable | B/C accepted, all audit checks passed |
| Both submission nodes down, controlled OS reboot, block 121 | File checksum unchanged; Replay started at boot, submitted to B without CKPool; C received via P2P; after A returned both active, queue empty |

Block 120: 1,128,257 serialized bytes, 3,728,192 WU (93.2% of block weight
limit), 2,952,000 sats in fees, full payout to test miner. Logs showed
5 ms from solve detection to persistent save, 48 ms from saved file to
RPC acceptance, and 1 ms more to verify active chain. These are one lab
observation, not a mainnet latency guarantee or P2P propagation measurement.

Block 121 replay recorded submission to B at 16:49:58 and to A after A
returned at 16:52:15, then archive and queue zero. Controlled reboot is
not the same as sudden power loss.

## Remaining work

- Reject invalid GBT witness commitment/templates before dispatch; test fault
  injection and recovery. Mainnet exact target, stale-template behavior, and
  broader input validation need further review.
- CKPool's RPC calls are still synchronous/sequential and may hold a shared
  lock. A stuck endpoint can delay other sends; independent Replay mitigates
  this in the lab only. Retry budget excludes per-call blocking time.
- The durable-save and chain-status changes concentrate on the local SV1
  path, not all SV2/JD/remote/proxy modes.
- Replay's stored status changes to unresolved when nodes are unreachable.
  Preserve last-known status separately from freshness before production alerts.
  Retention/cleanup, production RPC permissions and production service design
  remain to be implemented. Do not run these scripts against real funds.
- Benchmark on the actual production storage and network. Test actual ASIC,
  positive donation payout, sanitizers, multi-node stalls, sudden power loss,
  and a complete build of this exact public snapshot before deployment.
- No second CKPool is necessary just to submit a saved block via a backup Core.
  Whole-host failure needs separate redundancy; prefer an independent walletless
  Core with restricted RPC privileges for mainnet recovery.

See [test/regtest/README.md](test/regtest/README.md) for reproduction.
