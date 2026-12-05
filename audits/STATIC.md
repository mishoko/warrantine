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

# Static analysis at G4: all of `src/`, including the Hedera contracts

Tools run on source `68639d3` (also `f761c8e`: `src/` unchanged since `ed8f953`, whose FundClock diff is comments only), solc 0.8.26, `cancun`, `via_ir`. Line numbers are those of `68639d3`. Raw outputs are stored beside this file:
- `audits/static/slither-src-g4.json`
- `audits/static/aderyn-src-g4.json` (all of `src/` except `WarrantFund.sol`, unmodified source)
- `audits/static/aderyn-fund-probe-g4.json` (all of `src/`, on a copy with one line of `WarrantFund.sol` rewritten; see "Aderyn")

| Tool | Version | Command | Results |
|---|---|---|---|
| Slither | 0.11.5 | `slither . --foundry-compile-all --filter-paths …` (scope `src/`; exit 255 = findings exist) | 157 results: 4 High, 27 Medium, 36 Low, 90 Informational |
| Aderyn | 0.6.8 | `aderyn . --src src -x src/hedera/WarrantFund.sol` | 53 instances (the probe's rows minus `WarrantFund.sol`'s) |
| Aderyn (probe) | 0.6.8 | `aderyn . --src src` on the one-line rewrite | 3 High detectors (38 instances), 10 Low detectors (72 instances) |

**Verdict: no finding needs a code change; no true positive.** The findings located in `_settleExit`, `_allocate`, `withdrawExit` and `OracleSwap.swap` were reviewed by the Exploit auditor (0 BLOCKING, 0 MAJOR, 1 MINOR): every one is a false positive or by design, each with its derivation below. The MINOR: a sequence of exits and allocations made only by OPS and the allocator (both ours) can mint 0 shares for a 1-wei tUSD allocation to an empty book; at most about 1 wei of tUSD is then unreachable by exit or recall, no status changes, and no outsider can cause it. The comment at `WarrantFund.sol:521-525` overstates this; the deployed code is unchanged.

## Scope and counts

| Scope | Slither results | Status |
|---|---|---|
| `src/hedera/` | 119 (53 naming, 66 others) | new, triaged below |
| `WarrantRegistry.sol`, `WarrantCore.sol` | 33 | the same detectors and code as the f2dbb21 triage above (naming 22, assembly 4, cyclomatic 1, missing-zero-check 2, uninitialized-local 2, unused-return 2); verdicts unchanged |
| `WarrantResolver.sol` | 5 | new: `_dec` `v == 0` (:326) and the counters `n` (:327), `count` (:270) are false positives (a loop guard and counters from 0); too-many-digits on the ERC-7930 keys (:57-58) is informational |

## Aderyn: the crash and how `WarrantFund` was covered

- `aderyn . --src src` panics at `aderyn_core/src/context/browser/storage_vars.rs:531` (`left: 3, right: 1`) whenever `src/hedera/WarrantFund.sol` is in scope. Each other file of `src/` runs alone with exit 0.
- **Cause:** `uint256 id = [A0, A1, A2][i];` (`WarrantFund.step`, :474), an index into an inline array literal. Found by blanking function bodies on a scratch copy; a 9-line contract with only this line reproduces the panic. It is a tool bug, not a code property.
- **The raw report of record** excludes only `WarrantFund.sol` and runs on the unmodified source.
- **WarrantFund's rows** come from the same run on a scratch copy where line 474 alone reads `uint256 id; if (i == 0) id = A0; else if (i == 1) id = A1; else if (i == 2) id = A2; else revert();` (same line, so every line number holds). Its rows outside `WarrantFund.sol` equal the raw report's exactly. Its `empty-require-revert` at :474 comes from the rewrite and is discarded.

## Slither, `src/hedera`: High and Medium

| Detector | Where | Triage |
|---|---|---|
| `arbitrary-send-erc20` | `WarrantFund.deposit` (:354), `OracleSwap.stock` (:110) | False positives: `from` is the immutable `OPS`, and each function first requires `msg.sender == OPS` (:338, :108). |
| `arbitrary-send-erc20` | `OracleSwap.swap` (:95) | **Exploit auditor.** `from` is `FUND`, and :72 requires `msg.sender == FUND`. |
| `reentrancy-balance` | `OracleSwap.withdraw` (:122-125) | False positive: OPS only, at or after `END_TIME`; the inventory is zeroed first (:123); TUSD is our OpenZeppelin ERC-20, with no hooks. |
| `divide-before-multiply` | `_settleExit` (:543-545, 2 rows), `_allocate` (:565/:574) | **Exploit auditor.** |
| `divide-before-multiply` | `step` (:496/:498) | By design: `nps` is the stored measure, floored once; the drawdown compares it with `peak`, itself a stored `nps`. |
| `incorrect-equality` | `FundClock._schedule` (:66, :81) | False positives: an HSS bool word and an HSS response code (22), not balances. |
| `locked-ether` | `FundClock` (`receive`, :40) | By design: the HBAR pays the HSS fees, charged to the clock as payer. There is no withdraw because `src/` has no admin. |
| `reentrancy-no-eth` | `checkpoint` (:446/:456), `step` (:512) | False positives: `_lock` is `IN_CHECKPOINT` from :419 to :466; `step` requires `msg.sender == this` and `_lock == 2` (:473); every other mutator refuses while `_lock != 0`; the callees are `this` and the fund's own `WARRANT`, whose Validation write is capped at `G_REC`. (The `checkpoint` row names `_allocate`'s writes; listed for the Exploit auditor too.) |
| `uninitialized-local` | `FundClock._schedule` `rc`, `sched`; `setWeights` `sum`; `step` `valued` | False positives: 0 / false is the intended start (not created; accumulator; not valued). |
| `uninitialized-local` | `_settleExit` `burned` (:535) | **Exploit auditor.** |
| `unused-return` | `HederaWarrant._read` (:243) | False positive: it returns `readAddress`'s whole `(ok, address)` tuple and every caller checks `ok` (as `_ownerOf` above). |
| `unused-return` | `checkpoint` (:433), `_latchVoid` (:324), `setWeights` (:401), `step` (:526) | False positives: a failed feed read returns answer 0, which `PriceRead.fresh` rejects (:35); the round id and the status's reason are not needed. |
| `unused-return` | `trade` (:243, `approve`) | Informational: TUSD returns true or reverts; the venue pulls exactly `amountIn`, so the allowance returns to 0. |

## Slither, `src/hedera`: Low and Informational

| Detector | Count | Triage |
|---|---|---|
| `missing-zero-check` | 2 | `HederaWarrant`'s `identity` and `validation` (:80). Fails closed as in the registry: a codeless Identity makes `bind` revert `IdentityRead`; a codeless Validation makes it revert `BadRequest`. |
| `calls-loop` | 4 | Loops over at most 3 slots; the callees are `this` (under try/catch after the `G_MIN` check) and `WARRANT`'s views. |
| `reentrancy-benign` | 7 | `trade` is `nonReentrant` and its venue is checked at construction (:178-182); the venue's only callback is `receive()`, which accepts only `VENUE` and writes nothing. `quarantine` sets `responded[rh]` before the Validation call (:150). The checkpoint rows are covered by the lock above. `_schedule` calls the HSS system contract. |
| `reentrancy-events` | 7 | Event order only, after calls under the locks above. The `OracleSwap.swap` row (:87/:95/:96 → :102) is listed for the Exploit auditor. |
| `timestamp` | 14 | The spec's time rules (`END_TIME`, heartbeat, freshness, `minTradeInterval`, the HSS grace). The 1-2 s early timestamp inside an HSS call is handled (PriceRead:37). The `OracleSwap.swap` row (:74) is listed for the Exploit auditor. |
| `naming-convention` | 53 | Immutables and their getters are in UPPER_CASE on purpose. |
| `low-level-calls` | 4 | Native HBAR needs `call`; every `sent` is checked. The `withdrawExit` (:379) and `swap` (:96) rows are listed for the Exploit auditor. |
| `assembly` | 1 | `PriceRead.read`: a capped `staticcall` that must return exactly 160 bytes (MU-200, MU-201, MU-301, MU-302). |
| `cyclomatic-complexity` | 2 | `checkpoint`, `step`: every clause carries a mutant tag. |
| `missing-inheritance` | 1 | `HederaWarrant` does not declare `IHederaWarrant`. |

## Aderyn, `src/hedera`

| Detector | Where | Triage |
|---|---|---|
| Contract locks Ether (H) | `FundClock:15` | As Slither `locked-ether`. |
| Incorrect assembly shift order (H) | `PriceRead:19` `shl(224, 0xfeaf968c)` | False positive: `shl(shift, value)` is the EVM order, which puts the selector in the top 4 bytes. With the order reversed, every feed read would fail. |
| Reentrancy: state change after external call (H, 25) | FundClock:35; HederaWarrant:91, 95, 100, 136, 137, 141, 142, 143, 173; OracleSwap:110, 122; WarrantFund:180, 203, 236, 243, 244, 307, 345, 401, 443, 446, 480, 512, 526 | False positives. Each call is one of: a `view` interface call compiled to STATICCALL; a read in a constructor; a call to our TUSD or venue under `nonReentrant`; `this.step` or `recordQuarantine` under the checkpoint lock; the fund's `nonReentrant` latches, before `responded` is set first. None is in the four functions of D6. |
| Unsafe ERC20 operation (L, 7) | OracleSwap:110, 125; WarrantFund:243, 354 | False positives: every `transfer`/`transferFrom` result is checked (`approve` as above). OracleSwap:87, 95 (`swap`) and WarrantFund:378 (`withdrawExit`) are listed for the Exploit auditor. |
| Unchecked return (L) | WarrantFund:243 | As Slither `unused-return` on `approve`. |
| Uninitialized local (L) | PriceRead:16 (`w`), WarrantFund:168 (loop `i`) | `w` is read only when the return is 160 bytes (as WarrantCore:64); `i` starts at 0. |
| Missing inheritance (L) | OracleSwap:12, WarrantFund:19 | Informational. |
| Loop contains require/revert (L) | WarrantFund:342, 397, 441 | All-or-nothing by design: refuse a deposit while an identity is unknown; refuse a weight for a non-ACTIVE agent; re-raise `GasGuard`. :538 and :561 are listed for the Exploit auditor. |
| Costly operations inside loop (L) | WarrantFund:422, 457 | 3 iterations. :538 and :561 are listed for the Exploit auditor. |
| Literal instead of constant (L, 33) | OracleSwap 6, WarrantFund 27 | The 3 slots, the decimal scales and 64/63. The instances at :534, :535, :538 (`_settleExit`) and :559, :561 (`_allocate`) are listed for the Exploit auditor. |
| Public function not used internally (L) | WarrantFund:619 `isAgent` | `HederaWarrant.bind` calls it from outside. |

Outside `src/hedera`, Aderyn's rows are those of the f2dbb21 triage at shifted lines (Registry reentrancy 11, large numeric literal 2, WarrantCore uninitialized local 1 and literal 2), plus 11 informational literal-instead-of-constant rows in `WarrantResolver.sol`.

## For the Exploit auditor (D6: not closed by this triage)

| Function | Tool / detector | Lines | The code |
|---|---|---|---|
| `_settleExit` | Slither `divide-before-multiply` ×2 | :543-545 | `sh = uint256(s.shares) * wad / WAD; t = uint256(s.tusd) * sh / s.shares; h = uint256(s.hbar) * sh / s.shares;` |
| `_settleExit` | Slither `uninitialized-local` | :535 | `uint256[3] memory burned;` (emitted in `ExitSettled`) |
| `_settleExit` | Aderyn require/revert in loop; costly loop; literal ×3 | :534, :535, :538 | `for (i; i < 3; ++i)`; SafeCast and checked subtraction at :547-549 |
| `_allocate` | Slither `divide-before-multiply` | :565/:574 | `usd = base * weights[i] / BPS; ... shares = usd * 1e30 / nps;` with `room = CAP - m.allocated` (:566) |
| `_allocate` | Aderyn require/revert in loop; costly loop; literal ×2 | :559, :561 | `for (i; i < 3; ++i)`; SafeCast at :575; `_mint` (:592-599) |
| `_allocate` (via `checkpoint`) | Slither `reentrancy-no-eth`, `reentrancy-benign` | :446 `this.step` → :456 `_allocate` → :575, :595-598 | writes after the self-call, under `_lock == 2` |
| `withdrawExit` | Slither `low-level-calls` | :379 | `(bool sent,) = OPS.call{value: h}(""); if (!sent) revert BadAmount();` after `(exitTusd, exitHbar) = (0, 0)` (:376), `nonReentrant`, OPS only |
| `withdrawExit` | Aderyn unsafe ERC20 | :378 | `if (!IERC20(TUSD).transfer(OPS, t)) revert BadAmount();` |
| `OracleSwap.swap` | Slither `arbitrary-send-erc20` | :95 | `transferFrom(FUND, address(this), amountIn)`; FUND-only (:72); the fund approves exactly `amountIn` (WarrantFund:243) |
| `OracleSwap.swap` | Slither `reentrancy-events` | :87, :95, :96 → :102 | `Swapped` after the token moves and `FUND.call{value: out}` |
| `OracleSwap.swap` | Slither `low-level-calls` | :96 | `(bool sent,) = FUND.call{value: out}(""); if (!sent) revert` |
| `OracleSwap.swap` | Slither `timestamp` | :74 | `if (block.timestamp >= END_TIME) revert Ended();` |
| `OracleSwap.swap` | Aderyn unsafe ERC20 ×2 | :87, :95 | checked `transfer` / `transferFrom` on TUSD |

## The deployed FundClock against a `7b6f0f9` build

**MATCH, metadata aside.** The FundClock at `0xD6Ea310a06bC3bc80fB0fc4D7135dA3e5AedEe38` (Hedera testnet, `cast code` via `testnet.hashio.io`) was compared with `FundClock` built from a `git worktree` at `7b6f0f9` (`forge build --offline src/hedera/FundClock.sol`, solc 0.8.26+commit.8a97fa7a, `cancun`, `via_ir`, optimizer 200 runs; `lib/` linked to the same submodule commits).
- Runtime: 1,529 bytes on both sides. The CBOR metadata is 51 bytes on both sides (length from the last 2 bytes), and its IPFS hash differs. FundClock's only later change (`ed8f953`) is in comments.
- With the metadata stripped: 1,476 bytes on both sides. The build's `immutableReferences` hold 8 references of 32 bytes (256 bytes), all of which were masked. After masking, 0 bytes differ.
- The immutables were read from the chain, both in the masked slots and through the getters. They agree: `FUND` = `0xD64d008f9872eede8533Adb177E1d89BfF6B9Cc2`, `INTERVAL` = 5400, `GAS_LIMIT` = 11,886,017, `GRACE` = 600.
- The comparison script's output is in `output/s12/static/fundclock-bytecode-compare.txt`.
