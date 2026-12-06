---
name: warrant-check
description: Check a Warrantine agent's warrant before relying on it. Resolves `<agent>.warrantine.eth` (or a chain and agentId), verifies that the name's resolver is the recorded one with the recorded code and entry, reads the warrant status at one pinned block, and reports whether the agent is warranted, under which rule, since which block, and whether the name's ENS lock holds. Use when an agent or a person asks "is this agent warranted?", "why was it quarantined?", or "can its owner still repoint its name?".
---

# warrant-check

A Warrantine warrant is a licence, not a warranty. This skill reads the licence: the status that the contract
computes from the agent's measured conduct. It reports that status. It does not say whether to put money with the
agent.

## Run

```bash
python3 skills/warrant-check/warrant_check.py check kestrel.warrantine.eth
python3 skills/warrant-check/warrant_check.py check magpie --block 12280000      # pin a block
python3 skills/warrant-check/warrant_check.py check --chain 11155111 --agent 11586 --json
python3 skills/warrant-check/warrant_check.py check --chain 296 --agent 320       # a Hedera agent (no ENS name)
```

Python 3.9+ and the standard library only. Reads go to `ETH_SEPOLIA_RPC_URL` (or `HEDERA_RPC_URL`); without one, the
script uses the same public RPCs as the live page. The script sends no transaction.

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

   If any of these differs, the name is `UNVERIFIED`. The script then exits 3 and gives no warrant answer.
3. **The warrant.** The same call reads `status(agentId)` from the recorded contract. The answer is one of two:
   - "warranted", when the status is `ACTIVE`;
   - "not warranted", for any other status.

   Either way the script prints the status word, the rule that decided it (`reason`) and its `since` block.
4. **The lock.** This step needs a lock commitment (`--commit FILE`, by default `audits/x2/lock-commit.json`). The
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

A call that reverts counts as a failed check. An RPC error is "unknown (read failed)" (exit 4).

## Output

```text
kestrel.warrantine.eth: chain 11155111, agent 11586, read at block <pinned> (head <head>)
resolver: VERIFIED 0xE29E… (code hash, entry and seed block match the deploy record)
warrant: warranted: ACTIVE, rule NONE, since block 12268134
lock: not evaluated: no lock commitment was given (--commit)
```

`--json` prints the same as one object, with each check and each lock conjunct.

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
  installed), the outcome texts and the record lookups.
- `warrant_check.py build` refreshes `WarrantCheck.initcode.json` from forge's `out/`.
- `warrant_check.py commit --ur <address> --factory <address> --out <file>` writes a candidate lock commitment, read
  at one block. A commitment means something only if it is published before the lock.
- `test/fork/ens/WarrantCheck.t.sol` runs this same creation code against the lock fixtures of `Lock.t.sol` on a
  Sepolia fork, and checks each outcome against the reference predicate `LockCheck.sol`. Each conjunct of the
  predicate is a tagged mutant in `audits/mutants.json`.
