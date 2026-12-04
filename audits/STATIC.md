# Static analysis: WarrantRegistry and WarrantCore

Source at `f2dbb21`, solc 0.8.26, `cancun`, `via_ir`. Raw outputs are stored beside this file:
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
   - Pinned by `test_TQ2_a_burning_callee_never_blocks_the_latch` and by mutants MU-027 and MU-028.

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
| Literal instead of constant | `WarrantCore.sol:73, 93` | These are the exact ABI return sizes: 224 bytes for `getValidationStatus`, 32 for one address word. A named constant would not make them clearer than the comment beside each check. |
| Uninitialized local variable | `WarrantCore.sol:64` | `success` and `size` are assigned in the assembly block before they are read. |

## Slither Informational (56)

| Detector | Count | Triage |
|---|---|---|
| `naming-convention` | 22 | Immutables and constants are in UPPER_CASE on purpose; they mirror Touchstone's field names. |
| `assembly` | 18 | Capped static reads, the bundler's code hash and the capped write. Each is covered by the WarrantCore unit tests and the bind cells. |
| `dead-code` | 10 | Library functions in dependencies. |
| `too-many-digits` | 3 | In v4-core. |
| `cyclomatic-complexity` | 1 | `bind`. Every check has its own mutant. |
| `pragma` | 1 | — |
| `solc-version` | 1 | The pinned compiler is 0.8.26. |

## Not yet run

The `cpg-solidity` graph analysis has not been run on this build yet. Its graph store was not running when this triage was done, so it is still to be done.
