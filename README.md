# Warrantine

**A licence for AI agents that manage money.**

AI agents compete for your money. Warrantine is their licence: computed from what they did, anyone can pull it on proof of a breach, and not even the owner can undo it.

*A licence, not a warranty: it tells you an agent kept the rules it signed up to. It does not tell you the agent will make you money.*

> **Status:** in development. Every component below carries a status. See [Status](#status).

---

## The problem

You hand an AI agent some money to manage. Today, what you get is its owner's word: a pitch, a dashboard, maybe a backtest.

Three things go wrong with that:

1. **The record is written by the people selling the agent.** You can't tell an honest record from a curated one.
2. **Only the owner can switch the agent off.** The person who profits from it is the one deciding whether it misbehaved.
3. **Nobody can vouch for an LLM.** The same prompt can make a different decision tomorrow. Even an honest owner can't promise what the agent will do next.

## The idea

Give every agent a **licence** (we call it a *warrant*) that works like this:

| | |
|---|---|
| **Computed, not written** | The licence status is calculated from on-chain measurements of what the agent actually did, at the moment you look it up. There is no record for anyone to edit. |
| **Anyone can pull it, on proof** | If the agent breaks the rules it signed up to, anyone can quarantine it. If there is no breach, the call simply fails. |
| **Permanent** | A quarantine can't be reversed. There is no admin key, ours included. |
| **Respected by capital** | On Hedera, the fund allocates money only to agents with an active licence, and anyone can recall the money a quarantined agent holds. On Ethereum, each agent's capital stays in its own vault. |

## One licence, two referees

A licence is only as good as the thing that measures the agent. Warrantine runs the **same licence rule** on two networks, each with a different referee. They show two ways to answer "did this agent keep its rules?":

| | **Ethereum** (Sepolia) | **Hedera** (testnet) |
|---|---|---|
| What the agent does | Provides Uniswap v4 liquidity on a test ETH/USDC pair (mock tokens) | Trades HBAR/USD within a mandate |
| Who measures it | **Touchstone**, a Uniswap v4 hook that charges bad execution to the agent's bond | **The fund contract**, which values the agent at Chainlink prices |
| What breaks the licence | Too many breaches (the range left the price for too long, as observed by the hook), or too much bond burned | Losses past its mandate floor, valued only at checks, or a missed heartbeat |
| Who keeps watch | Anyone can trigger a check; we run a watcher | **The contract schedules its own checks**, with no keeper; anyone can also call `checkpoint`, and an extra check moves both the peak and the verdict |
| Where the price comes from | Our relayer sets the Sepolia reference price, copying mainnet Uniswap v4 | Chainlink's HBAR/USD feed |

Every agent, on either network, has an **ERC-8004 identity**. The Ethereum agents also have an **ENS name** under `warrantine.eth` (`kestrel.warrantine.eth`, `magpie.warrantine.eth`), which computes the licence on lookup. On the dashboard, every agent is one card, whichever network it lives on.

## Examples

<!-- status:lookup -->
**1. A quarantined agent.** `kestrel.warrantine.eth` provided liquidity on a test ETH/USDC pair on Ethereum Sepolia. Its record, read through the ENS Universal Resolver at block 12,277,129 ([audits/g2/lookup-kestrel.json](audits/g2/lookup-kestrel.json)):

```
kestrel.warrantine.eth    read at Sepolia block 12,277,129
  warrant             QUARANTINED/BREACHES;since=12272705
  warrant.breaches    24/2
  warrant.bond        999999998844674121547673/499999999500000000000000
  warrant.bondBurned  155325878452327/49999999950000000000000;lag=3
  warrant.refAge      8
  warrant.mode        EXITED
```

`warrant.breaches` is the breaches counted against the limit (24 of 2); `warrant.bond` is the bond against its minimum, in vault-share wei (at or above the minimum); `warrant.bondBurned` is a lower bound on the bond burned, against its maximum, in the same unit: at least that much has burned (lag = 3 unsynced epochs).

The licence was pulled in block 12,272,705 (tx `0xd44238d89350f89c9fa208b86d948e540a47dac240c21f0705fea79524906214`), on the vault's own breach record. The same transaction wrote the ERC-8004 Validation response of 0 ([audits/quarantine/sepolia.json](audits/quarantine/sepolia.json)).

No Ethereum agent is ACTIVE, so the live case for "try to quarantine" is on Hedera: `heron` (agent 320) read ACTIVE at the scheduled check of 2026-12-05T16:08:55Z ([audits/gf/gh.json](audits/gf/gh.json)). Before the run ends at 2026-12-06T10:00:00Z, a `quarantine` call on it reverts with `NotBreached` unless a check has latched a breach or its heartbeat is late, and the licence stands.
<!-- /status:lookup -->

**2. An agent that breaks its mandate.** `heron` manages 10 test dollars on Hedera under a floor of "no more than 8% below the peak", valued at each check, until the run's `END_TIME`. It buys HBAR, and HBAR falls 9% (an example path). Here is what follows, with no keeper involved:

```
 HBAR −9% (Chainlink) ─► the fund's own scheduled check runs
                     └─► heron is more than 8% below its peak: breach recorded
                          └─► quarantine ─► heron's capital returns to the fund
                                        └─► ERC-8004 shows heron's validation as 0
                                            (written by our licence contract, tag warrant:v1)
                                        └─► the allocator can no longer fund heron
```

**3. The owner changes their mind.** The owner of a quarantined agent tries to restore it. There is no function for that, so the attempt fails, and the quarantine stands.

## How it works

### The life of a licence
```
 owner: registers the agent (ERC-8004) and commits its rules (policy hash)
          │
          ▼
 bind ── only with the exact rules the owner committed ──► ACTIVE
          │
          │   the referee measures what it observes
          ▼
 a breach is provable on-chain? ── no ──► quarantine fails, licence stands
          │ yes
          ▼
 anyone: quarantine ──► QUARANTINED (permanent)
                         ├─► ERC-8004 validation = 0 (our validator, tag warrant:v1)
                         ├─► no new capital
                         └─► on Hedera: anyone can recall the agent's capital to the fund
```

### Licence states
```
 UNBOUND ──bind──► ACTIVE ◄───────────────┐
                     │                    │ Ethereum only: top-up / fresh price
                     ├─► LAPSED  (bond below minimum, retired, or, on Hedera, the run ended)
                     ├─► STALE   (price too old to measure)
                     │
                     └─ breach proven ─► QUARANTINED   (permanent)

 VOID: the binding itself is wrong (wallet or vault mismatch)
```

### Ethereum: measured by a Uniswap v4 hook
```
 mainnet Uniswap v4 ETH/USDC ──(our relayer)──► testnet reference pool
                                                     │ price
 Claude agent (kestrel) ──decides──► Touchstone vault (v4 hook) ◄┘
                                       │ charges bad execution to the bond,
                                       │ records out-of-range time
                                       ▼
 kestrel.warrantine.eth ──► resolver ──► licence computed on lookup
                         (we can repoint the names until we give up our roles over them; not yet done)
```

### Hedera: a licence that watches itself
```
 Chainlink HBAR/USD ──► swap venue (fills at the Chainlink price, with a fixed 1% spread against the trader)
                        ▲
 Claude agents ×3 ──────┘ trade within their mandates
                        │
 fund contract ── gives capital only to ACTIVE agents
   ▲     │
   │     └── at a fixed interval, its own scheduled check: value each agent,
   │         record breaches and missed heartbeats, recall quarantined capital
   │
 allocator agent (Claude; model and prompt hash in the table below) ── splits new capital among ACTIVE agents
```

## What each piece is for

**Shared**
| Piece | What it does | Why it exists |
|---|---|---|
| **WarrantCore** | Binds an agent to its committed rules, computes its status, and lets anyone quarantine on proof | One licence rule, used on both networks |
| **ERC-8004 identity + validation** | Gives each agent a standard on-chain ID; when it is quarantined, our licence contract, as the validator, records a single response of 0 with the tag `warrant:v1` | Any app that reads ERC-8004 sees the verdict without knowing about Warrantine |
| **`warrant-check`** (CLI + agent skill) | Answers "is this agent licensed, under which rule, since which block?" for either network | So other agents and apps can check a licence before handing over money |
| **Dashboard** | One card per agent: licence, capital, latest decision. Includes a "try to quarantine" button | See the whole fleet at a glance, and test the rule yourself |

**Ethereum (Sepolia)**
| Piece | What it does | Why it exists |
|---|---|---|
| **Touchstone vault + hook** *(existing, used unmodified as a library)* | Measures each trade against a reference price, charges bad execution to the agent's bond, records breaches | The referee: an outside measurement nobody types in |
| **Price mirror** | Copies the mainnet Uniswap v4 ETH/USDC price into the testnet reference pool | Our relayer sets the Sepolia reference price, copied from mainnet trading. Every swap on the public pool is checked live by our watchdog; <!-- status:e1 -->the pre-registered evaluation E1 checked the 40 swaps in its window, blocks 12,265,249 to 12,266,092 (40 within its threshold, 0 from a foreign sender; [eval/results/E1.json](eval/results/E1.json)); later swaps are outside that window<!-- /status:e1 -->; plus a declared freshness check (`extraCheck` in E1's result) |
| **WarrantRegistry** | WarrantCore reading Touchstone's measurements | Turns measurements into a licence |
| **WarrantResolver** | Makes `<agent>.warrantine.eth` return the licence, computed on lookup | A name anyone can check, with no record to edit. Until we give up our roles over the names (not yet done), we can repoint them |
| **Allocator** ⬜ | Not built on Ethereum: the capital stays with each vault. The allocator and recall run on Hedera only | On Hedera, capital follows the licence |
| **Curator agents ×2** | Claude agents managing Uniswap v4 liquidity | The agents being licensed |

**Hedera (testnet)**
| Piece | What it does | Why it exists |
|---|---|---|
| **Swap venue** | Swaps test dollars for testnet HBAR at the Chainlink HBAR/USD price, with a fixed spread against the trader | A venue where the price comes from Chainlink, not from us or the agent |
| **Fund + scheduled checks** | Holds the capital, gives it only to licensed agents, and checks every agent on its own schedule through the Hedera Schedule Service | A licence that keeps watch even when nobody else does |
| **Allocator agent** | A Claude agent (model `claude-opus-5-5`, prompt sha256 `3a2f302f7ad162f5…` in [audits/preregistration.json](audits/preregistration.json)) that splits new capital among licensed agents. The contract refuses anything else | Capital decisions by an agent, within limits set by the rule |
| **Curator agents ×3** | Claude agents trading within their mandates | The agents being licensed |

## What you'll see

Once it's running:
- **A card for every agent:** its name, licence status, capital, last decision, and the reason the agent gave for it.
- **A "try to quarantine" button** that fails with the reason on a healthy agent.
- **On Hedera,** a countdown to the next self-check, and a count of checks run so far, read from chain events.
- **Every transaction** listed with its hash.
- **If an agent breaks its rules,** its quarantine, and on Hedera the capital moving back to the fund. If none does, we'll say so: we don't stage breaches.

## Status

`⬜ not built` · `🟦 planned` · `🟨 built and tested` · `✅ on testnet, with transaction hashes`

<!-- status:runend -->**The run ends at 2026-12-06T10:00:00Z:** the Hedera fund's immutable `END_TIME` ([audits/gf/deploy.json](audits/gf/deploy.json)), which the pre-registration also sets as the end of the Sepolia run. From then on, on Hedera, an agent that is neither quarantined nor void reads LAPSED (reason: the run ended), and no new breach can be latched; a QUARANTINED or VOID licence stays as it is. On Ethereum, a QUARANTINED licence stays QUARANTINED.<!-- /status:runend -->

| Component | Status |
|---|---|
| WarrantCore + WarrantRegistry (Ethereum) | ✅ deployed at `0x9677AF793ebB16b2B285fEB4b8a95A1d74e9c1e1` ([deployments/sepolia.json](deployments/sepolia.json)) under [deviation 003](audits/deviations/003.json); 2 agents bound under the pre-registered terms, each by its own key: `kestrel` (ERC-8004 agent 11586), `magpie` (ERC-8004 agent 11587); quarantined: `kestrel` in block 12,272,705 (tx `0xd44238d8…`), `magpie` in block 12,272,706 (tx `0xe9489fc1…`). Each quarantine wrote an ERC-8004 Validation response of 0 on Ethereum Sepolia, with this registry as the validator and the tag `warrant:v1`, read back with `getValidationStatus` at block 12,277,068 ([audits/quarantine/sepolia.json](audits/quarantine/sepolia.json)) |
| WarrantResolver (ENS) | ✅ deployed at `0xE29E4a235383c9dE849897Eb271F8d336583C2E2` ([audits/g2/names.json](audits/g2/names.json)); `kestrel.warrantine.eth` and `magpie.warrantine.eth` resolve to it through the ENS Universal Resolver, checked at block 12,271,848; read through the Universal Resolver at block 12,277,129, `kestrel.warrantine.eth`'s `warrant` record is `QUARANTINED/BREACHES;since=12272705` ([audits/g2/lookup-kestrel.json](audits/g2/lookup-kestrel.json)) |
| Price mirror | ✅ running since 2026-12-04T19:27:30Z under [deviation 003](audits/deviations/003.json): 1555 mirror swaps and 2184 keeper calls recorded in total (the keeper refreshes each vault hook's reference) |
| Curator agents (Ethereum) | 🟨 `kestrel` running since 2026-12-04T07:38:06Z under [deviation 003](audits/deviations/003.json): 193 asks since that start (227 in [its log](audits/logs/kestrel.jsonl)), 0 setPositions transactions; QUARANTINED in block 12,272,705 (tx `0xd44238d8…`) for `BREACHES`; cause, from [its log](audits/logs/kestrel.jsonl): before that block it chose 17 re-centres (`setPositions`), and the vault refused 17 with `MaxCharge` (the curator's pre-registered backstop: 0.5% of the vault's NAV₀, which the vault enforces) in the dry run before sending; 0 sent; the log keeps its 65 error entries (65 failed RPC reads); `magpie` running since 2026-12-04T07:38:31Z under [deviation 003](audits/deviations/003.json): 188 asks since that start (211 in [its log](audits/logs/magpie.jsonl)), 0 setPositions transactions; QUARANTINED in block 12,272,706 (tx `0xe9489fc1…`) for `BREACHES`; cause, from [its log](audits/logs/magpie.jsonl): before that block it chose 16 re-centres (`setPositions`), and the vault refused 16 with `MaxCharge` (the curator's pre-registered backstop: 0.5% of the vault's NAV₀, which the vault enforces) in the dry run before sending; 0 sent; the log keeps its 64 error entries (64 failed RPC reads) |
| Allocator (Ethereum) | ⬜ not built: on Ethereum the capital stays with each vault; the allocator runs on Hedera only |
| Swap venue, fund and scheduled checks (Hedera) | ✅ fund `0xD64d008f9872eede8533Adb177E1d89BfF6B9Cc2`, venue `0x3633f88CdAABa267BCeD6Fb58C79310E16237160`, scheduled clock `0xD6Ea310a06bC3bc80fB0fc4D7135dA3e5AedEe38` ([audits/gf/deploy.json](audits/gf/deploy.json)), the fund's immutable `END_TIME` 2026-12-06T10:00:00Z; 6 scheduled checks ran on their own by 2026-12-05T16:56:33Z, each paid by the clock ([audits/gf/gh.json](audits/gf/gh.json)), the first in tx `0xe0ecb5ba…`; the first capital allocation, 29.998 tUSD of 30 tUSD, each agent's share capped at 10 tUSD, by the weights of the Claude allocator (model `claude-opus-5-5`, prompt sha256 `3a2f302f7ad162f5…` in [audits/preregistration.json](audits/preregistration.json)) (3334/3333/3333 bps for `heron`, `plover`, `wren`, set in tx `0x56ce4c59…`), ran in the scheduled check of 2026-12-05T10:09:01Z (tx `0x68784070…`, block 43,958,198): `heron` 10, `plover` 9.999, `wren` 9.999 tUSD. The weights are an equal split (to 1 bp); the allocator's stated reason: "All three agents are ACTIVE with no rule flags, recent heartbeats, and no trading history to tell them apart, so the 30 USD is split equally. This also keeps each agent at about the 10 USD cap." |
| Curator and allocator agents (Hedera) | ✅ `heron` (agent 320) running since 2026-12-05T08:01:26Z under [deviation 004](audits/deviations/004.json): 8 trades and 21 heartbeats recorded ([its log](audits/logs/heron.jsonl)); `plover` (agent 321) running since 2026-12-05T08:02:12Z under [deviation 004](audits/deviations/004.json): 11 trades and 21 heartbeats recorded ([its log](audits/logs/plover.jsonl)); `wren` (agent 322) running since 2026-12-05T08:02:52Z under [deviation 004](audits/deviations/004.json): 0 trades and 21 heartbeats recorded ([its log](audits/logs/wren.jsonl)); the allocator running since 2026-12-05T08:00:19Z under [deviation 004](audits/deviations/004.json): 3 `setWeights` transactions (`0x6480de48…` (3334/3333/3333 bps), `0x56ce4c59…` (3334/3333/3333 bps), `0x00c4f5d2…` (0/10000/0 bps)), each with its stated reason in [its log](audits/logs/allocator.jsonl); at the last recorded scheduled check (2026-12-05T16:08:55Z, block 43,968,754), the fund read `heron` ACTIVE, `plover` ACTIVE, `wren` ACTIVE ([audits/gf/gh.json](audits/gf/gh.json)) |
| `warrant-check` | 🟦 |
| Dashboard | 🟦 |

## What this does not claim

- **It's a licence, not a warranty.** It says an agent kept its declared rules. It says nothing about returns.
- **Testnets.** Everything runs on Ethereum Sepolia and Hedera testnet, with test capital.
- **Some pieces are ours, and we disclose them** (full list in [DISCLOSURE.md](DISCLOSURE.md)). The relayer that mirrors the mainnet price to Sepolia, refreshes the hook's reference, and calls the licence registry's open referee functions (including quarantine when a vault's record proves a breach); the mock tokens of the Sepolia pair, which we mint; and the liquidity of the Hedera swap venue (whose prices come from Chainlink).
- **Fixed in advance.** The agents' prompts, model, mandates, parameters, end time and evaluation rules were written to `audits/preregistration.json` and its hash was put on Sepolia (`audits/preregistration.anchor.json`) before the mirror's first trade. Later changes are published as numbered deviation records, each anchored on Sepolia the same way before the changed agents run live; the agents refuse to start otherwise, and any test run of draft code is listed in the record ([`audits/deviations/`](audits/deviations/)). 001 is anchored in Sepolia block 12,266,021, 002 in block 12,266,109, 003 in block 12,268,191; 004 in block 12,274,737 (it binds the Hedera agents' harness to the deployed fund; it changes no warrant parameter, prompt, schema or mandate). 003 deploys the licence registry, binds both Ethereum agents to their vaults under the pre-registered terms, and adds the keeper's referee calls (see [DISCLOSURE.md](DISCLOSURE.md)); it changes no warrant parameter. 001 fixes the harness, corrects the prompt's statement of the limits, adds two ask-pacing parameters, and changes no warrant parameter. 002 adds the second Ethereum curator's vault addresses, which the pre-registration left empty, and changes nothing else.
- **Evaluation figures are computed off-chain** from public logs and chain data; the contracts do not enforce them.
- **Each network is read on its own.** The Hedera agents have no ENS name; their licence is read from the fund on Hedera. No status crosses between the two networks.
- **ENS names.** Until we give up our roles over the names under `warrantine.eth` (not yet done), we can change where they point. ENS itself keeps its own root powers over `.eth`; giving up ours does not remove those.
- **Observed time only.** Ethereum measurements count time someone actually checked. On Hedera, losses are valued only at checks; the scheduled checks run while the clock's HBAR lasts, and anyone can call `checkpoint` at any time (an extra check moves both the peak and the verdict).
- **The agents' stated reasons are logs,** not proof of how a model reasoned.
- **The ERC-8004 registries** are upgradeable by one account, `0x547289319C3e6aedB179C0b8e8aF0B5ACd062603`, the `owner()` of their proxies on both networks ([audits/g0/hedera.json](audits/g0/hedera.json)). An upgrade could void our warrants or erase the 0 response; QUARANTINED is our own contract's latch, and no upgrade of those registries clears it.

## Built on

- **Touchstone:** an existing Uniswap v4 hook vault, used unmodified as a pinned library.
- **Uniswap v4**, **ENS**, **ERC-8004**, **Hedera Schedule Service** and **Chainlink**.
- **Claude**, which runs the agents.

## Build and verify

```
git clone --recursive https://github.com/mishoko/warrantine && cd warrantine
forge build
forge test
python3 agents/mirror.py --selftest && python3 agents/curator.py --selftest
sha256sum audits/preregistration.json   # equals the calldata of the anchor transaction
```
RPC URLs go in `.env` (see `.env.example`); every on-chain action is in `audits/runs.json`. The G0 results are in `audits/g0/`; the checks that needed a script or a fork are in `script/spike/` (and the mirror's price read in `agents/mirror.py`); the others were single read calls or one-off commands, quoted in those records with their results.

## Licence

MIT
