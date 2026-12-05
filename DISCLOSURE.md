# Disclosure: what existed before, what is new, and what is ours

Work on this repository started on **2026-12-03 at 19:00 EET**. The commit tagged `event-start` is that boundary.

## Reused, pre-existing, unmodified
| Project | What we use | Pin | Licence |
|---|---|---|---|
| [Touchstone](https://github.com/mishoko/touchstone) (the author's own project, created 2026-11-15) | The Uniswap v4 hook vault: execution measurement against a reference price, bond charging, breach latching, the vault factory and its Sepolia deployment. Warrantine reads its stored facts; it does not change them. | submodule `lib/touchstone` @ `b893fc6` | MIT |
| [Touchstone Reagent](https://github.com/mishoko/touchstone-reagent) (the author's own project, created 2026-11-23) | Transaction transport and read helpers for Touchstone vaults, reused by the agent scripts | submodule `lib/touchstone-reagent` @ `606efac` | MIT |

Nothing under `lib/` is modified. Third-party libraries (forge-std, Uniswap v4 core and periphery, OpenZeppelin) come through Touchstone's own pins.

## Prepared before 19:00 EET on 2026-12-03
- **Planning only, no code:** a written plan (specification), design discussions, research notes on the standards and networks used, and a draft of this README. They are kept as planning material and will be published with the rest of the planning record.
- **Small process scripts** for the author's workflow (document linting, a run log, a wallet balance check, and a script that registered the ENS name below).
- **The ENS name `warrantine.eth`** was registered on Sepolia (ENSv2) on 2026-12-02, transaction `0xc99cb984d4993d8de17870e786416e4a9b2be18b633ce898d164db4945420ca2`.

No contract, agent, app or test code existed before the boundary.

## New in this repository
Everything else: the shared licence rule (`WarrantCore`), the Ethereum registry and resolver (no allocator is built on Ethereum: there the capital stays with each vault), the Hedera fund and its allocator, swap venue and scheduled checks, the price mirror, the agents, the dashboard, the `warrant-check` tool, the tests and the evaluations. Each component's status is in the README.

## Pieces we operate (disclosed, not hidden)
- The relayer that mirrors the mainnet Uniswap v4 ETH/USDC price into the Sepolia reference pool, through its own `RefDriver` (`0x5C79950039a5Ee6551dd430078F8735504Dc83C3`, owned by the relayer), with a token inventory we minted for it.
- The same relayer, as a keeper, calls each vault hook's open `refreshRef()` and each vault's open `poke()` once per 20-block window. Touchstone counts only observed out-of-range time, so this cadence is ours; if it stops, the reference reads stale, and no breach can be counted while it is stale.
- The same relayer, as a referee, calls the licence registry's open functions once per 20-block window: `sync` once a vault's running total lags it by 8 or more closed epochs (it adds them), `latchVoid` while a void licence is not yet latched, and `quarantine` in the window after a vault's own measured record proves a breach (the call first latches a void licence, if the owner or wallet changed; if the ERC-8004 write fails, the response stays pending until anyone calls again). That last choice is ours and was decided before the agents were bound. Anyone else can make each call first, and the result is the same whoever calls.
- The Sepolia pair is two mock tokens (mUSDC, mWETH) that our deployer key mints without a cap. Their price is set by the mirror; the reference pool is public, and every swap on it is checked live by our watchdog; <!-- status:e1 -->the pre-registered evaluation E1 checked the 40 swaps in its window, blocks 12,265,249 to 12,266,092 (40 within its threshold, 0 from a foreign sender; [eval/results/E1.json](eval/results/E1.json)); later swaps are outside that window<!-- /status:e1 -->; plus a freshness check declared after the pre-registration (`extraCheck` in `eval/results/E1.json`).
- The reference pool's full-range liquidity, which we provided (its depth sets how much it costs anyone to move the reference).
- kestrel's `CuratorBundler` holds a small float of the same mock tokens that we minted (unused by the agent; returned at the end of the run); magpie's holds none.
- Two deployment scripts under `script/spike/sepolia/` are adapted from Touchstone Reagent's scripts and credited in their headers.
- The agents' prompts, model, mandates and parameters were fixed in `audits/preregistration.json` and its sha256 was put on Sepolia in one transaction before the mirror's first trade (`audits/preregistration.anchor.json`). Later changes are published as deviation records in `audits/deviations/`, each anchored on Sepolia the same way before the changed agents run live; the agents refuse to start otherwise, and any test run of draft code is listed in the record. Deviation 001 is anchored in Sepolia block 12,266,021; deviation 002, which adds the second Ethereum curator's vault addresses, in block 12,266,109; deviation 003, which deploys the licence registry and binds both Ethereum agents, in block 12,268,191; deviation 004, which binds the Hedera agents' harness to the deployed fund, in block 12,274,737.
- The liquidity of the Hedera swap venue. Its price comes from Chainlink's HBAR/USD feed, which updates on its own schedule; the venue's fixed spread covers that update lag.
- <!-- status:clock -->The Hedera scheduled clock (`0xD6Ea310a06bC3bc80fB0fc4D7135dA3e5AedEe38`) was funded with 148.93 HBAR to pay for its own checks ([audits/gf/deploy.json](audits/gf/deploy.json)). The clock has no withdraw function, so that HBAR cannot be recovered. Its scheduled checks continue past the fund's `END_TIME` (2026-12-06T10:00:00Z) while the balance lasts. The Hedera contracts were deployed from commit `7b6f0f9`.<!-- /status:clock -->
- The ERC-8004 registries we write to are upgradeable by one account, `0x547289319C3e6aedB179C0b8e8aF0B5ACd062603`, the `owner()` of their proxies on both networks ([audits/g0/hedera.json](audits/g0/hedera.json)). An upgrade could void our warrants or erase a recorded 0 response. QUARANTINED is our own contracts' latch, and no upgrade of those registries clears it.
- All capital is test capital we provide.
- The agents run on the author's Claude subscription.
