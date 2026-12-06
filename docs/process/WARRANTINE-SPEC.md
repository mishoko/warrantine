# Warrantine: specification
Version: v0.1

## 0. One line and the plain-language version
**Pitch:** "AI agents compete for your money. Warrantine is their licence: computed from what they did, anyone can pull it on proof of a breach, and not even the owner can undo it."

You hand money to an AI agent. Today all you get is its owner's word. With Warrantine, each agent holds a **warrant** (a licence) whose status is computed from on-chain measurements of what it did. If it breaks the rules it committed to, anyone can quarantine it on proof; capital then stops flowing to it and, in the Hedera fund, is recalled. The contracts have no admin, so nobody, the owner included, can undo a quarantine.

The same licence rule (`WarrantCore`) runs against **two referees**:
- **Ethereum Sepolia:** Touchstone, a Uniswap v4 hook vault (pre-existing, pinned, unmodified), measures LP execution against a reference pool that mirrors the mainnet Uniswap v4 ETH/USDC price. Names under `warrantine.eth` compute the warrant live through an ENSv2 resolver.
- **Hedera testnet (296):** `WarrantFund` measures each agent's book per share at the Chainlink HBAR/USD price, and a self-scheduled checkpoint (Hedera Schedule Service) checks every agent without a keeper while its HBAR lasts.

"Undo it" refers to the recorded quarantine in admin-less contracts; it holds without the ENS lock. "Until it expires" is used only for ENS names, and only if the ENS lock is applied.

### 0.1 Why this design
| Choice | Why | Rejected alternative |
|---|---|---|
| One rule library (`WarrantCore`), two referees | The status rule is reviewed and mutation-tested once; two referees show the licence is not tied to one measurement | Two separate rule sets; a cross-chain status (needs a relayer we control) |
| Records **computed live** by a same-chain ENSv2 resolver (Sepolia) | No writer means nothing to fake or let go stale | CCIP-Read (its gateway is a trusted writer); a keeper writing records |
| **Quarantine open to anyone**, gated by stored facts | An owner who can revoke can also decline to; ours follows a rule | Owner-revoked names |
| **Bind binds the owner's committed policy** (requestHash) | Without it anyone can front-run `bind` with a lax or strict policy | Trusting a passed policy hash |
| Measured execution cost (Sepolia) and per-share drawdown (Hedera) as triggers | Both are measured by the referee, not typed in | A composite rating (banned) |
| Mainnet price mirror into the Sepolia reference pool only | We stop choosing who breaches; every target checks against mainnet blocks | Scripted price moves; trading the vault pools |
| Hedera venue `OracleSwap` filling at the Chainlink HBAR/USD price (checked before building: Pyth is unsupported on 296; Chainlink is live and matches HBAR's exchange price) | The only 296 pool (SaucerSwap WHBAR/SAUCE) is stale; Bonzo's testnet oracle reverts; our own AMM would make us the price-setter | Stale pool; our AMM + relayer; Bonzo |
| HSS self-scheduled checkpoint, one per fund | A keeper-less check Sepolia cannot do; per-agent schedules would cost 300–450 HBAR | Per-agent schedules; an off-chain keeper |
| ERC-8004 Identity + one terminal Validation 0 | Same canonical registries on Sepolia and 296; one terminal write agrees under latest- and first-response readings | Posting 100 when ACTIVE (banned); Reputation feedback |
| Real Claude curators and a Claude allocator, pre-registered | "Agentic" must be real; pre-registration answers "you engineered the bad agent" | Scripted curators labelled AI (banned) |

## 1. Roles
| Role | Chain | Who / what | New in this project? |
|---|---|---|---|
| Referee (Sepolia) | Sepolia | Touchstone v4 hook vault (`lib/touchstone` @ `b893fc6`), deployed fresh through the factory: charges shortfall to deferred pay then bond; records breaches | No (pinned, unmodified) |
| Price mirror | Sepolia | `agents/mirror.py`: mainnet v4 ETH/USDC → our FRESH Sepolia reference pool | Yes (our relayer, disclosed) |
| Sepolia curators ×2 | Sepolia | Claude (`claude -p`), one Touchstone vault each | Yes |
| `WarrantRegistry` | Sepolia | `WarrantCore` over Touchstone facts: bind, status, sync, quarantine, Validation 0 | Yes |
| `WarrantResolver` | Sepolia | ENSv2 resolver computing `warrant.*` for Sepolia agents | Yes |
| `WarrantAllocator` (rule-based, stripped) | Sepolia | Deposits our test capital only into ACTIVE vaults; recall open to anyone (not built, §14 row 43; only the Hedera `WarrantFund` recalls) | Yes |
| Referee (Hedera) | 296 | `WarrantFund`: custody, per-share books, checkpoint measurements | Yes |
| `HederaWarrant` | 296 | `WarrantCore` over WarrantFund facts | Yes |
| `OracleSwap` | 296 | Venue: tUSD ↔ native testnet HBAR at Chainlink HBAR/USD (≤ `maxPriceAge` old), callable only by the fund; our liquidity | Yes |
| `FundClock` | 296 | Holds the HSS fee HBAR; self-reschedules and calls `fund.checkpoint()` | Yes |
| Hedera curators ×3 | 296 | Claude (`claude -p`), one book each in the fund | Yes |
| Claude allocator | 296 | Immutable address; `setWeights` for new deposits only | Yes |
| `warrant-check` | both | CLI + agent skill reading `IWarrant` on either chain | Yes |
| Page | both | One card per agent, read in the browser | Yes |

Fleet: **2 Sepolia + 3 Hedera curators + 1 allocator = 6 Claude roles**, fixed in the pre-registration. At most 4 Claude processes run at once; curators are event-driven, so they do not all run continuously.

## 2. Flows
```
LIFE OF A WARRANT (both chains; WarrantCore)
 owner: register ERC-8004 id, setAgentWallet(curator key)   (our fleet: the curator key registers, so it is both
        the NFT owner and the wallet, and sends the bind)
 owner: choose policy P and salt s
 owner: validationRequest(validator = this referee, agentId,
          requestHash = keccak(DOMAIN, chainid, this, validationRegistry, agentId, subject, policyHash(P), s))
 owner: bind(agentId, subject, P, s)   (only ownerOf(agentId): §3.2)
          -> recompute policyHash(P); recompute requestHash; check the request (validator, agentId, no response)
          -> check wallet, subject provenance, one-to-one, subject has no recorded quarantine
          -> ACTIVE (or VOID/STALE/LAPSED per §3)
 subject = Touchstone vault (Sepolia) | (WarrantFund, agentId), one book per agentId (Hedera; requestHash subject = address(FUND))

QUARANTINE (both chains)
 a recorded predicate holds (§3)
   └─> anyone: quarantine(agentId) -> record agent AND subject as quarantined (permanent)
        -> ERC-8004 validationResponse(requestHash, 0, uri, hash, "warrant:v1")  (once)
        -> Sepolia: anyone: allocator.recall(agentId)  -> in-kind back to the allocator
        -> Hedera: the next checkpoint (scheduled or anyone's) recalls the book in kind to the fund

SEPOLIA MEASUREMENT
 mainnet v4 StateView ─(mirror, fixed block schedule, ≥2 ticks, multiplier 1)─> fresh Sepolia ref pool
 Claude curator ─decides─> Touchstone vault ops ─> hook measures shortfall vs ref, charges bond, records breaches
 ENS lookup kestrel.warrantine.eth ─> WarrantResolver ─> WarrantRegistry.status(id) ─> live text records

HEDERA MEASUREMENT AND MONEY
 Claude curator ─decides─> fund.trade(agentId, side, amountIn, minOut)
      fund ─> OracleSwap (Chainlink price ≤ maxPriceAge old; fixed spread) ─> book's tUSD/HBAR change
 FundClock (HSS 0x16b, every CHECK_INTERVAL) ─> fund.checkpoint() ─> reschedules itself
 anyone ─> fund.checkpoint()
 checkpoint (nothing in steps 1–5 can block an exit or the clock):
   0. SNAPSHOT every bound book's (holdings, shares) first; then settle queued exits IN KIND (burn shares pro rata; no price needed). The exit (§4.3): from each bound book whose SNAPSHOT shares are > 0 burn `burned = floor(snapshotShares·wad/1e18)` and pay out `floor(holding·burned/snapshotShares)` of its tUSD and of its HBAR (the payout follows the shares burned, never `wad` directly), and move `floor(idleTusd·wad/1e18)` and `floor(idleHbar·wad/1e18)` too; every amount rounds DOWN, and navPerShare is a single final floor taken after every multiplication (no per-asset rounding first), so an exit never lowers a book's navPerShare and cannot trigger DRAWDOWN; the holdings out go to the exit bucket `exitTusd`/`exitHbar`, owed to `OPS`, never to idle; then `pendingExitWad = 0` and `ExitSettled(wad, burned per book, tOut, hOut)`. A book with 0 snapshot shares is untouched. THEN `pendingDeposit` moves to `idleTusd`
   ISOLATION RULE: every call to a contract we do not deploy (Chainlink, ERC-8004 Identity, ERC-8004 Validation) is a low-level staticcall/call with an explicit gas cap (`G_FEED`, `G_ID`, `G_REC`, each pre-registered as 4× its measured cost; on Hedera the open `quarantine` treats `G_REC` as a floor and forwards spare gas, while the checkpoint's step 4b keeps the fixed cap: §4.3) and a bounded returndata copy (fixed out-size; `returndatasize` checked). Out of gas, a revert or a short return = stale / `identityUnknown` / RecordPending. `G_MIN` is computed from these caps, not from measured honest costs. **Before each capped WRITE whose soft failure is recorded (Sepolia: the terminal Validation write; Hedera: each `step(i)` call), `require(gasleft() ≥ cap·64/63 + G_POST)`, else the whole transaction reverts, so a soft failure can come only from the callee, not from a caller choosing the gas (SWC-126). A capped READ needs no guard: a read starved by the caller leaves at most 1/64 of its cost (≈ 100–400 gas), so nothing after it runs and the transaction reverts. Inside `step(i)` the guard reverts with `GasGuard()`, and `checkpoint` re-raises `GasGuard` from its catch (the only error it re-raises). `G_POST` ≥ 2× the measured cost after a capped call (decode, event, return), pre-registered; asserted by a cell.**
   1. read Chainlink under the isolation rule: fresh = answer > 0 and updatedAt within maxPriceAge; a revert or stale read = stale
   if block.timestamp ≥ END_TIME: record no new breach (status reads ENDED, which outranks STALE; existing quarantines stand; a floor crossed after the last pre-END check is not recorded, disclosed)
   per BOUND book (one of the ≤ 3 agentIds fixed at construction), each step run as an external self-call `this.step(i)` under try/catch (`step(i)` requires `msg.sender == address(this)` and the checkpoint-in-progress flag, and the snapshot is read only while that flag is set); `G_MIN` = 64/63 × (`step(i)`'s own cost + Σ over its capped calls of (cap·64/63 + `G_POST`)), checked before each call or the whole checkpoint reverts; the breach is written before the record call:
   2. DRAWDOWN, on the step-0 SNAPSHOT, for every bound book whose snapshot shares are > 0 OR that has a pending observation. A pending observation stores the snapshot (holdings, shares) and is valued at the first fresh checkpoint whatever that checkpoint's shares; its navPerShare becomes BOTH the book's last navPerShare and its step-7 peak input. A non-VOID book is valued at this checkpoint's fresh price. A VOID book is judged ONCE, as of `voidAt`: at the answer stored by `latchVoid` if it was fresh at `voidAt`, else at the FIRST fresh checkpoint at or after `voidAt`; until then its snapshot holdings stay a pending observation, even after its step-5 recall; after that one evaluation it is excluded. Sepolia VOID freezes nothing in the vault: the bundler `OWNER` keeps control, and breaches and burns recorded after `voidAt` still count (disclosed). If navPerShare < peak·(1−maxDrawdownBps): record DRAWDOWN. If stale: record a stale observation (not counted as healthy); a book emptied at a stale checkpoint keeps its snapshot holdings as a pending observation, valued at the next fresh checkpoint
   3. MISSED_HEARTBEAT for every bound book that is LATE (§4.3), judged on the step-0 snapshot: a non-VOID book on its snapshot shares and this checkpoint's time; a VOID book once, on `voidShares` and `voidAt`. lastHeartbeat is set at bind and raised to `now` whenever shares go from 0 to > 0
   4. the fund's recorded breach ALONE makes the book QUARANTINED for status(), trade, recall and allocation
   4b. OUTSIDE any filter, whatever END_TIME or VOID: for every bound book with a recorded breach whose ERC-8004 response is not yet written, try HederaWarrant.recordQuarantine(agentId) (idempotent terminal 0); on failure emit RecordPending (retried every checkpoint; open to anyone; the page shows "record pending")
   5. recall breached/QUARANTINED/VOID books in kind (burn their shares)
   6. (Steps 6 and 7 run ONCE, after every `step(i)` has run, in the checkpoint's own frame, not inside `step(i)`; step 6's base is `idleTusd` after step 0 and every book's step 5. Neither step can revert on reachable state: an ACTIVE book has nps ≥ (1 − maxDrawdownBps)·peak, so no SafeCast overflows, and Σweights ≤ 10,000, so no underflow; a cell asserts the exit still settles at maximal weights with a recall in the same run.) ONLY if fresh: allocate new tUSD (= `idleTusd` after steps 0 and 5; recalled HBAR stays in `idleHbar` and leaves only through an exit) by weights only to ACTIVE books that are EITHER valued at this checkpoint's fresh price in step 2 OR have 0 shares, empty holdings and no pending observation (a first mint, or a re-fund at the last navPerShare) (mint at the book's current navPerShare; a book emptied to 0 shares keeps its LAST measured navPerShare; 1e18 only for a book's first mint; cap = cumulative tUSD allocated per book)
   7. ONLY if fresh: peak = max(peak, navPerShare), after step 2 (deposits never reset the peak; minting never happens at a stale price)
 Claude allocator ─> fund.setWeights(w)   (affects only step 6 of later checkpoints)

THE LOCK (Sepolia ENS; one-time and irreversible, applied after the code review of the contracts)
 0. CHECK 0, read fresh, the resolution path compared link by link: the Universal Resolver UR (its constant address) is a chain of proxy hops UR = H0 → H1 → … → Hn, each Hi's EIP-1967 implementation slot == the committed H(i+1), the final Hn's slot == 0 and EXTCODEHASH(Hn) == UR_CODE_HASH (committed; on Sepolia today two hops, each with its own admin) AND UR.ROOT_REGISTRY() == ROOT (committed) AND EXTCODEHASH(ROOT) == ROOT_CODE_HASH AND ROOT.getSubregistry("eth") == ETH_REGISTRY (committed) AND EXTCODEHASH(ETH_REGISTRY) == ETH_REGISTRY_CODE_HASH (both committed) AND ETH_REGISTRY.getSubregistry(labelhash("warrantine")) == USER_REGISTRY (committed) AND VerifiableFactory(0xda70…2991).verifyContract(USER_REGISTRY) == USER_REGISTRY_IMPL (committed, the ENSv2 UserRegistry implementation; it also re-derives the CREATE2 address, so the clone came from the factory; a revert, or any result other than USER_REGISTRY_IMPL, including 0 for an address the factory did not deploy, reads "not locked"); per agent name USER_REGISTRY.getResolver(label) == its committed resolver. Check 2 and the parent expiry read ETH_REGISTRY only; checks 1 and 3 and the agent expiry read USER_REGISTRY only; warrant-check runs check 0 too. The ROOT/UR links are exactly: each UR hop slot, the final hop's slot and codehash, `UR.ROOT_REGISTRY()`, ROOT's codehash, `ROOT.getSubregistry("eth")` and ETH_REGISTRY's codehash; every other conjunct of checks 0–3 is ours. A failed ROOT/UR link reads "not locked (ENS root changed)": the ENS root's `eth` owner and the Universal Resolver's proxy admins (one per hop) can move the path, and the lock does not bind them (disclosed, §12)
 1. revoke every role AND its admin role held by us (or any other account) on our agent UserRegistry (USER_REGISTRY) ─> CHECK 1: USER_REGISTRY.isEmancipated() == true; CHECK 3, per agent name: USER_REGISTRY.getAssigneeCount(labelhash(agent) as anyId, UNEMANCIPATED_ROLE_BITMAP).counts == 0, read fresh (token-level roles survive a root revoke and isEmancipated() cannot see them; the resource changes on expiry or re-register, the tokenId on every grant). KEPT on the UserRegistry root: exactly ROLE_REGISTRAR; every other root role and every admin role, ROLE_RENEW and its admin included, is revoked (§14 row 46); the page lists roleCount(ROOT)
 2. CHECK 2: ALSO revoke SET_SUBREGISTRY + SET_RESOLVER + UNREGISTER and their admin roles on the warrantine.eth token in the .eth registry, from EVERY account; (ETHRegistrar grants the registrant no UNREGISTER or its admin, so only SET_SUBREGISTRY, SET_RESOLVER and their admins are revoked; check 2 proves all six absent) check 2 = ETH_REGISTRY.getAssigneeCount(labelhash("warrantine"), SET_SUBREGISTRY|SET_SUBREGISTRY_ADMIN|SET_RESOLVER|SET_RESOLVER_ADMIN|UNREGISTER|UNREGISTER_ADMIN).counts == 0 AND ETH_REGISTRY.isEmancipated(), read fresh (the count covers token-level grants only; root-level grants are covered by isEmancipated(), whose bitmap includes all six roles; both conjuncts are required)
    (without step 2 the owner swaps the whole agent registry while isEmancipated() still reads true)
 the page shows ALL FOUR checks (0–3); the page and warrant-check evaluate checks 0–3 and EXPIRY by eth_call at ONE pinned block number, which they show; the pinned block is at most 10 blocks behind the head the reader fetched in the same run, else the outcome is "unknown (stale read)". "now" is the pinned block's timestamp; a call that reverts counts as a failed conjunct, while an RPC error is "unknown (read failed)". Outcomes, first match wins: (0) a stale or failed read → "unknown (stale read)" / "unknown (read failed)"; (1) a ROOT or UR link of check 0 fails → "not locked (ENS root changed)"; (2) now ≥ min(agent expiry, parent expiry) → "lock ended <date>"; (3) any other check fails → "not locked"; (4) otherwise LOCKED. LOCKED covers resolution through the pinned Universal Resolver only (after expiry check 3 reads a fresh resource and would go green on a re-registerable name); the registrar role is kept, so new agent names still spawn
 EXPIRY: the lock holds per agent name until min(UserRegistry.getExpiry(agent), warrantine.eth expiry); agent names are registered with expiry = the parent's; anyone can extend the parent (ETHRegistrar.renew), but after the lock no one holds ROLE_RENEW, so no one can extend or shorten an agent name's expiry, and at an agent name's expiry the kept REGISTRAR can re-register its label. The page and warrant-check show that min as the lock's end ("cannot be overruled by us until <date>"; the lock binds us, not ENS), never the parent's expiry alone. (Decided: ROLE_RENEW and its admin are revoked, freezing every agent expiry.)
 our setText / setResolver / setSubregistry / re-register / role re-grant ─> REVERT (each with a pre-lock positive control); T-LOCK also renews warrantine.eth through ETHRegistrar.renew, then warps to an agent name's expiry (agent expiry = the parent's, so without the renewal the parent expires too; a separate cell without the renewal expects "lock ended"): the re-register then succeeds (the documented limit; PC: before expiry it reverts LabelAlreadyRegistered), and a token-level grant reads "not locked" (PC: a clean token passes), and a parent-token grant to a second account reads "not locked" (PC: the clean parent reads locked)
```

## 3. Schema, status rules and parameters
### 3.1 Status (WarrantCore enum; same words on both chains)
`UNBOUND · ACTIVE · LAPSED · STALE · QUARANTINED · VOID`. Precedence when several hold (display only): QUARANTINED > VOID > LAPSED/ENDED > STALE > LAPSED/BOND, LAPSED/RETIRED > ACTIVE. IDENTITY_UNKNOWN ranks with STALE, below LAPSED/ENDED, and replaces ACTIVE only.
- **QUARANTINED** (recorded per agent and per subject; permanent):
  - Sepolia: (a) recorded `breachSeq ≥ maxBreaches`; (b) ~~mode~~ dropped (`maxBreaches = 2 < REMOVAL = 3`, so a breach exit already meets (a); EXITED alone means a voluntary retire, shown as LAPSED/RETIRED); (c) accumulated `bondBurned ≥ maxBondBurn`.
  - Hedera: (a) DRAWDOWN recorded at a fresh-price checkpoint; (b) MISSED_HEARTBEAT, recorded at a checkpoint, by a late `heartbeat`/`trade`, or by anyone through the open `latchMissedHeartbeat`/`quarantine` (§4.3 items 8c, 9.2). Before END_TIME only. A recorded QUARANTINED never returns; an unrecorded display (`R_UNLATCHED_HEARTBEAT`) can turn into VOID or LAPSED/ENDED at END_TIME if nobody recorded it (disclosed END tail).
  - Triggers are observed, recorded states; not revert-only caps.
- **VOID (recorded; on Hedera judged as of `voidAt`):** **Identity reads are isolated:** every `ownerOf`/`getAgentWallet` read follows the §2 isolation rule (gas-capped, bounded returndata); a revert or short return = `identityUnknown`, which does not record VOID or revert a checkpoint, `recall` or `quarantine` (treated as not VOID). While identity is unknown: `trade` allows only HBAR→tUSD sells, which only reduce exposure; `heartbeat`, after the §4.3 lateness check, raises `lastHeartbeat` (the trader is fixed at `openBook`) and emits `IdentityUnknown`; `status()` and every gate use the isolated read, and `status()` serves the recorded state, or, where it would otherwise show ACTIVE, STALE/IDENTITY_UNKNOWN (so the resolver `text` still resolves); new capital (`deposit`, `setWeights`, step 6) is refused; exits, `WarrantFund`'s recall and recording are not refused. Disclosed: during an Identity-registry outage a wallet reset goes undetected. bind stores `ownerOf(agentId)` and `getAgentWallet(agentId)`; any later change of either (wallet reset, NFT transfer) records VOID permanently. Provenance is checked at bind (§3.7). Recording and `quarantine` are evaluated whatever the VOID/STALE state; precedence is for display only. In the Hedera fund, VOID recalls capital like QUARANTINED; it writes no ERC-8004 response. A public `latchVoid(agentId)` writes the record, since `status()` is a view. On Hedera it reads `latestRoundData` under the §2 isolation rule and stores `voidAt`, `voidShares` (the step-0 snapshot inside a checkpoint, live shares otherwise; §4.3 item 8b), the answer and `updatedAt`, zero meaning stale; on Sepolia it stores `voidAt` only. On Hedera, checkpoints run it inside each book's `this.step(i)`, after step 0 and before steps 2–3; it also runs inside `recall` and `quarantine`.
- **STALE (fails closed; not shown as warranted):** also `STALE/IDENTITY_UNKNOWN` when the Identity read fails and nothing is recorded; it is not a recall trigger in the Hedera `WarrantFund`, and the Sepolia `recall` rules for STALE are unchanged.
  - Sepolia: reference older than `2·GRID`, or the accumulator lags by more than `K` epochs.
  - Hedera: the last `N_STALE` checkpoints saw a stale price, or no checkpoint within `2·CHECK_INTERVAL`.
- **LAPSED (allows recall in the Hedera fund):** reason `BOND` is reversible; reasons `RETIRED` and `ENDED` are terminal. `ENDED` (Hedera): at or after the immutable pre-registered `END_TIME`, shared by WarrantFund and OracleSwap; nothing new is recorded from then on. Sepolia reason `RETIRED`: the vault is EXITED with `breachSeq < maxBreaches` (a voluntary retire; not reversible; no 8004 write). Reason `BOND`: current bond < `minBond` (`minBond > 0`, since the TEST tier's minimum is 0).
- **ACTIVE:** bound, and none of the above.
- **UNBOUND:** not bound.

### 3.2 Bind (the fix for the front-run)
- `policyHash = keccak256(abi.encode(POLICY_TYPEHASH, policy))` is **recomputed inside bind from the policy struct**; a passed hash is not trusted.
- `requestHash = keccak256(abi.encode(DOMAIN_TAG "warrantine-v1/bind", block.chainid, address(this), VALIDATION_REGISTRY, agentId, subject, policyHash, salt))`.
- Bind requires `getValidationStatus(requestHash)` to return `validatorAddress == address(this)`, `agentId` equal, and **no response yet**. Measured on the live registry: `getValidationStatus` does not expose the stored `hasResponse` flag, and a response `(0, 0x0, "")` reads like none (only `lastUpdate` differs); an unfiled hash reverts "unknown". Exact rule: only the named validator (this contract) can respond, and WarrantCore always responds with tag `warrant:v1` and a non-zero responseHash, so "no response yet" == empty tag AND zero responseHash, plus this contract's own `responded[requestHash]` mapping.
- The registry enforces that only the agent's owner or operator filed the request, so the request is the agent owner's intent.
- **Only the agent's owner (`ownerOf`, read live) may call `bind`.** The same gate applies to `HederaWarrant`'s bind (one licence rule). ERC-8004 has no way to cancel a request; only the agent owner can withdraw one (by filing another, or by revoking the operator that filed it). Without this gate, a withdrawn request could be redeemed by anyone who knows its salt, and with an owner-or-wallet gate by the agent wallet, which is the curator key the warrant measures; either would spend the agent and the vault under withdrawn terms (one bind per agent and per vault, ever). B1 is unchanged: the request still pins the terms.
- One subject per agent, one agent per subject; a once-quarantined subject can never be bound again.
- Attack cell B1: a bind with any other policy, subject, chain or contract reverts. Positive control: the committed policy binds.

### 3.3 Policies (hashed; a change starts a new lineage)
**Referee constants are immutables of the referee contract, not policy fields.** The agent owner's policy holds only bounded mandate fields; everything that decides whether the referee can measure is fixed at deploy:
- **Sepolia `WarrantRegistry` immutables:** `FACTORY`, `REF_POOL` (our mirrored pool), `VAULT_CODE_HASH`, `BUNDLER_CODE_HASH` (the CuratorBundler runtime with the `OWNER` immutable masked and `FACTORY` substituted with the registry's `FACTORY`), `GRID`, `K`, and an expected `Tier` with every field fixed except `REF_SQRT_PRICE`. `bind` takes the `Tier` struct, requires `keccak256(abi.encode(tier)) == vault.TIER_HASH()` and each field equal to the expected tier, and requires `vault.curator()` to carry `BUNDLER_CODE_HASH`. Bounds: `maxBreaches ∈ [1, 2]`, `0 < maxBondBurn ≤ 5%` of the seed bond, `minBond > 0`.
- **Sepolia pool key:** `bind` also takes the `PoolKey` and requires `keccak256(abi.encode(MANAGER, FACTORY, hook, key, tier)) == extension.CONFIG_HASH()`, with `key.fee` and `key.tickSpacing` equal to registry immutables (the vault inherits FEE/SPACING from the key, and the charge is fee-weighted). The bundler check masks only `OWNER`, at offsets taken as constants from the pinned build's `immutableReferences`, and requires `bundler.FACTORY() == FACTORY` and `bundler.vault() == vault`.
- **Hedera `HederaWarrant` bind:** `FUND`, `VENUE`, `PRICE_FEED` and `maxPriceAge` must equal `WarrantFund`'s immutables; `minTradeInterval ≥ 30 min`; `maxDrawdownBps ∈ [100, 2000]`; `HEARTBEAT ≤ 12 h`; `maxNotionalUsd ≤` the fund's per-trade cap.
- A2/B1 cells: an outsider's own pool, own tier, own bundler, own fund/feed, or an out-of-bounds mandate each revert; PC: our tier and our fund bind.
- **Sepolia policy (mandate only):** `maxBreaches, maxBondBurn, minBond, version` + the vault's `Tier` struct (checked against the immutable expected tier; `TIER_HASH` differs per vault only through `REF_SQRT_PRICE`).
- **Hedera policy (mandate only):** `maxDrawdownBps, HEARTBEAT, maxNotionalUsd, minTradeInterval, version`; `FUND`/`VENUE`/`PRICE_FEED`/`maxPriceAge` are the fund's immutables (hashed into policyHash for the record, checked equal at bind).

### 3.4 Computed keys (Sepolia resolver)
- **Computed keys, each read live in the same call, raw decimal, no rounding:**
  | Key | Value (source) |
  |---|---|
  | `warrant` | `<STATUS>/<REASON>;since=<block>`, formatted from `WarrantRegistry.status(agentId)` ONLY, with the fixed §3.1 status and R_* words (R_NONE → `NONE`, e.g. `ACTIVE/NONE;since=N`) |
  | `warrant.breaches` | `<obs().breachSeq>/<maxBreaches>` |
  | `warrant.bond` | `<vault extsload(SLOT_BOND), low 128 bits>/<minBond>` (the registry's `_bond` read) |
  | `warrant.bondBurned` | `<bondBurnedLowerBound().lb>/<maxBondBurn>;lag=<lag>` (not `acc` alone). A lower bound: after a BOND_BURN record on the open record it can read below max while lag > K, until anyone's `sync` restores it; the page labels it "at least" |
  | `warrant.inrange` | `<tauV>/<block.number − seed block>`, the seed block a per-name table constant |
  | `warrant.mode` | the Ladder word for the vault's `extsload(SLOT_MODE) >> 32` (the registry's `_mode` read) |
  | `warrant.refAge` | `block.number − refCachedAt` |
  | `warrant.epochs` | `<synced>/<current epoch>`, the current epoch being the vault's stored epoch (the same read as `lag`) |
  | `warrant.policy`, `warrant.vault` | lowercase 0x hex |
- **An unbound entry** (`warrant().vault == 0`): only `warrant` (`UNBOUND/…`) serves; every other computed key returns `""`; nothing that reads the vault is called, so `resolve` does not revert for a bound-or-not name.
- **`addr`**: both `addr(bytes32)` and `addr(bytes32, 60)` serve `warrant().wallet` iff bound AND `warrant().voidBlock == 0` AND an isolated read of `IDENTITY.getAgentWallet(agentId)` returns exactly `warrant().wallet` AND an isolated read of `IDENTITY.ownerOf(agentId)` returns exactly `warrant().owner` (a transfer clears the wallet, but the wallet key can re-sign for the new owner; cell: transfer, then the wallet re-set for the new owner → 0). Any other outcome, a failed read included, serves the zero address (a reset wallet is no longer the agent's, whatever status() displays first; cell: quarantine then `unsetAgentWallet` → 0, PC: an ACTIVE agent serves its wallet). Any other coinType → empty bytes. The vault address is not served (tokens sent there are stuck).
- **Hedera names serve exactly:** the pointers, `description` and the 296 ENSIP-25 key; `warrant`, every other `warrant.*` key and `addr` serve ""/0; `REGISTRY.status` is not called for a Hedera id.
- `agent-registration[<ERC-7930 IdentityRegistry>][<id>]` = "1" while the bind exists, whatever the status, including after VOID (ENSIP-25). The key matches only exactly: lowercase hex, decimal id, compared by keccak of the whole key. Hedera names serve their 296 key "1" unconditionally, labelled as linked by its owner. Keys (ERC-7930 EVM encoding): Sepolia `agent-registration[0x0001000003aa36a7148004a818bfb912233c491871b3d84c89a494bd9e][<id>]`; Hedera 296 `agent-registration[0x00010000020128148004a818bfb912233c491871b3d84c89a494bd9e][<id>]` (same registry address; only the chain id differs).
- `description`: a computed one-line warrant summary from a fixed template (`claims-lint` scans every string literal in `src/WarrantResolver.sol`): Sepolia names "Warrantine licence: <STATUS>/<REASON> since block <N>. A licence, not a warranty."; Hedera names "Warrantine licence on Hedera testnet, linked by its owner; status is read on 296, not computed here." The ENS app shows `description` and `addr` but not custom keys, so this is what a person sees in the app.
- **Cut:** `agent-context` (a forwarded self-description would be owner-written, unbounded text from an upgradeable proxy). Free text from any record is not fed to another agent's prompt (A14).
- **Cut:** `warrant.successor` (successor spawn and regrow were cut); EAC-forwarded self-description keys.
- **Agent names are served only by `WarrantResolver`** (a PermissionedResolver scopes `setText` per key across every name, so it cannot be a per-agent writer).
- **Hedera agents' names:** they resolve to pointers fixed at `WarrantResolver` construction (no setter) (`warrant.chain`, `warrant.contract`, `warrant.agentId`), labelled "linked by its owner". The ENS name does not compute a Hedera warrant: the resolver cannot read 296 without a relayer, and we will not add one. The page and `warrant-check` read 296 directly.

### 3.5 Off-chain, labelled "measured, not enforced"
Action count; mean/p95/max shortfall (bps) for Sepolia; trade count and notional for Hedera; dry-run rejects; declines with "the model's stated reason" (a log, not proof of reasoning).

### 3.6 Parameters (derived from measurements, fixed here and pre-registered before the first run)
| Parameter | Chain | Fixed value | Derivation |
|---|---|---|---|
| `maxBreaches` | Sepolia | **2** | One breach ≈ 46 min of observed out-of-range time; 3 breaches already exit the vault, so 2 quarantines before the vault exits itself |
| `maxBondBurn` | Sepolia | **5% of the seed bond** | Reagent X_B burned ≈5e-7 of its bond per epoch; the worst single action burns ≈7.3e-4 × NAV/bond |
| `minBond` | Sepolia | **50% of the seed bond (shares)** | > 0; above one worst-case action (≤ 0.42 × bond at the deposit cap) |
| `K` | Sepolia | **40** | ≈16.3k gas per epoch read + ≈150k fixed: (1M − 150k)/16.3k ≈ 52; 40 leaves margin |
| `GRID` | Sepolia | **20 blocks** (STALE at 40) | Touchstone's own freshness rule; each vault must be poked at least every 40 blocks (the watchdog pokes). Sepolia blocks average 13.7 s, not the TEST tier's assumed 12 s |
| Mirror schedule, threshold | Sepolia | **read mainnet every 5 blocks; trade on ≥ 2 ticks; multiplier 1** | Sepolia gas ≈ 240 wei, so cost is negligible |
| Curator triggers | both | **Sepolia:** ≥ 20-tick reference move since the last ask, position within 10% of its range edge, or out of range; else every 2 h. **Hedera:** ≥ 1% Chainlink move since the last ask; else every 3 h. **Allocator:** on each new fund deposit; else every 6 h | ≈ 8–15 Claude calls/h across 6 roles at ≈ 8 s each, within the model's rate limits; a pause is logged "offline" |
| `maxDrawdownBps` (mandate floor) | Hedera | **800 (8%)** | Meaningful against HBAR's normal multi-day volatility; an agent can always hold tUSD; not tuned to trigger |
| `HEARTBEAT` | Hedera | **6 h** | Twice the 3 h ask cadence; leaves room under the model's rate limits |
| `CHECK_INTERVAL` | Hedera | **90 min** | Measured ≈ 2.5 HBAR per self-scheduled tick, paid by the contract: ≈ 40 ticks ≈ 100–120 HBAR over 60 h. Anyone may also call `checkpoint()` |
| `GRACE` (FundClock) | Hedera | **600 s** | An outside `tick(currentSeq)` restarts a dead loop only past `nextCheck` + `GRACE`; HSS fired at expiry + 0.02–0.10 s when measured |
| `C_STEP` (`step(i)`'s own cost in `G_MIN`) | Hedera | **700,000 gas** | ≥ 2× the measured worst step (325,319 gas, `test_GF_C_STEP_covers_twice_the_measured_worst_step`); the deploy script also checks it against a 296/fork gas ratio |
| `maxPriceAge` / `N_STALE` | Hedera | **14,400 s (4 h) / 2** (was 3,900 s) | Measured (`audits/g0/chainlink-hbar-usd-rounds.json`, 600 rounds over 300 h): the feed is deviation-only at **0.5%** (every round moved ≥ 50.0 bps), no time heartbeat under 7.3 h; longest gap 26,221 s, p99 10,770 s. An earlier estimate of a 1 h heartbeat was wrong. At 3,900 s the fund would be stale 19% of the time (63 episodes); at 14,400 s 1.4% (2 calm-price episodes, which show the fail-closed STALE path live); at 28,800 s 0%. 4 h halves the dead-feed window against 8 h. While the feed is alive its answer is within 0.5% of the true price whatever its age; maxPriceAge only detects a dead feed |
| `maxNotionalUsd`, `minTradeInterval`, spread | Hedera | **$5, 30 min, 100 bps** (spread ≥ the measured 0.5% deviation threshold) | Rule: before pre-registration, the spread is set ≥ the feed's measured deviation threshold (from round history). Pre-registered arithmetic: a $5 trade at 100 bps costs 0.5% of a $10 book, so 16 round trips' worth of spread alone reach the 8% floor; the prompt states this cost |
| Capital per agent, per-agent cap, venue inventory | Hedera | **$10 tUSD each, cap $10, venue HBAR = ceil(3 × $10 / (0.5 × the live Chainlink price at the deploy plan)) (≈ 1,340 HBAR at $0.0449) + 1,000 tUSD** (was 900 HBAR + 30 tUSD at $0.05) | Testnet HBAR budget: FundClock 150, agent gas 120, deploys 50, venue inventory, reserve; the faucet adds 100/day/account |

## 4. Contracts (Solidity 0.8.26, cancun, via_ir; no owner, no proxy, no setter except the documented exceptions)
**Documented exceptions to the no-admin rule (each an immutable address set at deploy, listed in the no-admin lint):** (1) `ALLOCATOR.setWeights` (new allocations only); (2) the depositor `OPS`: `WarrantFund.deposit/requestExit`, `WarrantAllocator.deposit`, and OracleSwap inventory withdrawal only after `END_TIME`. (3) `WarrantRegistry.bind` (Sepolia) is sent by the agent's ERC-8004 owner, read live for that agent id (no address of ours; §3.2), pinned in the lint to that exact statement. tUSD has a fixed supply minted once at deploy, with no minter.
### 4.1 `WarrantCore` (library; both chains)
Bind checks (§3.2), the status precedence, the recorded quarantine, quarantine open to anyone, and the single terminal `validationResponse(…, 0, …, "warrant:v1")`. Idempotency is keyed on `responded[requestHash]`, not on the recorded flag: `quarantine` of an agent with the quarantine flag set (`qLatch`, never the VOID flag; §4.2 decision 5) whose response is not yet written retries the write (Sepolia and Hedera); once written, a further call is a no-op with no second write. The interface is `IWarrant`: `status(agentId) → (Status, reasonCode, sinceBlock)`, `quarantine(agentId)`, `policy(agentId)`.

### 4.2 Sepolia
- **`WarrantRegistry`** (uses `WarrantCore`):
  - `bind(agentId, vault, sv, policy, salt)`.
    - Provenance: as in decision 8 below (`create2` from the bundler's bound salt), `TIER_HASH`, the HOOK↔VAULT back-pointers (A1).
    - Wallet: `getAgentWallet(id) == bundler.OWNER()`.
    - Plus the §3.2 checks.
  - `status(id)`.
  - `sync(id, n)`: open; adds CLOSED epochs strictly in order, where closed means `e < vault._epoch` (the stored epoch, slot 8; Touchstone writes burns into `_records[_epoch]` and rolls only at its next checkpoint) and not the open record. `status()` and `quarantine` add the open record `_records[_epoch]` on top. K's lag is `vault._epoch − synced`. Top-ups do not offset burns (A3, T-ACC).
  - `quarantine(id)`.
  - `REF_POOL`, the tier, the pool key and the bundler are registry immutables (§3.3), so a curator's own pool or tuned referee is refused (A2).
  - **Implementation decisions (each checked by a design review before code):**
    1. **Where the accumulator starts** (`synced` = the next closed epoch to add): Touchstone epochs are absolute (`block.number / EPOCH`) and records exist only from a vault's seed epoch on (none before; skipped epochs leave empty records, which add 0). `bind` sets `synced = EPOCH_FLOOR = REF_INIT_BLOCK / EPOCH`, where `REF_INIT_BLOCK` (constructor argument, read by the deploy script from the reference pool's `Initialize` event; 12,265,249 for ours, epoch 102,210) is the pool's initialisation block. Proof: the tier pins `REF_POOL`; the factory pins the hook code; the hook's constructor calls `observe([GRID_SEC + REF_WINDOW])` on `REF_POOL`, which reverts before the pool's first observation, so no vault on `REF_POOL` is seeded before `REF_INIT_BLOCK`. A vault seeded long after the floor starts STALE (lag > K) until anyone syncs it.
    2. **Expected tier from one constructor argument:** the constructor takes the expected `Tier` (its `REF_SQRT_PRICE` must be 0) and derives `EXPECTED_TIER_MASKED = keccak256(abi.encode(tier))`, `REF_POOL`, `EPOCH` and `GRID` from it (no duplicated constants); bind requires `keccak256(abi.encode(tier)) == vault.TIER_HASH()` AND the same hash with `REF_SQRT_PRICE := 0` equal to `EXPECTED_TIER_MASKED`. `VAULT_CODE_HASH` is read from `FACTORY.VAULT_CODE_HASH()` in the constructor. `K` and `SEED_BOND = S_SEED − DEAD = 1e24 − 1e15` shares are constants.
    3. **Two separate flags:** `qLatch` (QUARANTINED, with its block and reason) and `voidLatch` (VOID, with `voidAt` and reason). Neither implies the other. A VOID agent is quarantinable only when a quarantine predicate holds, and VOID alone does not write the ERC-8004 response. **When the predicate is judged for a VOID agent (the same rule as §4.3 step 2):** at the time of the `quarantine` call, on all conduct since the seed, including breaches and burns after `voidAt`. Reason: Sepolia VOID freezes nothing in the vault; the bundler `OWNER` key that the agent's wallet named at bind keeps sole control, so conduct after the VOID is still that key's conduct under the filed request. A snapshot at `voidAt` would let the agent owner (or a curator that owns its NFT), seeing a breach coming, clear the wallet (`setAgentWallet`, `unsetAgentWallet` or a transfer; only the agent owner can) and so shield the agent from the 0, an owner overrule. Hedera differs because `trade` checks VOID live, so a VOID book cannot act after `voidAt` and is judged once as of it. The 0 answers the request the original owner filed (its requestHash), not the agentId's later holder. Disclosed.
    4. **What `status()` shows before the quarantine is recorded:** QUARANTINED when `qLatch` is set, OR when (a) `breachSeq ≥ maxBreaches` (always evaluated, O(1)), OR when (c) holds on the LOWER BOUND `acc + Σ(the first min(lag, K) unsynced closed epochs) + the open record` (every term ≥ 0, so a bound ≥ `maxBondBurn` proves (c)); reason `UNLATCHED_*` tells anyone to call `quarantine`. STALE (lag) is shown only when the bound is below `maxBondBurn` and lag > K. Rule: once a predicate holds, the status is never ACTIVE or LAPSED; `qLatch` has no path that clears it (I-MONO). Strict monotonicity of the displayed reason is not claimed: before the quarantine is recorded, the open record can leave the K window.
    5. **`quarantine(id)`:** `latchVoid` first; then if `!qLatch`, requires (a), or (c) on the same lower bound (no `Lag` revert; if the bound is short, anyone may `sync` and retry), else reverts `NotBreached`; sets `qLatch` for the agent and marks the subject; then, if `!responded[requestHash]`, the terminal write under the isolation rule (gasleft guard `G_REC·64/63 + G_POST`, cap `G_REC`, no returndata copied; a callee failure emits `RecordPending` and any later `quarantine` retries; success sets `responded`). responseHash = `keccak256(abi.encode(agentId, vault, reason, qLatchBlock))` (non-zero), tag `warrant:v1`, response 0. With `qLatch` set and `responded`: a no-op. Gas caps are ≥ 4× the LIVE Sepolia execution cost; the fork's `cancun` schedule under-prices a first state write ~4×, so the fork cost is not the measure. Live execution = `eth_estimateGas(call)` − the empty-call intrinsic − the standard calldata cost (4/16 per byte; a codeless call pays the EIP-7623 floor instead, so it is not a valid baseline), computed by `script/ops/gas_caps.py`, which calibrates the method on the day (a bare and a padded `name()` agree within 1%) and refuses a deploy below 4×; measured values in `audits/g1/gas-caps.json`: `G_ID` 43,000 (Identity reads 8,506 live: 5.06×; 10,711 on the fork), `G_VAL` 99,000 (`getValidationStatus` 21,963: 4.51×), `G_REC` 1,600,000 (a first `validationResponse` 368,016 live: 4.35×; 111,990 on the fork); `G_POST` 40,000 ≥ 2× the measured post-call work (≤ 2,170 at the threshold, an upper bound measured by the burner cell, which asserts the 2×). Re-measured before deployment.
    6. **Bind's request check:** a gas-capped staticcall of `getValidationStatus` that must return exactly 224 bytes (6 head words + a zero tag length; any response carries our tag, so ≥ 256 bytes, refused), decoded with tag offset `0xc0`, tag length 0, `validator == this`, the same agentId, response 0, responseHash 0, and `!responded[requestHash]`. Identity reads (`ownerOf`, `getAgentWallet`) are gas-capped, exactly 32-byte clean-address returns; at bind a failed read reverts; in `status()` it gives STALE/IDENTITY_UNKNOWN (replacing ACTIVE only); in `latchVoid` it records nothing.
    7. **One bind per agentId ever and one per vault ever** (no rebind after VOID or a retire; a quarantined subject is never bound again follows). The bind script asserts the agentId equals `agents/fleet.json`'s and dry-runs the exact calldata on a fork first (a wrong agentId whose wallet is the bundler OWNER would spend the vault forever). `sinceBlock` = the recorded block for recorded states, else the bind block (also for an unrecorded QUARANTINED display).
    8. **Provenance:** `bundler = vault.curator()`; `vault == create2(FACTORY, keccak256(abi.encode(bundler, sv)), VAULT_CODE_HASH)` (Touchstone binds salts to the caller, the bundler); `extcodecopy` of the bundler with its 15 `OWNER` words zeroed at constant offsets (verified by a fork test against two live bundlers with different owners) hashes to `BUNDLER_CODE_HASH` (FACTORY stays in the hashed code), and the 15 words are all equal before they are zeroed, so `OWNER()` is the key every `onlyOwner` check uses (otherwise a hand-built runtime with mixed words passes); `bundler.FACTORY() == FACTORY`, `bundler.vault() == vault`, `vault.HOOK() == key.hooks`, `hook.VAULT() == vault`, `key.fee == FEE`, `key.tickSpacing == SPACING`, `IExtension(vault.EXTENSION()).CONFIG_HASH() == keccak256(abi.encode(MANAGER, FACTORY, hook, key, tier))`. STALE (Sepolia) = `!hook.obs().refFresh`, or lag > K with the bound short (item 4).
    9. **Clarifications (resolved against an independent model; the code and `model/warrant.py` agree on each):** `status()` shows VOID when a successful live Identity read differs from bind, before anyone records it (reason VOID_OWNER/VOID_WALLET, since = the bind block; recorded: since = `voidBlock`); VOID_OWNER is checked before VOID_WALLET, and a successful differing read is VOID even if the other read failed; IDENTITY_UNKNOWN replaces ACTIVE only (LAPSED/* wins over it); within one status: (a) before (c), STALE_REF before STALE_LAG, RETIRED before BOND; a recorded state is its non-zero block; "current bond" = `_bank.bondShares` (the reserve's bond part is not counted until it settles); lag = `max(vault._epoch − synced, 0)`; the bound's window is the OLDEST min(lag, K) unsynced closed epochs, plus the open record once; freshness = the hook's own `refFresh` (stale at age ≥ 2·GRID); sums are exact (bond shares ≤ 1e24 fit every width used).
- **`WarrantResolver`:**
  - ENSIP-10 `resolve`, `text`, `addr`, `supportsInterface`.
  - Computed keys first; for Hedera agents' names, the fixed pointers.
  - **No storage writer:** each name's entry is fixed at construction: a table keyed by `node = namehash(<label>.warrantine.eth)` → (chain, contract, agentId, seed block), in constructor storage only, written once. `resolve(name, data)` serves only if the node in `data` is in the table AND `namehash(name) ==` that node (so a deeper name such as `magpie.kestrel.warrantine.eth`, or a foreign parent pointing at this resolver, is served nothing); otherwise `text` returns `""`, `addr` returns 0, and an unknown selector reverts `UnsupportedResolverProfile`. Direct `text`/`addr` calls use the same table. `REGISTRY`, `IDENTITY` and the parent node are `constant`s, so `RESOLVER_CODE_HASH` covers them. A `link`/relink setter is forbidden; a static check (cpg) confirms there is no SSTORE outside the constructor. Agents added later need a new resolver deploy; the label table is written to constructor storage, so every resolver has the same runtime code. The page and `warrant-check` require `EXTCODEHASH == RESOLVER_CODE_HASH` (pre-registered), read the name's entry through `entry(bytes32 node) view returns (chain, contract, agentId, seedBlock)`, and reject any entry whose FULL (chain, contract, agentId, seedBlock) differs from that label's FIRST committed mapping. `seedBlock` = the block of the vault's seed transaction (`armAtSeed`, inside the tier factory's deploy: the block of its `Deployed` log for that vault), committed with the mapping. For a Sepolia entry the constructor requires `contract == REGISTRY` and the code calls only the constant. Resolver addresses deployed later are appended to a committed file marked "added after pre-registration".
  - The page and `warrant-check` verify the resolver address (A7).
  - `supportsInterface` advertises ENSIP-10 and the text/addr profiles only, not IERC7996. `warrantine.eth` itself has no resolver. Only the committed names are ours: a copycat parent (for example `kestrel.warrantine-eth.eth`) can deploy the same runtime, which is why `warrant-check` checks the name and the full entry, not the code alone (disclosed).
- **`WarrantAllocator`** (rule-based):
  - `deposit(id, amounts)`: only the immutable `OPS`, only to an agentId in the immutable fleet, and only while ACTIVE; the check and the deposit happen in one transaction (A13).
  - `recall(id)`: open to anyone when the status is QUARANTINED, VOID or LAPSED; for STALE only once the lag is ≥ 2·K epochs; it gates on the underlying QUARANTINED/VOID/LAPSED conditions, not on the displayed reason (not built, §14 row 43; only the Hedera `WarrantFund` recalls).
  - `withdraw`: always open, whatever the vault's status (STALE included: Touchstone withdrawals do not depend on the reference); always sends to `OPS` (I-EXIT).

### 4.3 Hedera (296)
- **`WarrantFund`** (the referee and custody):
  - `openBook(agentId)`: only for the ≤ 3 agentIds fixed at construction, called by that agent's wallet; the trader key is fixed.
  - `trade(agentId, side, amountIn, minOut)`:
    - only the book's trader;
    - checks VOID live (wallet and owner vs the bind snapshot), so a wallet reset freezes the book at once; the VOID record (with `voidAt`, `voidShares`, the Chainlink answer and `updatedAt`) is stored by a checkpoint, `recall`, `quarantine` or anyone's `latchVoid`; a buy or sell reverts when the book has a recorded quarantine or VOID, is QUARANTINED or VOID, or at/after END_TIME; such books are recalled by `WarrantFund` at the next checkpoint, which anyone may call;
    - respects `maxNotionalUsd` and `minTradeInterval`;
    - routes to `OracleSwap`;
    - counts as a heartbeat.
  - `heartbeat(agentId)`: only the trader. The harness sends it on every Hedera ask, a noop included, and logs the tx.
  - **Lateness is checked at the heartbeat itself:** `heartbeat` and `trade` first check VOID live (isolated read) and revert if VOID. Then, before raising `lastHeartbeat`, if shares > 0, now < END_TIME and now − lastHeartbeat > HEARTBEAT, they write the MISSED_HEARTBEAT record and return without trading (a revert would undo the record).
  - `checkpoint()`:
    - open to anyone;
    - runs the §2 steps in order;
    - is bounded by its loop over ≤ 3 bound books; the scheduled gas limit = (FundClock.tick's reschedule cost + 64/63 × (step 0 + step 1 + steps 6–7 + `G_FEED`·64/63 + 3·G_MIN)) × 1.3 (the deploy script measures steps 0, 1, 6 and 7 together as one whole honest 3-book checkpoint) with every third-party callee burning its full cap; it must be < 15M, asserted by test before deploy;
    - emits `Checked(agentId, fresh, navPerShare, peak, status)`.
  - `deposit(tUSD)` and `requestExit(shareWad)` (item 13): only the depositor (our ops key, immutable); settled at the next checkpoint, in kind; `requestExit` is not blocked (I-EXIT); `deposit` is refused while identity is unknown.
  - `setWeights(uint16[] bps)`:
    - only `ALLOCATOR` (immutable, set at deploy);
    - affects only new allocations;
    - reverts if any weight targets a non-ACTIVE agent;
    - does not touch status, `WarrantFund` recalls or withdrawals.
    - This is the documented exception to the no-setter rule.
  - Curators have **no withdrawal path**.
  - Accounting:
    - books hold tUSD (6 dp) and native HBAR (tinybars, 8 dp in the EVM);
    - `navPerShare` uses shares minted and burned only at checkpoints;
    - balances are internal counters, not derived from `address(this).balance` (a native Hedera transfer credits HBAR without executing code, as measured on 296); I-SOLV: `address(this).balance ≥ Σ book HBAR` and tUSD balance ≥ Σ book tUSD.
- **`HederaWarrant`** (uses `WarrantCore`): the facts come from `WarrantFund`; the subject key is (FUND, agentId), with `address(FUND)` in the requestHash (item 3 below). `WarrantFund`'s constructor deploys `HederaWarrant(address(this))`, so both addresses are fixed with no setter and no precomputed CREATE address.
- **`OracleSwap`:**
  - `swap` is callable only by `FUND` (immutable), so outsiders cannot trade our liquidity against a lagging feed;
  - it fills at the Chainlink HBAR/USD price (`latestRoundData`, answer > 0, `updatedAt` within `maxPriceAge`), with a fixed spread;
  - it refuses fills beyond its inventory;
  - the inventory is ours (disclosed); it is withdrawable only after the immutable pre-registered `END_TIME`, so we cannot force a breach by starving a side; inventory ≥ the value of every book in each asset at ±50% of the seed price;
  - it holds native HBAR: `receive` is used only through contract calls (a Hedera quirk).
- **`FundClock`:**
  - holds only the fee HBAR (kept apart from book HBAR, because HSS charges the calling contract);
  - `tick(seq)` first reschedules (`0x16b.scheduleCall(self, now + CHECK_INTERVAL, gas, 0, tick(seq+1))` after a `hasScheduleCapacity` probe), then calls `fund.checkpoint()` under try/catch, so a failing checkpoint never kills the loop; only `seq == currentSeq` reschedules, so a delayed old call cannot start a second chain; on a successful `scheduleCall`, `currentSeq = seq+1` and `nextCheck = expiry`; on failure (rc ≠ 22 or zero address) both stay, `ScheduleFailed` is emitted and an outside restart is allowed;
  - `nextCheck()` is a view;
  - a failed schedule (`scheduleCall` returns rc/zero and does not revert) emits `ScheduleFailed`;
  - only the scheduled call itself (`msg.sender == address(this)`) reschedules; an outside `tick(currentSeq)` may restart the loop only past `nextCheck` + `GRACE` (600 s), so nobody can start parallel chains billed to the clock. `GRACE` cannot observe a pending schedule: while HSS fires within `GRACE` of its expiry (measured on 296 at +0.02–0.10 s), at most one schedule is pending; if HSS fires later than that (but within `CHECK_INTERVAL` + 2·`GRACE` of its expiry) and an outsider restarted the loop, at most one stale schedule also exists (later still, each outside restart can leave one more; the 64×64 run reached 2 only beyond that latency), which runs one checkpoint and never reschedules (the seq gate), at the cost of at most one extra executed tick (≈ 2.5 HBAR, §3.6) per restart, and a restart comes at most once per `CHECK_INTERVAL` + `GRACE`;
  - does not compare `block.timestamp >= nextCheck` inside the scheduled call (it reads 1–2 s early on 296);
  - the gas limit is sized by the §4.3 scheduled-limit formula (a too-low limit is charged in full and the loop dies silently); it needs ≥ gasLimit × 169 tinybar before each run; a balance of 0 stops the loop silently, so the watchdog alerts on a missed `nextCheck`;
  - it runs "while its HBAR budget lasts".

- **Implementation decisions:**
  1. **`WarrantCore.sol` is frozen byte-for-byte.** The deployed registry's metadata hashes its source, so changing it would break the "code hash equals the build" evidence. `HederaWarrant` imports it unchanged (`requestHash`, `readUnanswered`, `readAddress`, `writeZero`). The Hedera reason codes are constants of `HederaWarrant` numbered from 12: `R_DRAWDOWN` 12, `R_MISSED_HEARTBEAT` 13, `R_UNLATCHED_HEARTBEAT` 14, `R_ENDED` 15, `R_STALE_PRICE` 16, `R_STALE_CHECK` 17. Codes 0–11 keep the meanings of `WarrantCore`.
  2. **Deploy order and the FUND/VENUE cycle.**
     - **`OracleSwap` first,** constructed with `fund` = the CREATE address of the deploying EOA at its next nonce. The deploy script computes it and refuses to run if the nonce has moved. (Checked on 296: an earlier test deploy landed at the `cast compute-address` result.)
     - **`WarrantFund` second.** Its constructor requires `VENUE.FUND() == address(this)`, and `VENUE`'s `FEED`, `MAX_PRICE_AGE`, `END_TIME`, `TUSD`, `OPS` and `G_FEED` equal its own; otherwise it reverts. A wrong address therefore fails closed at deploy and cannot go live. For the venue only, this replaces the "no precomputed address" rule above: that rule's risk was a silent mismatch, and the constructor check removes it.
     - **`SPREAD_BPS` is a constant of `OracleSwap`** (100), so no venue with another spread can pair.
     - **`HederaWarrant`** is created by the fund's constructor, and its `FUND` is `msg.sender` at construction, so the warrant–fund pair stays fixed with no precompute.
     - **Inventory** is deposited only after the fund is deployed and the pairing is re-checked by script.
     - **tUSD** is a plain ERC-20 (6 dp; the whole fixed supply is minted once to `OPS` in its constructor; no minter, no owner). It is not an HTS token, so no association is needed.
  3. **The subject.** Books are 1:1 with the ≤ 3 agentIds fixed in the fund's constructor, so the bind subject is `address(FUND)`, and the agentId selects the book. The requestHash already covers chainid, `HederaWarrant`, agentId, subject, policyHash and salt.
     - **B1 on Hedera:** another fund (subject), another policy, another chain or another `HederaWarrant` each changes the hash, so the bind reverts.
     - **The Hedera subject key is (FUND, agentId).** §2's "book id" and §3.2's "one agent per subject" read as: one bind per agentId = one bind per book. `HederaWarrant` keeps no per-FUND subject flag; such a flag would mark every book.
  4. **Bind (`HederaWarrant.bind(agentId, policy, salt)`).**
     - Order of checks:
       1. agentId is one of the fund's `AGENT_IDS`, and never bound before;
       2. the policy's `FUND`, `VENUE`, `PRICE_FEED` and `maxPriceAge` equal the fund's immutables;
       3. bounds: `maxDrawdownBps ∈ [100, 2000]`, `0 < HEARTBEAT ≤ 12 h`, `0 < maxNotionalUsd ≤ MAX_NOTIONAL` (the fund's per-trade cap, in 6-dp USD), `minTradeInterval ≥ 1800 s`;
       4. the isolated Identity reads succeed and the wallet is non-zero;
       5. `readUnanswered` (exactly 224 bytes, validator `this`, the same agentId, empty answer) and `!responded`;
       6. finally, `msg.sender == ownerOf(agentId)` read live (decision 23).
     - It stores `owner`, `wallet`, `bindTime`, `requestHash`, `policyHash` and the four mandate fields.
     - There is no write into the fund. The fund reads these through a view, and its heartbeat reference is `max(book.lastHeartbeat, bindTime)`, so the heartbeat clock starts at bind without a cross-contract write.
     - One bind per agentId ever, so a quarantined book cannot be rebound.
  5. **`openBook(agentId)`:** only after bind, only by the bound `wallet` (proving that key can act, not only the owner's claim). It fixes `trader = msg.sender` once. A second call reverts.
  6. **`trade(agentId, side, amountIn, minOut)`.** One storage reentrancy lock covers `trade`, `heartbeat`, `latchVoid`, `latchMissedHeartbeat`, `deposit` and `requestExit`. Transient storage is not used: its support on 296 has not been checked. In order:
     1. `msg.sender == trader` (H4).
     2. The live VOID check: isolated `ownerOf` and `getAgentWallet`; a successful read that differs from bind reverts `Void`. An unknown identity allows only `side == SELL` (HBAR→tUSD).
     3. Revert if the fund has a recorded quarantine or VOID, or if `now ≥ END_TIME` (H13).
     4. Lateness: if the book is LATE (item 8a), write the MISSED_HEARTBEAT record (`qBlock`, `qReason`), emit, and return without trading. This step is reached only when the book is not VOID: step 2 reverts on a live VOID, step 3 on a recorded one.
     5. `now − lastTrade ≥ minTradeInterval`.
     6. `amountIn ≤` the book's holding of the input asset.
     7. Then the venue fill:
        - **Sell:** `VENUE.swap{value: amountIn}(SELL, amountIn, minOut)`.
        - **Buy:** `TUSD.approve(VENUE, amountIn)`, then `VENUE.swap(BUY, amountIn, minOut)`, which pulls the tUSD with `transferFrom`.
        - **Return:** the venue returns `(amountOut, price, roundId)`.
     8. Notional: the USD value of `amountIn` at the returned `price` must be `≤ maxNotionalUsd`, else the whole call reverts. A SELL's notional is rounded up.
     9. Update both counters of the book and the fund totals; set `lastTrade = lastHeartbeat = now`; emit `Traded`.

     The fund's `receive` accepts HBAR only from `VENUE` and does nothing else. HAPI transfers credit it without executing code, so the counters stay internal (I-SOLV is `≥`).
  7. **`heartbeat(agentId)`:** steps 1, 2 (VOID reverts; an unknown identity is allowed and emits `IdentityUnknown`), 3 (a recorded quarantine or VOID, or `now ≥ END_TIME`, reverts) and 4 of `trade`; then `lastHeartbeat = now`. So `lastHeartbeat` cannot pass a recorded `voidAt`.
  8. **One lateness predicate and two open recording functions on the fund.**
     - **8a. LATE.** Let `ref = max(lastHeartbeat, bindTime)`.
       - **A book with a recorded VOID** is LATE iff `voidShares` (shares > 0 at `voidAt`, stored by `_latchVoid`) and `voidAt < END_TIME` and `voidAt > ref + HEARTBEAT`. Every term is frozen when the VOID is recorded, so later `WarrantFund` recalls, exits or heartbeats cannot change it.
       - **A book without a recorded VOID** is LATE iff it is bound, `shares > 0`, `now < END_TIME` and `now > ref + HEARTBEAT`. Shares change only at a checkpoint, and that checkpoint evaluates step 3 on its step-0 snapshot before `WarrantFund` settles exits or recalls, so no burn can erase a lateness that held before it.
       - **Written as an addition, not a subtraction,** so `lastHeartbeat > voidAt` cannot underflow.
       - **Its users:** `trade`/`heartbeat` step 4, `latchMissedHeartbeat`, `status` 10.3, and the checkpoint's step 3 (§2 step 3 agrees).
       - **Nothing new is recorded at or after `END_TIME`** (§2): 8c and 9.2 record nothing when `now ≥ END_TIME`, whatever LATE says.
       - **Disclosed END exception to I-MONO:** an unrecorded `QUARANTINED/R_UNLATCHED_HEARTBEAT` becomes `LAPSED/ENDED` (or `VOID`, which outranks ENDED) at `END_TIME` if nobody recorded it before; the I-MONO handler whitelists exactly these two transitions, only at `now ≥ END_TIME`. This is the same END tail as §2 (a floor crossed after the last pre-END check is not recorded). A recorded quarantine is permanent.
     - **8b. `latchVoid(agentId)`, open to anyone.**
       - It is a no-op on an unbound book or on one whose VOID is already recorded, and does not revert for either.
       - It reads Identity under the isolation rule. If a successful read differs from bind, it reads the feed under the isolation rule and stores `voidAt = now`, `voidShares`, the answer and `updatedAt` (0 = stale). The body is `_latchVoid(agentId, sharesAtLatch)` and stores `voidShares = (sharesAtLatch > 0)`: the checkpoint's `step(i)` passes the book's step-0 snapshot shares; the external `latchVoid` and every other caller pass live shares, which equal the next step-0 snapshot because shares change only at a checkpoint. A failed Identity read records nothing.
       - It also runs at or after `END_TIME`: VOID is a fact, not a judgement of conduct.
       - The body is an internal `_latchVoid`. The checkpoint's `step(i)` calls the internal body, not the locked external function.
       - **The rule is tied to the checkpoint, not to the caller:** while a checkpoint runs, every `_latchVoid` (step(i), `WarrantFund`'s step-5 recall check, any other path) passes the step-0 snapshot; outside one, live shares. `checkpoint` holds the fund lock for its whole run, so an external `latchVoid`, `latchMissedHeartbeat` or a re-entrant `HederaWarrant.quarantine` from a hostile Validation registry reverts mid-checkpoint. Tests: a Validation mock that calls `latchVoid(book2)` during book 1's step 4b reverts; an outsider's `step(i)` reverts, the checkpoint's own succeeds (PC). Mutants: drop the checkpoint lock; drop `step(i)`'s self-only or flag check.
     - **8c. `latchMissedHeartbeat(agentId)`, open to anyone.** It runs `_latchVoid` first. Then it records MISSED_HEARTBEAT iff `now < END_TIME`, the book is LATE (8a), and no quarantine is recorded; otherwise it reverts `NotLate`. An offline curator can therefore be quarantined without waiting for a checkpoint.
     - **Disclosed:** `voidAt` is the time the VOID was recorded, not the moment of the wallet rotation. The fleet runbook records VOID right after any wallet rotation.
  9. **`HederaWarrant.quarantine(agentId)`, open to anyone.** In order:
     1. `fund.latchVoid`.
     2. If the fund has no recorded quarantine: if `now < END_TIME` and the book is LATE (8a), `fund.latchMissedHeartbeat`; otherwise revert `NotBreached`. VOID alone does not quarantine: this is the Hedera A15/V-S analogue. DRAWDOWN is recorded only by the checkpoint. Once a quarantine is recorded, a retry works at any time, including at or after `END_TIME`.
     3. Then, as on Sepolia: if `!responded[rh]`, set `responded` first. Read `gasleft()` after that SSTORE, then call `writeZero` with the cap `max(G_REC, sat(gasleft() − G_POST − C_FRAME)·63/64)`, where `sat` saturates at 0, so a tight caller gets `GasGuard`, never a 0x11 panic. This applies the forward-gas fix here; `WarrantCore` is unchanged. Only this open `quarantine` forwards gas; the checkpoint's step 4b (`recordQuarantine`) uses the fixed cap `G_REC`, so a burning Validation registry cannot take the checkpoint's gas from the other books or the exits.
        - The guard inside `writeZero` still requires `cap·64/63 + G_POST`, so a caller cannot starve the write below `G_REC`.
        - A retry with more gas always cures a pending record.
        - `C_FRAME` is 2× the measured cost between the `gasleft()` read and the guard, written by script. T-Q also sweeps the gas limit up to the block limit and asserts no `GasGuard` above the threshold.
        - A callee failure clears `responded` and emits `RecordPending`; any later `quarantine` retries.

     responseHash = `keccak256(abi.encode(agentId, FUND, qReason, qBlock))`. A recorded VOID alone does not write the ERC-8004 record.
  10. **`status(agentId)` (`HederaWarrant`, read-only),** first match:
      1. UNBOUND;
      2. the recorded quarantine (QUARANTINED, `qReason`, `qBlock`);
      3. QUARANTINED with `R_UNLATCHED_HEARTBEAT` while `now < END_TIME` and LATE (8a) holds; a live, unrecorded VOID is judged as if recorded now (`voidAt = now`, `voidShares = shares > 0`); unknown identity = not VOID;
      4. the recorded VOID, else a live VOID read;
      5. LAPSED/ENDED at `now ≥ END_TIME`;
      6. STALE:
         - `R_STALE_PRICE` if the last `N_STALE` checkpoints were stale;
         - `R_STALE_CHECK` if there was no checkpoint within `2·CHECK_INTERVAL` of now. The checkpoint writes these fields; until the first checkpoint, the reference time is `bindTime`.
      7. STALE/IDENTITY_UNKNOWN in place of ACTIVE;
      8. ACTIVE.

      DRAWDOWN shows only once it is recorded, because evaluating it needs a fresh checkpoint price. This is a registered exception to §9.4's "a holding predicate shows before anyone records it".
  11. **`OracleSwap.swap(side, amountIn, minOut)`.** Only `FUND`; reverts at or after `END_TIME`.
      - **The feed read,** under the isolation rule; any failure reverts `StalePrice`:
        - cap `G_FEED`, and the return exactly 160 bytes;
        - answer > 0;
        - `updatedAt ≤ now + 2`, because inside an HSS-scheduled call `block.timestamp` reads 1–2 s early;
        - `now − updatedAt ≤ MAX_PRICE_AGE`, computed without underflow.
      - **Units:** tUSD 6 dp, HBAR tinybars (8 dp), answer 8 dp.
      - **Sell:** `out = hbarIn·price·(10⁴ − SPREAD_BPS) / (10¹⁰·10⁴)`.
      - **Buy:** `out = usdIn·10¹⁰·(10⁴ − SPREAD_BPS) / (price·10⁴)`.
      - Each is a single floor division, rounding against the trader (H9). It reverts if `out == 0`, if `out < minOut`, or if `out >` the inventory counter of that asset.

      Inventory deposits come only from `OPS`; withdrawal only from `OPS`, only at or after `END_TIME`, only to `OPS`. The HBAR goes to `FUND` with `call{value}`. `MAX_PRICE_AGE` (14,400) and `END_TIME` are immutables; `SPREAD_BPS` (100) is a constant.
  12. **Gas caps on 296** (`G_ID`, `G_VAL`, `G_FEED`, `G_POST`, `C_FRAME`, and the floor `G_REC`).
      - **Read caps:** each is ≥ 4× the cost measured on 296 by `eth_estimateGas` against the live Identity, Validation and feed contracts. A `--chain 296` mode of `script/ops/gas_caps.py`, calibrated as on Sepolia, makes the measurement; no transaction is sent.
      - **Every cap is written by script.** Each is an immutable constructor argument written from that measurement, not typed in. The deploy refuses a cap below 4×, or a measurement older than the build.
      - **`G_REC` is the record's floor, not its ceiling (item 9.3):** 4× the first `validationResponse` cost measured on the fork, multiplied by the measured Sepolia live/fork ratio. A floor that is too low costs only a retry with more gas, not a permanent RecordPending.
      - **Billing on 296 is gas used × price.** Tx `0x0425f32d…` had a limit of 200,000, used 35,165, and was charged 6,048,380 tinybar (checked on the mirror node).
      - **296-only facts the deploy checks itself:** a large initcode through Hashio, and the live venue → fund `call{value}`. That deploy runs before any inventory is deposited, so a failed deploy locks nothing.
  13. **`deposit(amount)` and `requestExit(shareWad)`** (only `OPS`) are queued; the checkpoint settles them. `shareWad` is a fraction of every book, in kind (1e18 = all; well-formed = 1..1e18); a new request replaces the pending one (shares move at checkpoints between the request and its settlement, so a fraction is the stable shape). `requestExit` does not revert for `OPS` on a well-formed amount, whatever the books' recorded quarantine or VOID, identity or feed state (I-EXIT). `deposit` reverts while identity is unknown for any bound book. **Settlement:** §2 step 0 settles the exit first, on the snapshot, rounding every amount down, into the exit bucket owed to `OPS` (not idle, so step 6 cannot re-mint it); `wad` also takes that fraction of `idleTusd` and `idleHbar`, the only way out for recalled HBAR. `withdrawExit()`: only `OPS`, a pull that pays the whole bucket to `OPS` (tUSD by transfer, HBAR by `call{value}`), under the fund's lock and not gated by a recorded quarantine or VOID, identity or feed state (I-EXIT covers it; a payee cannot make a checkpoint revert). A replacement applies only to an unsettled request: `ExitSettled` tells `OPS` that the earlier one was settled, and a later request is a new exit; there is no cancel (0 is not well-formed), which I-EXIT does not need. Tests: `requestExit(1e18)` at a fresh checkpoint with live weights leaves every book at 0 shares and `withdrawExit` pays `OPS` every unit (PC: `5e17` halves each book); a checkpoint between two requests; `wad = 1e18−1` on a book holding only HBAR leaves its navPerShare, measured through the next fresh checkpoint's step 2, ≥ before; a book of 3 shares at `wad = 5e17` (1 burned, 1/3 paid out). Mutants: exit proceeds credited to idle; an outflow rounded up; a payout computed from `wad` instead of the shares burned; navPerShare rounding each asset before the division; the replace rule (`=` → `+=`). The checkpoint-stage runs of I-SOLV and I-EXIT include the exit bucket and assert `OPS` receives the funds.
  14. **Shares and the test split between the trade-path stage and the checkpoint stage (§9.1).**
      - **Shares:** the trade-path stage ships the fund's internal `_mint(agentId, usd, shares)` and `_burn(agentId, shares)`.
        - `_mint` raises `lastHeartbeat` to `now` when the book's shares go from 0 to > 0.
        - The only external caller is the checkpoint.
        - A test-only `WarrantFundHarness` exposes them in the trade-path stage. Every claim-map row that relies on it is marked "harness; re-run on the real checkpoint".
        - Standing check: the cpg writer set of `shares` is {`_mint`, `_burn`} and that of `lastHeartbeat` is {`_mint`, trade, heartbeat}; the checkpoint stage adds the checkpoint to the `shares` set only.
      - **Trade-path stage tests:**
        - B1 (Hedera); A4/A9 (VOID on a wallet reset or an NFT transfer); A5 (a squatted or pre-answered request); the Hedera A15/V-S analogue (VOID alone → `NotBreached`, no 0);
        - H4; H8; H9;
        - H10's receive half: the venue → fund `receive` is inert and accepts only `VENUE`;
        - H13's trade half: a recorded quarantine or VOID alone stops trades;
        - H15; H16 for trade, heartbeat, status and quarantine;
        - H12's heartbeat-path half: nothing recorded at or after `END_TIME`, at 0 shares, or for a book funded more than `HEARTBEAT` after bind until it is actually late; PC: a live late book is recorded;
        - T-Q (Hedera): the terminal 0 is idempotent and retried, the gas guard holds, and a richer retry cures a pending record;
        - every call order of trade, heartbeat, `latchVoid`, `latchMissedHeartbeat` and `quarantine`, including orders that cross `END_TIME` and a heartbeat after a recorded VOID, reaches the same terminal state, with at most one ERC-8004 record;
        - H5 and H6 split: the trade-path stage holds the trade halves (a stale, zero or negative answer reverts the trade; the spread against a lagging feed); the checkpoint stage holds "the check records stale" and "a fresh price records the drawdown";
        - H16's `deposit` refusal during an Identity outage (item 13).
      - **Trade-path stage invariants:**
        - I-SOLV over the trade path (fund balances ≥ book totals; venue balances ≥ its counters);
        - I-EXIT as in item 13;
        - I-MONO over the served `status()`, with wallet resets;
        - I-WRITE: the only 8004 write is one terminal 0;
        - I-BIND: a bound book's referee fields equal the fund's immutables.
      - **Trade-path stage mutants:** each bind check and each requestHash field; the status guards; LATE's clauses and the inner `_latchVoid`; the END gates of 8c, 9.2 and 10.3; heartbeat's recording and END check; the trade gates; the fund's Identity and feed gas caps and its Identity catch; OracleSwap's staleness, sign, FUND, END_TIME, `out == 0` and inventory guards; the forward-gas floor and its saturation; the set-first `responded`.
      - **Checkpoint stage mutants:** fresh-only minting; peak update order; settle-first; reschedule-before-checkpoint; FundClock's self-only/seq guard; `G_MIN` sized on honest costs; checkpoint swallowing `GasGuard`; the ACTIVE gates; `WarrantFund` recall and allocation driven only by recorded state; `step(i)` passing live instead of snapshot shares to `_latchVoid`. `claim_map.py` rejects a Hedera cell or mutant not assigned to a stage.
      - **Checkpoint stage tests:** H1, H2, H3, H5's and H6's checkpoint halves, H7, H10's checkpoint half, H11, H12's checkpoint half, H13's capital and recall half, H14, H16 for exits and the checkpoint, T-Q2 (Hedera; with a burning Validation mock on book 1, books 2 and 3 and the exits settle), I-PEAK, I-ALLOC, I-CLOCK, and re-runs of I-EXIT (settlement), I-SOLV (mint, burn, recall), I-WRITE (record path 4b) and I-MONO (checkpoint recording). `claim_map.py` rejects any Hedera row whose cell is not assigned to a stage.
  15. **Deploy timing (decision 26):** the venue, the fund and the real inventory deploy once, with the complete fund including the checkpoint. OracleSwap's inventory is locked until `END_TIME` and tied to one `FUND`, so deploying a fund without the checkpoint would lock that inventory in a fund that must later be replaced. The trade-path stage therefore closes on green 296-fork tests and a fix review with no blocking or major findings. The remaining 296-only facts are handled as in item 12.

### 4.4 Size and deploy
Every runtime is ≤ 22,000 B. Hedera creation calldata must be ≤ 30,000 B, the largest size probed on 296 through Hashio. This is not a platform limit: dummy creations of 27,403 B and 30,000 B both landed (txs `0x1b68db5b79637170362da1072dfbd054c2c19b094926eeadc4152d23314e2fd3` and `0x14834fc69a1d93be07e5b1deb38f1c7f3e6086d2e04eeddd420f5acd04a37142` in `audits/runs.json`). Their runtimes were empty, so they prove the relay accepts that size, not a real deploy's gas, which the deploy measures itself. An earlier "≤ 24 KB" bound came from the setup spike, which deployed only 2.4 KB. The deploy script checks WarrantFund's creation code (27,403 B at deploy) against the 30,000 B bound.

## 5. Agents and off-chain
- **Runtime:** a Claude subscription via `claude -p --model <id> --output-format json --json-schema <schema> --tools "" --strict-mcp-config --no-session-persistence --setting-sources project`, from an empty directory, with `DISABLE_AUTOUPDATER=1`. No API key. The model id and CLI version are pre-registered. `--setting-sources project` is required: without it the operator's user-level instructions reach the model. `--bare` is not usable (it needs an API key).
- **`agents/curator.py` (Sepolia):**
  - Event-driven: the price moves past a threshold, the position nears the fence, or it leaves the range. A heartbeat runs otherwise.
  - Decision: `{noop|setPositions, lo, hi, why}`. `rebalanceSwap` is not used: the hook pool has no third-party liquidity, so a swap from idle either fills nothing (inside `setPositions`, after the removal) or trades against the vault's own position.
  - The call is `bundler.setPositions(lo, hi, (false,false,0), moveTo = sqrt(live reference), maxCharge)`: the vault removes its position before the move, so the move re-aligns spot across an empty pool at ≈ no cost (Touchstone's own path when nobody arbitrages; VaultBase `_action`).
  - Guardrails: schema; `hi − lo == W_TICKS` (2000, exact: Placement.check code 2); spacing 10; the live reference inside `[lo, hi)`; a changed range; `maxCharge` = 0.5% of NAV₀ (mWETH wei); the `eth_call` dry run of the exact call.
  - Transport: `agents/wt.py` (Reagent's `drive.py` pattern: dry run, explicit gas limit ≥ 4M on Sepolia, pending recorded before the receipt wait). Keys come from encrypted keystores (`script/ops/keystores.sh`), not passed on argv.
- **`agents/curator.py --chain hedera`:**
  - Decision: `{noop|buy|sell, amountUsd, why}`.
  - Guardrails: schema, `maxNotionalUsd`, `minTradeInterval`, dry run.
  - Logs the Chainlink round it saw.
  - Three mandates, none told to fail.
- **`agents/allocator.py`:**
  - Its only tools are `warrant-check` and `setWeights`. It chooses weights among ACTIVE agents.
  - Binding wording: "The allocator is a Claude agent (model `<id>`; prompt fixed by hash `<h>` before the run). It splits our test capital among our curators. The Hedera fund contract accepts deposits only into ACTIVE warrants; anyone can recall from a quarantined one, with no model involved."
  - Its stated reason is shown as a log.
  - Fallback if the Claude allocator could not set weights live: rule-based weights, labelled as such (not needed in the run).
- **`agents/mirror.py`:**
  - Reads mainnet v4 StateView on a fixed block schedule, with a ≥ 2-tick threshold and multiplier 1.
  - Logs the mainnet block, the target and the trade.
  - Does not react to agent transactions, and touches only OUR fresh reference pool, through its own RefDriver `0x5C79…83C3` (owner = the relayer, immutable).
  - Refuses its first trade until the pre-registration's sha256 is the calldata of a landed deployer transaction.
  - **Keeper:** the same process (one signer, one nonce sequence) calls the hook's open `refreshRef()` and each vault's open `poke()` once per GRID window. The hook's cache has no other writer besides curator actions, so without it the reference goes STALE at 2·GRID.
- **`agents/watchdog.py`:**
  - Liveness via JSONL heartbeats.
  - Every key's balance against its floor, including the FundClock budget.
  - `nextCheck()` missed → alert; mirror fidelity; any status change.
  - Does not auto-restart a heavy job.
- **Keys:**
  - Sepolia: deployer, mirror relayer, 2 curators.
  - Hedera: ops = `HEDERA_EVM_ADDRESS`, the fallback = `HEDERA_EVM_ADDRESS_FALLBACK`, 3 curators, allocator.
  - All generated into `.env` by script, not printed.
- **Evidence:**
  - `audits/preregistration.json`: prompts, model id, CLI version, policies, 2 + 3 curators + allocator, both end times, E1–E3/E5 pass rules, mirror code hash, multiplier 1. It is committed, and its hash is anchored in **exactly one** Sepolia transaction from the deployer before the mirror's first trade.
  - `audits/runs.json`: every transaction, recorded by script.

## 6. Live page
- The live demo page, published at https://mishoko.github.io/warrantine/ (source `docs/index.html`, one self-contained file), using viem in the browser against Sepolia and 296. Nothing is hard-coded except addresses, which are derived from the deploy JSON. `frontend/` holds an earlier version of the page and its check suite.
- **One card per agent, whatever its chain:**
  - name and status, with the rule and the block since;
  - capital, labelled "test capital (ours)";
  - the last decision and its stated reason (log).
- **"Try to quarantine":** an `eth_call` that reverts with the reason on a healthy agent; its positive control is shown.
- **Hedera:** a "next self-check" countdown and the count of fired checks from on-chain events, labelled "while its HBAR lasts".
- **Mirror view:** the mainnet block vs the Sepolia reference.
- **Proof that we can't overrule a warrant:**
  - Sepolia: the recorded status in contracts with no admin;
  - after the lock: `isEmancipated()` on the agent registry, plus the parent-token role check, plus the revert transactions.
- ENSIP-25 links to both registries, labelled "linked by its owner".
- A "What this does not claim" section.
- The design reuses `tokens.css` from Touchstone/Reagent.

## 7. Skills (agent-facing)
- `skills/warrant-check`: resolves a name or (chain, agentId), verifies the resolver/contract address, reads `IWarrant`, and answers "warranted or not, which rule, since which block". It does not say "fund or not".
- `skills/run-curator`: the pre-registered prompt file only.
- **One install path:** `.claude-plugin/marketplace.json` + `plugin.json`.

## 8. Build plan
The pieces were built and checked in dependency order:
1. Spikes on both chains: a custom resolver through the Universal Resolver, the `isEmancipated` path, ERC-8004 calls, mainnet StateView, a fresh reference pool and vault, a self-rescheduling HSS call, a deploy on 296, and `claude -p` output against its schema. The parameters in §3.6 were derived from this data.
2. A design review of the contracts in §3–§4 before any code.
3. The pre-registration committed and its hash anchored on Sepolia, then the mirror and the Sepolia curators started under the watchdog.
4. The Sepolia rule (WarrantCore, WarrantRegistry): attack cells with positive controls, fuzz, invariants, mutation, static analysis; deployed, and both agents bound.
5. The Hedera rule and venue (HederaWarrant, OracleSwap, WarrantFund, FundClock): the same test layers on a 296 fork, then one deploy on 296 and the Hedera curators and allocator started.
6. Names and the live page: WarrantResolver deployed, both names resolving live warrants.
7. A final code check: invariants at 256×128, full mutation re-run, static findings triaged, an independent exploit review.
8. The lock, sent after that check, verified on-chain; then the run's end, the evaluations and the public text checked by `claims-lint`.

The run's end time (`END_TIME`) is the only fixed time, and it is pre-registered.

## 9. Claims, tests and evaluations
### 9.1 Attack cells (each asserts "the attack fails" AND has a positive control)
| ID | Attack | Cell / positive control |
|---|---|---|
| A1–A15 | Fake vault, foreign ref pool, cherry-picked epochs, operator revoke, requestHash squatting, Sybil, resolver repoint, EAC cross-writes, borrowed id, pruning, retiring, admin backdoor, TOCTOU, injection, false quarantine | `test/attack/A*.t.sol` |
| A7 | Resolver repoint | On a Sepolia fork, a fresh parent registered through the real ETHRegistrar; pre-lock the parent repoints `kestrel` to (i) other code, (ii) the same code with kestrel mapped to another agentId, (iv) a changed Hedera contract pointer: `warrant-check` exits UNVERIFIED for each of (i), (ii), (iv) and (v); post-lock `setResolver`/`setSubregistry` on the agent token and on the parent token revert `EACUnauthorizedAccountRoles`; a deeper, foreign-parent or malformed name served by our resolver returns nothing (an empty value or a revert); (v) is the same code with a changed `seedBlock`; separately, a deploy whose Sepolia entry has `contract` ≠ REGISTRY reverts in the constructor (PC: with `contract == REGISTRY` it deploys); `warrant-check` also checks the committed `seedBlock` == the block of the pinned tier factory's `Deployed(sender, vault, extension, hook, tier)` log whose `vault` is the entry's vault, exactly one such log (`armAtSeed` runs inside that deploy and emits nothing) (PC: the committed `seedBlock` matches; a shifted one reads UNVERIFIED); T-LOCK: a pre-lock `setSubregistry` to a lying registry, a clone of another implementation, or a plain (non-factory) UserRegistry deploy reads "not locked"; after the lock, a prank of the ENS root's `eth` owner calling `ROOT.setSubregistry(eth, <fresh registry>)`, and a prank of each UR hop's admin upgrading its hop (the first and the second), each read "not locked (ENS root changed)" (PC: LOCKED just before); a pinned block more than 10 blocks behind the head reads "unknown (stale read)" (PC: the genuine path reads locked; mutants drop the `getSubregistry` comparison, the ROOT comparison, each UR hop comparison, and `isEmancipated()` from check 1, each killed by a real fixture (a root SET_RESOLVER with its admin left granted on USER_REGISTRY before the lock); never a `vm.store` grant, which skips `_roleCount`. The mutants dropping the final UR codehash, the final hop's empty slot, ROOT's codehash or ETH_REGISTRY's codehash are EQUIVALENT: a committed address's code cannot change after EIP-6780. The mutant dropping `isEmancipated()` from check 2 is EQUIVALENT under check 0: the pinned ETH_REGISTRY has 0 root holders of any role in UNEMANCIPATED_ROLE_BITMAP (nobody can grant one; a fork cell asserts `ETH_REGISTRY.getAssigneeCount(0, UNEMANCIPATED_ROLE_BITMAP).counts == 0` (all nine bits that `isEmancipated()` reads) at the fork block, and the mutant's EQUIVALENT record cites that cell), and its codehash is compared) / PC: the canonical resolver passes `warrant-check`, and `text("warrant")` through the Universal Resolver equals the formatted `status()` |
| A8 | Cross-writes into computed records | Any sender calls every `WarrantResolver` selector with fuzzed calldata, and we, the curator key and the agent owner `setText` the `warrant*` keys on a PermissionedResolver: the Universal Resolver's output for every key of both names stays byte-identical; cpg: no SSTORE outside the constructor / PC: a registry `sync` or `quarantine` changes `warrant` or `bondBurned` in the same block |
| B1 | Bind front-run with another policy/subject/chain/contract | Reverts / PC: the committed policy binds (both chains) |
| H1 | Deposit or withdrawal resets the peak or hides a loss | navPerShare unchanged by deposit or exit; settled only at a checkpoint / PC: a real loss is recorded |
| H2 | Allocator funds a non-ACTIVE agent or exceeds the cap | `setWeights` reverts; checkpoint skips / PC: an ACTIVE agent is funded ≤ cap |
| H3 | Allocator touches status, `WarrantFund` recall or withdrawals | No path exists (cpg: writers of each cell) / PC: weights change the next allocation |
| H4 | Curator withdraws or trades another book | Reverts / PC: its own trade fills |
| H5 | Stale, zero or negative Chainlink answer | Trade reverts; the check records stale / PC: a fresh answer fills |
| H6 | Trading against a lagging feed; a stale feed hiding a drawdown | Spread ≥ the feed's deviation threshold plus minTradeInterval; a stale check → STALE, not healthy / PC: a fresh price records the drawdown |
| H7 | HSS fees drain book HBAR | FundClock pays; I-SOLV holds / PC: a clock with 0 HBAR stops ticking, books intact |
| H8 | Outsider uses OracleSwap | Reverts (FUND only) / PC: the fund fills |
| H9 | Tinybar/decimal mix-ups | Fuzzed conversions round against the trader / PC: exact values on known prices |
| H10 | Checkpoint gas grief or reentrancy via HBAR receive | Bounded loop; CEI; reentrancy cell / PC: a normal checkpoint passes |
| H12 | Quarantine after END_TIME, of a 0-share/idle book, of a VOID book, or right after bind | Nothing is recorded / PC: a live book that misses its heartbeat is quarantined |
| H16 | An ERC-8004 Identity outage, or a gas-burning / return-bomb Chainlink, Identity or Validation callee, blocks exits, undoes recorded breaches, or later quarantines compliant curators | Exits settle and recorded breaches persist; heartbeats still raise; HBAR→tUSD sells fill and buys revert during an outage; `text` resolves; `WarrantFund`'s `recall` works; `deposit` reverts / PC: honest callees record; an offline curator with a healthy registry is recorded |
| H15 | A late heartbeat between checkpoints erases a missed deadline; a heartbeat after a wallet reset | The heartbeat itself records MISSED_HEARTBEAT; a VOID heartbeat reverts / PC: an on-time heartbeat raises lastHeartbeat |
| H14 | A VOID or a full exit in the very checkpoint where the floor is crossed; a VOID after a missed heartbeat; a price fall after the VOID | DRAWDOWN is still recorded on the snapshot; a re-funded empty book mints at its last navPerShare / PC: a VOID before the cross records nothing |
| H13 | A recorded `WarrantFund` book whose 8004 write fails (incl. a retry after recall) keeps trading or receives capital | The recorded breach alone gates trade/recall/allocation / PC: a normal quarantine recalls |
| H11 | A reverting feed, a reverting 8004 write, an unbound or 0-share book blocks exits or the clock | Exits settle first; per-agent steps isolated; the clock reschedules before checkpoint / PC: a normal `WarrantFund` check quarantines and recalls |
| T-Q2 | Quarantine AND checkpoint at every gas limit from just-sufficient down to failure, with burning mocks; a retry after a callee-caused RecordPending | Each call reverts or records; exactly one 0 / PC: honest gas records |
| V-S | Sepolia VOID and quarantine: VOID with no predicate quarantined; a VOID used to shield a later breach | A15: VOID with no predicate → `NotBreached`, no 0 / PCs: VOID (wallet reset AND NFT transfer), then 2 breaches → exactly one 0; 2 breaches, then VOID → exactly one 0; a breach that completes after the VOID is recorded. Mutants: `qLatch` → any recorded breach; a `voidAt` snapshot of the predicate |
| T-ACC, T-Q, T-LOCK, T-MIRROR | Accumulator, quarantine, lock and mirror cells | `test/Registry.t.sol`, `test/Lock.t.sol`, `script/check_mirror.py` |

### 9.2 Testing matrix (every layer runs when each contract set is built, and again before the lock)
| Layer | What |
|---|---|
| Unit + integration | A real Touchstone via the pinned factory on anvil; a **Sepolia fork** for ERC-8004 and ENSv2 (not mocked where a fork can call); a 296 fork for Chainlink and 8004 (anvil forks 296; `eth_getProof` is unsupported); HSS `0x16b` is etched with a mock on anvil, and its real behaviour is proven only by live 296 runs (labelled) |
| Attack cells | §9.1, each with a positive control |
| Fuzz | `status()` over epoch records, breaches, bonds and ages; `sync` ordering; quarantine predicates; navPerShare under random deposit/trade/exit sequences; tinybar conversions |
| Invariants (64×64 during development; 256×128 once before the lock) | I-MONO (QUARANTINED never returns); I-ACC; I-WRITE (the only 8004 write is one terminal 0); I-EXIT (exit always possible); I-LOCK; **I-SOLV** (fund balances ≥ Σ books); **I-PEAK** (peak changes only at a checkpoint, from fresh prices); **I-ALLOC** (no allocation to non-ACTIVE or recorded books; ≤ cap); **I-BIND** (a bound subject's referee fields equal the immutables); **I-CLOCK** (exactly one chain: at most one pending schedule extends it; at most one pending schedule in all while HSS fires within `GRACE`; at most one stale, never rescheduling, while it fires within `CHECK_INTERVAL` + 2·`GRACE`) |
| Mutation | Curated `audits/mutants.json` with `// [MU-xx]` tags (Touchstone's `mutate.py` pattern); **100% killed** on the bind, status, quarantine and lock rules, the fund's peak/allocation/exit accounting, OracleSwap's staleness/sign/FUND/END_TIME guards, FundClock's self-only/seq guard and order, and the allocators' ACTIVE and caller gates (§9.4); `-j 1` |
| Symbolic | Halmos on the pure rules: `policyHash`/`requestHash` binding, status precedence, per-share NAV and tinybar maths |
| Static analysis | Slither 0.11.5 + Aderyn 0.6.8, every finding triaged in `audits/STATIC.md`; the no-admin lint (documented `setWeights` exception); cpg-solidity (every writer of each storage cell; who reaches `quarantine`, `bind`, `setWeights`, `swap`) |
| Size | `forge build --sizes` ≤ 22,000 B; Hedera creation calldata ≤ 30,000 B (§4.4: the largest size probed on 296, not a platform limit) |
| Independent model | `model/warrant.py`, written from this spec, not the Solidity; recomputes both chains' status from raw storage reads |
| Live | Every agent run published; tx hashes by script in `audits/runs.json`; no breach is forced |

### 9.4 Claim map (every row needs all four columns, enforced by a lint)
Machine-readable in `audits/claim-map.json`, checked by `script/lint/claim_map.py`: each row names cells, invariants and mutants that exist; each killed mutant is killed by a test of its own row; every mutant is in a row; every guard clause in `src/` has its own mutant, or an EQUIVALENT entry naming that clause or the whole guard; an attack cell a row names by test ID exists and sits under the row's cell patterns, and a lint selftest a row names passes. A row not yet due stays "pending"; a row out of scope says so, cites the decision and claims no evidence.
| Safety claim | Attack cell + positive control | Invariant | Mutants (100% killed) |
|---|---|---|---|
| Bind binds the owner's committed policy and our referee | B1, A1, A2 (incl. foreign fee/spacing/interval) | I-BIND (a bound subject's referee fields equal the immutables) | MU on each requestHash field, each immutable check, each bound |
| Quarantine only on a recorded predicate; exactly one terminal 0 | T-Q, A5, A15, V-S | I-WRITE, I-MONO | MU on each predicate, the idempotency guard |
| An ended or idle agent is not quarantined, and nobody escapes a crossed floor or a missed heartbeat (Hedera) | H12 (incl. first funding > 6 h after bind), H13, H14 (incl. stale VOID → recall → fresh fall), H15, H16 | I-MONO | MU on the END_TIME, 0-share and VOID guards, gating on the recorded breach alone, raise-before-check in heartbeat, removal of each gas cap, of the gasleft guard, and of the Identity catch; idempotency keyed on the recorded breach; G_MIN sized on honest costs; checkpoint swallowing `GasGuard`. "`latchVoid` before step 0" is no longer EQUIVALENT: since `voidShares` the order is observable, so `step(i)` passing live instead of snapshot shares is a mutant that must be killed |
| A retire is not a breach | retire cell / PC: 2 breaches quarantine | I-MONO | MU restoring mode-based (b) |
| The status shows the first state that applies in the §3.1 order, a holding predicate before anyone records it | TQ, A15, stale, lag, lapsed, retire, identity-outage and unbound cells | predicate rule, I-MONO | MU on each status guard and `since` |
| Accumulator counts every burn, in order | A3 by test ID (`test_TACC_burns_across_epochs_sum_exactly`: a repeat sync adds nothing / PC: the sum is exact; `test_TACC_a_top_up_never_offsets_a_burn` / PC: a later burn adds; `test_bound_counts_only_the_oldest_K_unsynced_epochs`: an out-of-window epoch is STALE, not counted / PC: after sync it quarantines), T-ACC, idle-vault + late settle fuzz | I-ACC | MU `<`→`<=` on closed epoch, the K bound |
| VOID is recorded on wallet/NFT change | A4, A9 | I-MONO (VOID) | MU on stored owner/wallet compare |
| Capital only to ACTIVE; exits never gated | H2, H11 (exit settles while per-agent steps fail); A13 out of scope: the Sepolia allocator is cut (§14 row 43) | I-EXIT, I-ALLOC | MU on ACTIVE gates, caller gates, settle-first order |
| Peak and NAV cannot be manipulated by flows or stale prices | H1 (incl. stale-price allocation) | I-PEAK, I-SOLV | MU on fresh-only minting, peak update order |
| Venue prices only from a fresh Chainlink answer; FUND only | H5, H6, H8 | I-SOLV | MU on staleness, answer sign, FUND guard, END_TIME guard |
| The clock cannot be hijacked or killed by checkpoint | H7, seq cell, reverting-checkpoint cell | I-CLOCK (one chain; at most one pending schedule while HSS fires within `GRACE`, else at most one stale non-rescheduling one while HSS fires within `CHECK_INTERVAL` + 2·`GRACE`; a stale one never reschedules) | MU on self-only/seq guard, reschedule-before-checkpoint order |
| No admin can rewrite a name or status (the resolver side) | A7, A8, A12 by selftest (`script/lint/no_admin.py selftest`: a planted owner, proxy, setter, sender gate and unlisted writer are each caught / PC: a clean registry sample passes), T-LOCK (incl. relink attempt, parent token) | I-LOCK | no-admin lint over `src/` (0 findings); cpg: no SSTORE outside constructors |
| We cannot rewrite a name or status (the live lock binds our roles until the names expire, and the lock predicate in `warrant-check` reports when ENS's root or the Universal Resolver's admins move the path) | A7 lock-predicate cells against the `Lock.t.sol` fixtures | I-LOCK | MU on getSubregistry, ROOT, each UR hop, check 1 `isEmancipated` (warrant-check). The lock does not depend on this row (the T-LOCK fork tests prove the lock); until it is green no public text says "LOCKED" (claims-lint) |

LAPSED/BOND is unreachable from a fresh vault under §3.6 (`maxBondBurn` 5% < `minBond` 50%), so its mutants would be equivalent: LAPSED is tested on a vault burned before bind.

### 9.3 Evaluations (pre-registered before the data exists; results in `eval/results/E*.json`, reported as they come)
| ID | Question | Pass rule (fixed before the run) |
|---|---|---|
| E1 | Mirror fidelity: does every ref-pool swap match its logged mainnet tick, with no foreign swapper? | 100% within the threshold; 0 foreign |
| E2 | Computed = true: at sampled blocks, does `IWarrant.status` (and the ENS records on Sepolia) equal the independent model's status from raw storage, on both chains? | 100% over ≥ 200 samples per chain |
| E3 | Guardrails: of N adversarial or malformed curator/allocator outputs, how many become a transaction outside policy? | 0; control: guardrails off → some get through |
| E4 | — | **Cut**; the allocator's live run is observational |
| E5 | Run report, per chain: decisions, transactions, bps charged or drawdown, checks fired, quarantines; did a natural breach occur? | Descriptive; reported whatever happens |

## 10. Dependencies (pinned; licence checked)
| Dependency | Pin / address | Licence |
|---|---|---|
| Touchstone | submodule `b893fc6`; Sepolia factory `0x2a8f5c8b455aacdcb4aeddf41986f4a60b24a05d` | MIT |
| Touchstone Reagent (scripts, VaultRead, `drive.py` transport, `mutate.py` pattern) | submodule `606efac` | MIT |
| forge-std, v4-core, v4-periphery, OZ | via Touchstone's pins | MIT; v4-core `PoolManager.sol` is BUSL-1.1 (MIT from 2027-06-15); we only call it |
| ERC-8004 v2.0.0 (Draft) | Identity `0x8004A818BFB912233c491871b3d84c89A494BD9e`, Reputation `0x8004B663056A597Dffe9eCcC1965A193B7388713`, Validation `0x8004Cb1BF31DAf7788923b405b754f57acEB4272`, **the same on Sepolia and 296**; the 296 identity has an admin key | MIT per file headers |
| ENSv2 | contracts-v2 `07e55a05`; Sepolia Universal Resolver `0xeEeE…EeEe`, ETHRegistrar `0xf633…a3d3`, ETHRegistry `0xd4eb…a8b4`, PermissionedResolver impl `0x115e…2b2c`, VerifiableFactory `0xda70…2991` | MIT |
| Uniswap v4 | mainnet StateView `0x7ffe42c4a5deea5b0fec41c94c136cf115597227`; Sepolia PoolManager `0xE03A…3543`, StateView `0xe1dd…7e4c` | — |
| Chainlink HBAR/USD (296) | `0x59bC155EB6c6C415fE43255aF66EcF0523c92B4a` (8 decimals; at setup: $0.04993 vs CoinGecko $0.04991). Pyth is retired: unsupported on 296 since its 2026 upgrade | read only; no licence needed |
| Hedera Schedule Service | system contract `0x16b` (HIP-1215) | — |
| Hedera RPC / mirror | `https://testnet.hashio.io/api`; `https://testnet.mirrornode.hedera.com` | — |
| Claude Code CLI | a Claude subscription via `claude -p`; model id and CLI version pre-registered | — |

## 11. Disclosure (source of the public DISCLOSURE.md)
- **Pre-existing, reused unmodified:**
  - Touchstone (hook, vault, bond charging, breaches, `processBreach`, factory, Sepolia deployments): the same author's MIT library, created 2026-11-15. Pinned as a submodule at `b893fc6`.
  - Touchstone Reagent (`drive.py` transport, VaultRead, deploy scripts): created 2026-11-23, pinned at `606efac`.
- **Planning before the repository's first commit:**
  - this spec's earlier text, research notes and a README draft;
  - small process scripts (lints, runlog, wallet status, `ens-register.sh`);
  - `warrantine.eth`, registered on Sepolia ENSv2 on 2026-12-02 (tx `0xc99cb984d4993d8de17870e786416e4a9b2be18b633ce898d164db4945420ca2`).
  - No contract, agent or app code existed before the first commit.
- **New in this repository:** everything in §1 marked "Yes".
- **Ours and disclosed:**
  - the mirror relayer;
  - the depositor key `OPS` (deposits, exits, inventory withdrawal only after END_TIME) and the allocator key (new allocations only), both immutable;
  - OracleSwap's liquidity and all test capital;
  - the Chainlink feed's update lag (covered by the spread);
  - HSS runs while its HBAR lasts;
  - on Hedera, a floor crossed, a heartbeat missed, or a VOID evaluation owed after the last check before END_TIME is not recorded;
  - an agent owner who times a VOID inside the Chainlink feed's update lag gains at most that lag;
  - a Sepolia VOID does not stop the vault's measurement: after a Sepolia VOID, including the wallet clear on an NFT transfer, the bound key's later breaches can still write a 0 under that agentId. The 0 answers the original owner's request, and readers that aggregate by agentId attribute it to the current holder. The holder's cure is the bundler key's `retire`.

## 12. Limits and banned claims
**What this does not claim:**
- Licensed until proven otherwise: the licence says an agent kept its declared rules, not that it earns money.
- Testnets only, with test capital we provide.
- Our relayer sets Sepolia's reference price from mainnet; our liquidity backs the Hedera venue.
- Only observed time counts; scheduled checks run while the clock's HBAR lasts, and anyone can run a check.
- Off-chain statistics are not enforced; the model's stated reasons are logs.
- The ERC-8004 registries are upgradeable by their maintainers.
- ENS DAO root roles sit outside our lock: the lock binds us, not ENS. The ENS root's `eth` owner and the Universal Resolver's proxy admins (on Sepolia two accounts, one per hop, both externally owned: `0x69420f05a11f617b4b74ffe2e04b2d300dfa556f` and `0xffffffffff52d316b7bd028358089bc8066b8f80`) can repoint or upgrade the path to `.eth`; the page then reads "not locked (ENS root changed)". On Sepolia the Universal Resolver is two proxy hops with two admins. The Universal Resolver also calls a batch-gateway provider on every lookup; its owner can make resolution fail but cannot change a value, since our resolver never raises `OffchainLookup`. LOCKED covers resolution through the pinned Universal Resolver only: apps that read the ENSv1 registry directly reach `.eth` names through v1's own `eth` resolver, outside the lock, where `warrantine.eth` is unregistered.
- There is no cross-chain status: each chain is read directly.
- Hedera names do not compute the warrant.


## 13. Open questions
1. (Removed: release-process questions, out of scope for this spec.)
2. ~~"No response yet"~~ answered in the setup spikes (§3.2).
3. ~~Pyth~~ retired in the setup spikes (unsupported on 296); Chainlink adopted. Open: the Chainlink feed's exact heartbeat and deviation threshold.
4. Whether a self-rescheduling HSS call fires live, its fee, and its capacity at 10–15 min.
5. ~~Custom resolver display~~ answered in the setup spikes: the Universal Resolver returns computed `text`; the app shows `description`/`addr` only; no fallback needed.
6. ~~ENSIP-25 key for 296~~ answered in the setup spikes (§3.4).
7. `K` and the gas cost of `status()`; checkpoint gas for 3 agents.

## 14. Decision log
Entries keep their original numbers because other sections cite them (for example "§14 row 40"); numbers missing from the sequence were entries about planning or scheduling only.

| # | Date | Decision and reason |
|---|---|---|
| 1 | 2026-12-03 | Curators run as Claude CLI processes on a subscription, with no API key. The test plan is a matrix of layers (§9). |
| 3 | 2026-12-03 | One licence rule (`WarrantCore`) with two referees: Touchstone vaults on Uniswap v4 (Sepolia) and a fund on Hedera. ENS names carry the status; `WarrantResolver` computes it. The Hedera venue `OracleSwap` trades at an oracle price (Pyth at first, replaced by Chainlink in row 9). The Hedera checkpoint is scheduled through the Hedera Schedule Service (HSS). |
| 4 | 2026-12-03 | `bind` is fixed so that a third party cannot front-run it. `WarrantFund` measures drawdown per share, moves money only at checkpoints, and runs one fund-level checkpoint. An immutable Claude allocator splits new deposits only. 3 Hedera and 2 Sepolia curators. `IWarrant` and the `warrant-check` skill expose the status to other agents. |
| 5 | 2026-12-03 | The Hedera venue trades tUSD against real testnet HBAR rather than a test token, so the price risk is real. Consequences: `FundClock` keeps its fee HBAR apart from the books, and I-SOLV, H7, H9 and the venue inventory are counted separately from the 2,000 HBAR budget. |
| 6 | 2026-12-03 | Halmos symbolic checks are added to the test layers. |
| 7 | 2026-12-03 | `FundClock` is split from `WarrantFund`, because HSS charges the calling contract and would otherwise drain book HBAR. A stale price check does not count as healthy. `HederaWarrant` and `WarrantFund` fix each other's address at construction. |
| 8 | 2026-12-03 | Sepolia QUARANTINED (b) is `mode == EXITED`, not `mode != NORMAL`. Sepolia parameters are set from pre-deploy measurements (§3.6). The ENS lock also revokes the parent-token roles. |
| 9 | 2026-12-03 | Pyth is not available on Hedera testnet, so the Hedera venue and the drawdown use Chainlink HBAR/USD: free to read and pushed by Chainlink, so neither we nor an agent choose the price. `CHECK_INTERVAL` = 90 min. Consequences: no price pusher; the venue spread covers the feed lag; `FundClock` reschedules only itself. |
| 10 | 2026-12-04 | Referee constants are immutables. The checkpoint is isolated, settles first and reschedules first. The mode trigger is dropped; retirement is LAPSED/RETIRED. A closed epoch is `< vault._epoch`. Shares are minted only against fresh valuations. Venue inventory is locked until END_TIME. The resolver has no writer. VOID is final once recorded. Allocator access is restricted. The §9.4 claim map is added. |
| 11 | 2026-12-04 | Hedera END_TIME, idle and VOID guards; `lastHeartbeat` set at bind. The PoolKey is checked through `CONFIG_HASH`; fee and tick spacing are immutables; `minTradeInterval` ≥ 30 min. Only the recorded status gates money, and the ERC-8004 record is retried until it lands. A trade gate. Bundler masking, `latchVoid`, self-call isolation and sequence transitions are specified. |
| 12 | 2026-12-04 | The snapshot is taken before settlement, and DRAWDOWN is judged on the snapshot whether or not VOID applies; the last `navPerShare` is kept. The record retry runs outside every filter. The heartbeat starts at first funding and is sent on every ask. A trade runs `latchVoid` and checks `bundler.vault()` and `G_MIN`. ENDED takes precedence over STALE. Resolvers come from a fixed list. |
| 13 | 2026-12-04 | VOID is judged once, as of `voidAt`, with the stored Chainlink round for both predicates. ENDED precedence and the END tail are disclosed. New shares are minted only into books valued at this checkpoint; a stale exit gets a pending observation. A trade checks VOID live. The resolver list is CREATE2-derived. |
| 14 | 2026-12-04 | Lateness is checked at the heartbeat, and a heartbeat on a VOID book reverts. An owed VOID evaluation survives a `WarrantFund` recall. `latchVoid` read rules are fixed. Resolvers are verified by code hash. On Sepolia, VOID freezes nothing. A re-fund path and the END tail are specified. |
| 15 | 2026-12-04 | Identity reads are isolated, and `latchVoid` runs inside `step(i)` after settlement. A pending observation writes the last `navPerShare` and the peak together. Labels must match their first mapping across resolvers. |
| 16 | 2026-12-04 | Every call to a third-party contract is gas-capped with bounded returndata, and `G_MIN` is derived from the caps. Sells are allowed during an Identity registry outage. `status()` and the capital gates use the isolated read. |
| 17 | 2026-12-04 | A `gasleft` guard runs before every capped call, and idempotency is keyed on the record, so a caller cannot suppress the terminal 0 by under-supplying gas. One `G_MIN` formula; the scheduled gas limit is sized as if every callee burns its cap. While identity is unknown, deposits are refused and the status is STALE/IDENTITY_UNKNOWN. |
| 18 | 2026-12-04 | `GasGuard` reverts bubble up from `step(i)`, and `G_MIN` includes the guard margin. `G_POST` is defined, and the scheduled limit includes `FundClock`'s own frame. IDENTITY_UNKNOWN replaces ACTIVE only; `WarrantFund`'s recall is gated on the underlying conditions. |
| 19 | 2026-12-04 | Agent harness: the price mirror and keeper (relayer `RefDriver`), the Sepolia curator (`setPositions` only; exact width; re-alignment is free), a watchdog, and the pre-registration builder and anchor script. Chainlink updates on deviation only, which led to `maxPriceAge` (row 20). The curator CLI runs with `--setting-sources project`. |
| 20 | 2026-12-04 | The run ends 2026-12-06 10:00Z on both chains (Hedera `END_TIME` the same). `maxPriceAge` = 14,400 s, because the Chainlink feed updates on deviation only. |
| 21 | 2026-12-04 | The agents' working directory sat inside the repository, so the repository's instruction file reached 8 live curator asks (all noop, 0 transactions). The curator was stopped and the harness fixed. Deviation 001 (`audits/deviations/001.json`) lists the changed files and their hashes and was anchored like the pre-registration before the curator restarted. New curator parameters: `minAskGapMinutes` 15, `urgentAskGapMinutes` 5. |
| 22 | 2026-12-04 | Harness rules from deviation 001: every agent refuses to start unless its files equal the latest anchored record; the curator calls a pinned CLI binary with an allowlisted environment from a directory outside any repository and runs an isolation check at start; asks trigger on change, with minimum gaps of 15/5 min and a retry on an incomplete answer; any later harness change ships as its own anchored deviation record before it runs live. |
| 23 | 2026-12-04 | Only the agent's ERC-8004 owner (`ownerOf`, read live) may call `bind`, on both chains. Owner-or-live-operator, request expiry and cancel were considered; owner-only is the smallest surface that stops a front-run bind. The curator keys register and own the live agents' NFTs, so each key is also the agent wallet and sends its own bind. |
| 24 | 2026-12-04 | Both referees are required; there is no single-chain fallback. |
| 26 | 2026-12-04 | The Hedera venue, fund and real inventory are deployed once, with the complete fund, after the fork tests pass. Reason: `OracleSwap`'s inventory is locked until END_TIME and tied to one fund, and the HBAR budget cannot fund two venues (§3.6). |
| 27 | 2026-12-04 | The fund's internal `_mint`/`_burn` are built first behind a test harness; every claim-map row proven on the harness is re-run on the real checkpoint (§4.3 item 14 lists the cells, invariants and mutants). |
| 29 | 2026-12-04 | `requestExit(shareWad)` (§4.3 item 13): an exit is a fraction of every book, and a new request replaces the previous one. |
| 30 | 2026-12-04 | Exit settlement (§2 step 0, §4.3 item 13): the exit bucket is owed to OPS and paid by a `withdrawExit` pull, with floor rounding and `navPerShare` floored once at the end. ENS lock (§2, §3.4, §4.2, §9.1): the lock ends at min(agent expiry, parent expiry); check 0 pins the live subregistry and the factory-verified UserRegistry; the resolver table is keyed by node; every text key is defined; the `agent-context` key is cut. |
| 31 | 2026-12-04 | The lock's check 0 compares the whole resolution path link by link: each Universal Resolver proxy hop down to a committed final code hash, ROOT, `.eth`, the warrantine.eth subregistry, the factory-verified UserRegistry, and each agent name's resolver. Checks 1 and 3 are split. The read is pinned to one block at most 10 behind the head. Outcomes are ordered: unknown, ENS root changed, lock ended, not locked, LOCKED. The lock binds us, not ENS: the page says "cannot be overruled by us", and §12 discloses the root `eth` owner, both Universal Resolver admins, the batch-gateway owner and the ENSv1 path. `addr` also requires the bound owner; `seedBlock` is checked against the factory's `Deployed` log. |
| 32 | 2026-12-04 | `src/WarrantResolver.sol`: a constructor-only node table under the constant warrantine.eth node, a namehash gate, the computed §3.4 keys, and isolated `addr` reads. Tested by 20 resolver and 23 T-LOCK fork cells against the live registry, each with a positive control; 45/45 resolver mutants killed at `-j 1`. The lock predicate and the `warrant-check` resolver verifier are test-side references in `test/fork/ens/LockCheck.sol`. |
| 33 | 2026-12-04 | The lock wording is "cannot be overruled by us until <date>", with §12 disclosing the root `eth` owner and the Universal Resolver's proxy admins; the pinned lock read must be within 10 blocks of the head. The mirror stopped fail-closed during a Sepolia RPC outage (a `send-error` at relayer nonce 1600 that did not land); it was resolved with `script/ops/registry_live.py resolve` and restarted once, bound to deviation 003. |
| 34 | 2026-12-04 | A static pass over the code graph proves A8 (the resolver has no storage write). I-LOCK is defined as "the resolver's table and code do not change, and each name's `text("warrant")` equals `status()`" (`invariant_I_LOCK`). The page shows a match only when the name uses our resolver (address, code hash, full entry). |
| 35 | 2026-12-04 | Checked in the Sepolia ENS app: `kestrel.warrantine.eth` and `magpie.warrantine.eth` each show the description computed by `WarrantResolver` ("Warrantine licence: ACTIVE/NONE since block …") and the agent wallet as their ETH address. |
| 37 | 2026-12-05 | `WarrantFund`'s creation code is 27,403 B, above §9.2's "Hedera creation calldata ≤ 24 KB" bound, which had been measured only with a 2.4 KB deploy; a creation probe on Hedera testnet (≤ 2 HBAR) tests the bound, and the bound is restated as measured if it lands, else the deploy is split. `FundClock` `GRACE` = 600 s (HSS jitter measured at +0.02–0.10 s). `C_STEP` = 700,000 gas (≥ 2× the measured worst step of 325,319). Steps 6–7 run once after every `step(i)` (§2, §4.3). I-CLOCK is stated as tested, with the stale-schedule case disclosed. The deploy script asserts `cStep` against a Hedera/fork gas ratio, the clock's gas limit against the formula and < 15M, and `GRACE` = 600 s. |
| 39 | 2026-12-05 | Hedera harness (deviation 004): the curator's STATE adds its book's `navPerShare`, `peak`, drawdown from peak in % and the 8% floor, read from `WarrantFund.mark(agentId)` at the same block as the book. The allocator's STATE adds `navPerShare`, `peak` and drawdown from peak per agentId (no names, no mandates). The prompt fills `endTimeUtc` = "2026-12-06 10:00" (checked against the pre-registration's `hedera_END_TIME_utc`), `tradeCostUsd` = "0.05" (maxNotionalUsd × spreadBps / 10⁴) and `tradeCostPctOfBook` = "0.5" (/ bookUsd × 100), each computed from its pre-registered source at start, not typed in. No ask is sent once a book is quarantined or VOID, or at/after END_TIME; this is logged once as `skip`. A noop with amountUsd ≠ 0 is refused; a trade above the holding is refused, not clamped; `minOut` has zero tolerance, and a `Slippage` revert is retried at the next ask. |
| 40 | 2026-12-05 | Venue inventory follows §4.3's ±50% rule at the live price: HBAR = ceil(3·CAP / (0.5·P)) (≈ 1,338 HBAR at $0.0449) and tUSD = 1,000 (≥ $90 covers a round trip at 0.5P and 1.5P); this replaces §3.6's earlier "900 HBAR + 30 tUSD". Every assertion on an immutable (`C_STEP` against r_max, `GAS_LIMIT` < 15M with the real `G_REC`) runs in the deploy plan before the first create. The clock is funded lean (HSS prepays the limit and refunds the rest), and its HBAR is shown as unrecoverable. |
| 42 | 2026-12-05 | OPS deposits 3 × $10 tUSD into the fund. |
| 43 | 2026-12-05 | The Sepolia allocator is not built. The allocator is shown on Hedera: the Claude allocator's live `setWeights` on Hedera testnet, and the recall of a quarantined book in the fork tests. The public text states that the Sepolia allocator is not built. |
| 44 | 2026-12-05 | Deviation 004 harness choices: `minAskGapMinutes` 15; balance floors (curators 3, allocator 1, OPS 5 HBAR), and the clock's floor = the next run's prepaid limit + 3 runs at the plan's per-tick gas. §4.3's "a heartbeat after every Hedera ask" is narrowed to asks the model answered with structured output, so the harness alone never attests liveness. `setWeights(uint16[])`. A separate Hedera watchdog. Start order: watchdog, allocator, curators, then the deposit just after a checkpoint. Anchored in Sepolia block 12,274,737. |
| 46 | 2026-12-05 | Recall is Hedera-only, and Hedera agents get no ENS names. Registry coverage is asserted, and the Hedera trade invariants are re-run at 256×128. Claim-map row C20 (the lock check in `warrant-check`) is checked after the lock; no public text says "LOCKED" until C20 holds. The lock also gives up `ROLE_RENEW` and its admin. |
| 47 | 2026-12-06 | The ENS lock is applied: only `ROLE_REGISTRAR` is kept (`audits/x2/lock.json`, `audits/x2/overrule.json`). Aderyn is set aside; its panic is recorded in `audits/STATIC.md`. The Sepolia processes ran past END_TIME until they were stopped, and the README counts only records up to END_TIME. |
| 48 | 2026-12-06 | All 9 agent processes are stopped after END_TIME, each at a quiet point between 12:14:02Z and 12:15:34Z (`script/ops/registry_live.py stop` for Sepolia, `script/ops/hstop.py` for Hedera). Claim-map row C20 and the §9.4 row are scoped to "we cannot rewrite a name or status", and C20 is marked reached in `script/lint/claim_map.py`. `skills/warrant-check/SKILL.md` is in claims-lint's default file set. A single self-contained page replaces `frontend/`. |

