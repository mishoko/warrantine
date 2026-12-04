# Static analysis: WarrantRegistry, WarrantCore and WarrantResolver

Tools run on source `f2dbb21`, solc 0.8.26, `cancun`, `via_ir`. Line numbers below are those of `f2dbb21`; each entry also quotes the code it means, because later commits only add `// [MU-xx]` tag lines and the line numbers move. Raw outputs are stored beside this file:
- `audits/static/slither-WarrantRegistry.json`
- `audits/static/aderyn-src.json`

| Tool | Version | Command | Results |
|---|---|---|---|
| Slither | 0.11.5 | `slither src/WarrantRegistry.sol --foundry-compile-all` | 63 results: 0 High, 5 Medium, 2 Low, 56 Informational |
| Aderyn | 0.6.8 | `aderyn . --src src` | 11 High instances (1 detector), 5 Low instances (3 detectors) |

**Verdict: no finding needs a code change.** Every result is triaged below. Each entry says why it cannot happen, and names the test or mutant that pins it where one exists.

## Aderyn High: "Reentrancy: state change after external call" (11 instances)

The 11 instances are:
- `WarrantRegistry.sol:168, 169` (the constructor);
- `201, 206, 210, 214, 215, 220, 231` (`bind`);
- `270` (`sync`);
- `308` (`quarantine`).

**These are false positives.** Each external call that comes before a state write is one of three kinds.

1. **A STATICCALL.** All 14 functions of the Touchstone interfaces the registry calls are declared `view`: `ITsVault`, `ITsHook`, `ITsExtension`, `ITsBundler` and `ITsFactory` (`WarrantRegistry.sol:11-40`). So solc emits STATICCALL for every one of them.
   - The ERC-8004 reads go through `WarrantCore.readAddress` and `WarrantCore.readUnanswered`, which use `staticcall` in assembly.
   - A static frame cannot write state. So no callee, and nothing it calls, can re-enter the registry with a state change.
2. **The constructor's reads of `factory`.** Nothing can call a contract while its constructor runs.
3. **The single non-static call, `validationResponse` in `WarrantCore.writeZero`.** `quarantine` makes this call after every latch write.
   - `responded[rh]` is set *before* the call, so a re-entrant `quarantine` returns at the `responded` check and writes nothing.
   - After the call, the only work is an event, or resetting `responded[rh]` when the call failed.
   - **Second defence:** the callee gets at most `G_REC`. A re-entrant `quarantine` reaching the write would need `G_REC·64/63 + G_POST` at its guard, which is more than it can have, so it reverts with `GasGuard`.
   - Pinned by `test_a_reentrant_quarantine_writes_nothing_more`:
     - a Validation registry that re-enters `quarantine` from inside the write gets back an early, successful return, and exactly one write happens;
     - mutant MU-106 (`responded` set only after the write) fails it, because the inner call then reverts at the guard;
     - its positive control is an unarmed callee called exactly once.

     MU-027 and MU-028 pin the idempotency of sequential calls and the reset after a failure.

## Slither Medium

| Detector | Where | Triage |
|---|---|---|
| `uninitialized-local` | `quarantine.r` (`:305`) | Every path either assigns `r` (`R_BREACHES`, `R_BOND_BURN`) or reverts `NotBreached`. Pinned by MU-024 and MU-025 and the Quarantine cells. |
| `uninitialized-local` | `sync.add` (`:271`) | The sum is meant to start at zero (Solidity zero-initialises locals). Pinned by the I-ACC invariant (`acc` equals the vault's own records). |
| `unused-return` | `_ownerOf`, `_walletOf` (`:443-451`) | A false positive: both return `readAddress`'s whole `(ok, address)` tuple, and every caller checks `ok`. Pinned by MU-012, MU-073 and MU-074, and by the Identity-outage cells. |
| `divide-before-multiply` | `CustomRevert.bubbleUpAndRevertWith` (Uniswap v4-core, a dependency) | Not our code. It is the intended round-up to a 32-byte word. |

## Slither Low: `missing-zero-check` in the constructor (`factory`, `validation`)

- **`factory` cannot be zero.** The constructor calls `factory.POOL_MANAGER()` and `factory.VAULT_CODE_HASH()`. Against a codeless address those calls return no data and decoding reverts, so a zero factory cannot deploy.
- **A zero `validation` fails closed.** No request can then be read, so every `bind` reverts `BadRequest`, and no warrant is ever served.
- The deploy script passes the ERC-8004 addresses as constants (`script/deploy/DeployRegistry.s.sol:21-22`). After deploying, it checks `EPOCH_FLOOR` and `G_REC`.

## Aderyn Low

| Detector | Where | Triage |
|---|---|---|
| Large numeric literal | `G_VAL`, `G_REC` (`:94-95`) | These are gas caps, written with `_` digit separators. Each one's derivation is in the comment above it and in `audits/g1/gas-caps.json`. |
| Literal instead of constant | `WarrantCore.sol:73, 93` (`w[0] >> 160 != 0`, `word >> 160 != 0`) | The flagged literal is `160`, the address width: a word with any bit above 160 set is not an address. It is the same width at both places, and the comment beside each check names it. |
| Uninitialized local variable | `WarrantCore.sol:64` (`uint256[7] memory w;`) | `w` is written by the assembly only when the return is exactly 224 bytes, and it is read only on that path: `!success \|\| size != 224` returns first. Its zero fill at allocation matters, and the EQUIVALENT reasons of MU-043 and MU-079 rely on it. Mutants MU-102 and MU-103 pin the size guards in assembly. |

## Slither Informational (56)

| Detector | Count | Triage |
|---|---|---|
| `naming-convention` | 22 | Immutables and constants are in UPPER_CASE on purpose; they mirror Touchstone's field names. |
| `assembly` | 18 | Capped static reads, the bundler's code hash and the capped write. Each is covered by the WarrantCore unit tests and the bind cells. |
| `dead-code` | 10 | Library functions in dependencies. |
| `too-many-digits` | 3 | In v4-core. |
| `cyclomatic-complexity` | 1 | `bind`. Every clause of every check has its own mutant, or a named EQUIVALENT entry (MU-046, MU-047 and others; enforced by `script/lint/claim_map.py`). |
| `pragma` | 1 | — |
| `solc-version` | 1 | The pinned compiler is 0.8.26. |

## cpg-solidity: storage writers, entries and guards

**Build.** The graph was built from `src/WarrantCore.sol`, `src/WarrantRegistry.sol` and `src/interfaces/` exactly as at `d5ff94b`, the deployed build (`git diff d5ff94b -- src/` is empty). It was compiled with solc 0.8.26 and holds 18 contracts and 3,814 nodes. The tool is sol-contract-2-graph-db `998da1edf`, with saved graph `cpg_3368f02f_1796373894679`.

**How to read the results.** "Complete" means the tool proved there is no other row: no other writer exists in the build. Every reader list is open, because the capped `staticcall` in `WarrantCore.readUnanswered` and `readAddress` is a route the tool does not follow. That gap affects readers only, never writers.

### Every writer of each storage cell (all writer sets complete)

| Cell | Its only writers (line) | Note |
|---|---|---|
| `_w` (the warrant) | `bind` (245–249), `sync` (278), `latchVoid` (295), `quarantine` (316) | `bind` writes vault, bindBlock, synced, hook, maxBreaches, owner, wallet, maxBondBurn, minBond, requestHash and policyHash. `sync` writes acc and synced. `latchVoid` writes voidBlock and voidReason. `quarantine` writes qBlock and qReason, and voidBlock and voidReason through its own `latchVoid` call. `quarantine` never writes a `bind` field. |
| `agentOf` | `bind` (250) | Set once per vault. `bind` refuses a vault that already has an entry, and no other code writes it. |
| `quarantinedSubject` | `quarantine` (317) | No function in the code reads it; only its public getter does. Rebinding a quarantined vault is refused by `agentOf` (one bind per vault, ever: spec §4.2 decision 7), so this flag is only for display. |
| `responded` | `quarantine` (326 sets it, 332 clears it on a failed write) | Nothing else can set or clear the record flag. |

No external entry is restricted by the tool's caller classes. `quarantine`, `sync` and `latchVoid` are open by design. `bind` is shown as "undecided": its caller check compares against `ownerOf(agentId)`, which is read from another contract at call time, and the tool cannot classify that. The owner-only gate is tested by the bind cells and killed by mutants MU-090 and MU-092.

### Guards that run before the terminal write

- **The Validation `call`** (`WarrantCore.sol:110`) is always preceded by exactly one guard (complete): the `GasGuard` check at `WarrantCore.sol:108` (`gasleft() < cap·64/63 + post`). Nothing else in `writeZero` runs before the call.
- **The `responded[rh] = true` write** (`WarrantRegistry.sol:326`), which leads into that call, is always preceded by one guard (complete): `latchVoid`'s `NotBound` check (`:289`).
  - The breach check, which reverts with `NotBreached`, sits on the branch taken only when the quarantine latch is not yet set. When the latch is already set, that branch is skipped. The tool looks for guards that run before the write on every path, so it correctly does not list the breach check.
  - What each path requires is covered by the T-Q and A15 cells and by mutants MU-024, MU-025 and MU-026.

### Reentry windows of `quarantine` (42 rows)

- **Read-only windows (38 rows).** They come from the capped reads (`obs()`, `extsload`, `ownerOf`/`getAgentWallet`). A read-only call cannot write state, so these windows are harmless.
- **The one write window: the Validation registry `call`.** Here `responded[rh] = false` (the failure path) is still pending. A re-entrant `quarantine` or `bind` reads `responded` in that window. `responded[rh]` is already `true` (set at `:326`, before the call), so a re-entrant `quarantine` of the same agent returns without writing. A re-entrant `bind` cannot redeem this request, because its agent is already bound.
- **Tests.** This is the "set first" rule pinned by MU-106 and tested by the burner and quarantine cells. The callee is the ERC-8004 Validation registry, an immutable address of the registry.

**Outcome.** The pass found nothing that changes the code. One cell has no reader in the code (`quarantinedSubject`), which was already the intent. Before X2 the pass runs again over the Hedera contracts, the resolver (no write outside the constructor) and H3 (the allocator has no route to status, recall or withdrawals).

## cpg-solidity: WarrantResolver writes storage only in its constructor (A8)

**Build.** The graph `cpg_69c205ec_1796412599413` was built from `src/` exactly as at `5dec6f9` (`git diff 5dec6f9 -- src/` is empty). The staged `WarrantResolver.sol` is byte-identical to `src/WarrantResolver.sol`. The query session found the graph already loaded and checked that it is this one (5,388 nodes and 22 contracts, equal to the snapshot's metadata), because `load_cpg` is disabled in the server. Rows and heads are in `output/cpg/g2/` (not tracked); the facts that carry the claim are below.

**Writers.** `_table`, the resolver's only state variable, has `writersComplete: true` and no writer reachable from an entry. Its one write site is line 117, inside the constructor (deployment phase, a definite SET).

**Entries.** The resolver has six entries: `addr(bytes32)`, `addr(bytes32,uint256)`, `entry`, `resolve`, `supportsInterface` and `text`. Each has `writes: []` with `writesComplete: true` and no write-side incompleteness reason. There is no fallback, receive, base contract or modifier.

**Sinks.** The sink inventory is complete (21 sinks). It holds one state write (the constructor's), no `delegatecall`, and no computed-slot or assembly write.

**Limits.**
- Read-side completeness is false. The open routes are staticcalls into the registry and the ERC-8004 registries through `WarrantCore`'s read helpers, and a staticcall cannot write.
- The contract summary carries an "unattributed storage (derived)" abstention marker at `addr`. That entry's own row reports a complete, empty write set.
- This is a fact about this build. It applies to a deployed address once that address's runtime code is shown to equal this build's.
