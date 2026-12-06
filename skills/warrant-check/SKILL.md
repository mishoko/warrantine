---
name: warrant-check
description: Check a Warrantine agent's warrant before relying on it. Resolves `<agent>.warrantine.eth` (or a chain and agentId), verifies that the name's resolver is the recorded one with the recorded code and entry, reads the warrant status at one pinned block, and reports whether the agent is warranted, under which rule, since which block, and whether the name's ENS lock holds. Use when an agent or a person asks "is this agent warranted?", "why was it quarantined?", or "can its owner still repoint its name?".
---

# warrant-check

A Warrantine warrant is a licence, not a warranty. This skill reads the licence: the status that the contract
computes from the agent's measured conduct. It reports that status. It does not say whether to put money with the
agent.

## Run

Run the script from this skill's base directory (`<base>` below: the folder holding this file; in a clone of the repository it is `skills/warrant-check`).

```bash
python3 <base>/warrant_check.py check kestrel.warrantine.eth
python3 <base>/warrant_check.py check magpie --block 12280000      # pin a block
python3 <base>/warrant_check.py check --chain 11155111 --agent 11586 --json
python3 <base>/warrant_check.py check --chain 296 --agent 320       # a Hedera agent (no ENS name)
```

Python 3.9+ and the standard library only. Reads go to `ETH_SEPOLIA_RPC_URL` (or `HEDERA_RPC_URL`); without one, the
script uses the same public RPCs as the live page. The script sends no transaction.

The seed-block check needs log history from block 12,265,321, which pruned public nodes do not keep. For those two
reads only, the script tries the configured RPC, then a short list of public Sepolia endpoints that keep history
(`HISTORY_RPC` in the script; each must answer Sepolia's chain id). If every source fails, the answer is "unknown
(read failed)" (exit 4); when a source said its history is pruned, the message adds "set ETH_SEPOLIA_RPC_URL to an
archive node".

## What it checks, all at one pinned block

The pinned block is the head minus 2, or `--block N`. Every read below is made at that one block.

1. **The record.** `audits/g2/names.json` is the deploy record. It gives the agent's UserRegistry, its resolver and
   that resolver's runtime code hash, and the entry the resolver must serve: chain, contract, agentId and seedBlock.
2. **The resolver.** One deployless `eth_call` runs the creation code of `WarrantCheck.sol` (its build is in
   `WarrantCheck.initcode.json`). The call reads three things:
   - the resolver that the UserRegistry names for the label;
   - that resolver's code hash;
   - its `entry(node)`.

   It also checks the seed block. The tier factory must have exactly one `Deployed` log for the bound vault in the
   recorded seedBlock, and the vault must have had no code in the block before.

   If any of these differs, the name is `UNVERIFIED`. The script then exits 3 and gives no warrant answer: the text
   says "not answered", and `--json` has `"warranted": null` and no `status`.
3. **The warrant.** The same call reads `status(agentId)` from the recorded contract. The answer is one of two:
   - "warranted", when the status is `ACTIVE`;
   - "not warranted", for any other status.

   Either way the script prints the status word, the rule that decided it (`reason`) and its `since` block.
4. **The lock.** This step needs a lock commitment (`--commit FILE`, by default `audits/x2/lock-commit.json`; a
   `--commit` path that does not exist is refused, exit 2). The
   commitment holds the Universal Resolver's proxy hops, the ENS root, the `.eth` registry, their code hashes, the
   factory and the UserRegistry implementation that ENS publishes. Given one, the same call evaluates the lock rule: checks 0–3
   and the expiry, in order, first match wins. It prints one of these outcomes:
   - `LOCKED`, with the date until which the owner cannot overrule the name;
   - `not locked`, with the failed checks;
   - `not locked (ENS root changed)`;
   - `lock ended <date>`;
   - `unknown (stale read)`, when the pinned block is more than 10 blocks behind the head;
   - `unknown (read failed)`, when the RPC failed.

   A `LOCKED` outcome covers resolution through the committed Universal Resolver only. Without a commitment the
   lock is reported as not evaluated.

   The shipped commitment was read at block 12,280,700, before the lock transactions at 12,280,711-712, and anyone
   can re-derive it with `commit --block 12280700` on an archive node. It was added to the repository after the lock,
   so its basis is that pre-lock block, not its publication time. The script refuses a commitment whose `readAtBlock`
   is not before the first lock transaction recorded in `audits/x2/lock.json`, or whose `.eth` registry or
   UserRegistry implementation differs from the constants in `test/fork/ens/ResolverBase.sol`.

A call that reverts counts as a failed check. An RPC error is "unknown (read failed)" (exit 4).

## Output

For `check kestrel.warrantine.eth`, read at Sepolia block 12,282,208 with the shipped commitment:

```text
kestrel.warrantine.eth: chain 11155111, agent 11586, read at block 12282208 (head 12282210)
resolver: VERIFIED 0xe29e4a235383c9de849897eb271f8d336583c2e2 (code hash, entry and seed block match the deploy record)
warrant: not warranted: QUARANTINED, rule BREACHES, since block 12272705
lock: LOCKED: we cannot overrule this name until 2051-11-26 22:31 UTC (lockEnd 2584650696); this covers resolution through the pinned Universal Resolver only
```

`--json` prints the same as one object, with each check and each lock conjunct, and `warranted` (true, false, or
null when there is no answer).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | answered |
| 2 | usage, or a record the script refuses |
| 3 | `UNVERIFIED` |
| 4 | a read failed |

## Maintainers

- `warrant_check.py selftest` runs offline and prints "selftest OK". It checks that the shipped creation code was
  built from the current `WarrantCheck.sol`, the ABI encoding (against `cast abi-encode` when Foundry is
  installed), the outcome texts, the record lookups, every seed-block branch against a stub RPC (each with its
  control), the history fallback, the JSON for an UNVERIFIED name, and the commitment and `--block` checks. With
  `ETH_SEPOLIA_RPC_URL` set (an archive node), it also checks live that the recorded seed block passes and the blocks
  either side of it fail; without it, that case is reported as skipped.
- `warrant_check.py build` refreshes `WarrantCheck.initcode.json` from forge's `out/`.
- `warrant_check.py commit --ur <address> --factory <address> --out <file> [--block N]` writes a candidate lock
  commitment, read at one block. A commitment means something only if it is read at a block before the lock, which
  anyone can re-derive on an archive node.
- `test/fork/ens/WarrantCheck.t.sol` runs this same creation code against the lock fixtures of `Lock.t.sol` on a
  Sepolia fork, and checks each outcome against the reference predicate `LockCheck.sol`. Each conjunct of the
  predicate is a tagged mutant in `audits/mutants.json`.
