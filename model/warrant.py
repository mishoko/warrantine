#!/usr/bin/env python3
"""Independent model of the Sepolia warrant status (spec §9.2), written from WARRANTINE-SPEC §3.1, §3.6, §4.1, §4.2
(G1 decisions 1-8) and the frozen Touchstone storage layouts, never from the Warrantine Solidity. Stdlib only.

    python3 model/warrant.py selftest
    python3 model/warrant.py check --rpc URL --registry ADDR --agent ID --vault V --hook H [--block N] [--grid 20]

`sepolia_status(s)` inputs (all raw facts; ints unless noted):
  bound            bool; the registry holds a warrant for the agent (its stored vault is non-zero).
  bind_block       registry: the bind block (sinceBlock for every unlatched state, d7).
  synced           registry: the next CLOSED epoch to add to acc (d1; starts at EPOCH_FLOOR).
  acc              registry: the bond burned summed over closed epochs [floor, synced).
  max_breaches, max_bond_burn, min_bond   registry: the bound policy (§3.3, §3.6).
  owner_at_bind, wallet_at_bind           registry: Identity ownerOf / getAgentWallet stored at bind (str or int).
  q_block, q_reason      registry: the QUARANTINE latch (block 0 = not latched; reason code 1 or 2).
  void_block, void_reason registry: the VOID latch (block 0 = not latched; reason code 5 or 6).
  K                registry constant: the most unsynced closed epochs counted (§3.6: 40).
  vault_epoch      vault slot 8 `_epoch`: the stored epoch; `_records[vault_epoch]` is the open record (§4.2 sync).
  burns            dict epoch -> `_records[epoch].bondBurned` (missing = 0) for every epoch the bound needs.
  mode             vault `_bank.mode`: 0 NORMAL, 1 BREACHED, 2 EXITED (Touchstone Ladder).
  bond_shares      vault `_bank.bondShares`: the current bond, in shares.
  breach_seq       hook `_breachSeq`: breaches latched in total.
  ref_cached_at, grid, block   hook `_refCachedAt`, the hook's GRID, and the block judged; refFresh is derived with
                   the hook's own rule `block < refCachedAt + 2*GRID` (TouchstoneHook.obs()).
  id_owner, id_wallet   live Identity reads at `block`; None = a failed read (revert / short or dirty return).
Returns (status, reason, since_block) with the spec's words.

Spec ambiguities (each reading chosen here is marked "model:")
 1. VOID before its latch. §3.1 says `latchVoid` writes the VOID latch "since status() is a view" and that status()
    uses the isolated Identity read, but nowhere says whether status() SHOWS VOID when a successful live read differs
    from the stored owner/wallet and nobody has called latchVoid yet (d4 gives an unlatched display for QUARANTINED
    only; there is no UNLATCHED_VOID reason). model: shows VOID/VOID_OWNER or VOID/VOID_WALLET, since = bind block.
 2. VOID reason when both owner and wallet changed, and a partial outage (one read fails, the other succeeds and
    differs). model: VOID_OWNER before VOID_WALLET (enum order); a successful differing read is VOID even if the
    other read failed.
 3. IDENTITY_UNKNOWN "ranks with STALE, below LAPSED/ENDED, and replaces ACTIVE only" (§3.1): ranking with STALE would
    put it above LAPSED/BOND and LAPSED/RETIRED, while "replaces ACTIVE only" (also the §3.1 VOID bullet and d6) shows
    it only where ACTIVE would be shown. model: replaces ACTIVE only; LAPSED/* wins over it.
 4. Reason order inside one status: (a) and (c) both holding unlatched; STALE_REF and STALE_LAG both holding;
    "LAPSED/BOND, LAPSED/RETIRED" listed at the same rank. model: (a) first (d5 "requires (a), or (c)"); STALE_REF
    first (listed first in §3.1 and d8); RETIRED over BOND (terminal over reversible).
 5. Which stored field IS the latch. The spec names `qLatch`/`voidLatch`; the warrant() ABI gives qBlock/qReason and
    voidBlock/voidReason. model: latched iff the block is non-zero (a reason with block 0 is ignored).
 6. "current bond" for LAPSED/BOND is not tied to a Touchstone field. model: `_bank.bondShares` (vault slot 17, low
    128 bits); `reserveBond`, the forfeit pool and the vesting buckets are not counted.
 7. lag = `vault._epoch - synced` when the stored epoch is below `synced` (e.g. an unseeded vault, `_epoch = 0`; the
    spec does not say bind refuses an unseeded vault, and d1's proof only covers seeded ones). model: lag clamped to 0
    (Solidity might instead revert on underflow).
 8. "the first min(lag, K) unsynced closed epochs" (d4). model: the OLDEST ones, epochs synced .. synced+min(lag,K)-1;
    the open record `_records[_epoch]` is added on top even when lag > K (it is then outside the window); when
    lag = 0 the open record is `_records[synced]`, counted once.
 9. Freshness wording: §3.1 says STALE when the reference is "older than 2*GRID" (read literally: age > 2*GRID),
    while d8 says `!hook.obs().refFresh`, i.e. STALE iff block >= refCachedAt + 2*GRID (age >= 2*GRID). model: the
    hook's rule, which also matches §3.6 "STALE at 40".
10. GRID has no getter on the hook and the registry ABI named for this model exposes none. model: the reader takes
    GRID = 20 from §3.6 (`--grid`) and cross-checks its derived refFresh against `hook.obs().refFresh` at that block.
11. RETIRED uses the hook's `breachSeq` (§3.1 "breachSeq < maxBreaches"), not the vault's `_bank.breaches`, and only
    mode EXITED (2); mode BREACHED (1) alone is not LAPSED. model: as written. Note that with (a) evaluated first,
    the breachSeq clause of RETIRED can never be the deciding one.
12. The block a view judges: the spec does not say which `block.number` status() sees under eth_call. model: the
    block tag N of every read, block.number = N (geth/anvil semantics); a client that runs eth_call at N+1 differs at
    the STALE_REF boundary.
13. Identity read failure: d6 says gas-capped, exactly 32-byte clean-address returns. model: a JSON-RPC error, a
    return that is not exactly 32 bytes, or non-zero upper 12 bytes = None. The on-chain gas cap G_ID (43,000) cannot
    be reproduced by eth_call, so a callee that runs out of gas only under the cap would differ.
14. sinceBlock for a latched VOID is `voidBlock`; §3.1 says Sepolia `latchVoid` "stores voidAt only", yet the ABI
    also carries `voidReason`. model: VOID reason = the stored voidReason; since = voidBlock.
15. Sums: EpochRecord fields saturate at their width, but the spec does not say whether acc and the lower bound
    saturate. model: exact (unbounded) integer sums.
"""
import argparse
import json
import os
import sys
import urllib.request
from typing import Any

STATUS = ("UNBOUND", "ACTIVE", "LAPSED", "STALE", "QUARANTINED", "VOID")
REASON = ("NONE", "BREACHES", "BOND_BURN", "UNLATCHED_BREACHES", "UNLATCHED_BOND_BURN", "VOID_OWNER", "VOID_WALLET",
          "STALE_REF", "STALE_LAG", "IDENTITY_UNKNOWN", "BOND", "RETIRED")
EXITED = 2  # Touchstone Ladder: 0 NORMAL, 1 BREACHED, 2 EXITED
IDENTITY = "0x8004A818BFB912233c491871b3d84c89A494BD9e"


# ------------------------------------------------------------------ the pure rule

def _addr(x):
    if x is None:
        return None
    return int(x, 16) if isinstance(x, str) else int(x)


def _rname(code):
    return code if isinstance(code, str) else REASON[code]


def bond_bound(s):
    """d4's LOWER BOUND: acc + the first min(lag, K) unsynced closed epochs + the open record. Returns (bound, lag)."""
    lag = max(0, s["vault_epoch"] - s["synced"])  # ambiguity 7
    burns = s["burns"]
    window = range(s["synced"], s["synced"] + min(lag, s["K"]))  # ambiguity 8
    return s["acc"] + sum(burns.get(e, 0) for e in window) + burns.get(s["vault_epoch"], 0), lag


def sepolia_status(s):
    if not s["bound"]:
        return ("UNBOUND", "NONE", 0)  # §3.1 UNBOUND: never bound
    bind = s["bind_block"]
    # QUARANTINED (top of §3.1 precedence): the latch never clears (I-MONO), whatever the other inputs
    if s["q_block"]:
        return ("QUARANTINED", _rname(s["q_reason"]), s["q_block"])  # d7: since = the latch block
    # d4: before the latch, (a) always evaluated, then (c) on the lower bound; reason UNLATCHED_*, since = bind (d7)
    if s["breach_seq"] >= s["max_breaches"]:
        return ("QUARANTINED", "UNLATCHED_BREACHES", bind)
    lb, lag = bond_bound(s)
    if lb >= s["max_bond_burn"]:
        return ("QUARANTINED", "UNLATCHED_BOND_BURN", bind)
    # VOID (below QUARANTINED, d3: a VOID agent with a predicate shows QUARANTINED)
    if s["void_block"]:
        return ("VOID", _rname(s["void_reason"]), s["void_block"])
    own, wal = _addr(s["id_owner"]), _addr(s["id_wallet"])
    if own is not None and own != _addr(s["owner_at_bind"]):  # ambiguities 1, 2
        return ("VOID", "VOID_OWNER", bind)
    if wal is not None and wal != _addr(s["wallet_at_bind"]):
        return ("VOID", "VOID_WALLET", bind)
    # STALE (fails closed): the hook's refFresh rule (ambiguity 9), then lag > K with the bound short (d4, d8)
    if not s["block"] < s["ref_cached_at"] + 2 * s["grid"]:
        return ("STALE", "STALE_REF", bind)
    if lag > s["K"]:
        return ("STALE", "STALE_LAG", bind)
    # LAPSED: RETIRED = EXITED with breachSeq < maxBreaches (already true here); BOND = current bond < minBond
    if s["mode"] == EXITED and s["breach_seq"] < s["max_breaches"]:
        return ("LAPSED", "RETIRED", bind)
    if s["bond_shares"] < s["min_bond"]:
        return ("LAPSED", "BOND", bind)
    # IDENTITY_UNKNOWN replaces ACTIVE only (§3.1 r9-m3, d6; ambiguity 3)
    if own is None or wal is None:
        return ("STALE", "IDENTITY_UNKNOWN", bind)
    return ("ACTIVE", "NONE", bind)


# ------------------------------------------------------------------ keccak-256 (stdlib has only SHA3-256)

def _keccak_consts():
    rc, r = [], 1
    for _ in range(24):
        c = 0
        for j in range(7):
            if r & 1:
                c |= 1 << ((1 << j) - 1)
            r = ((r << 1) ^ 0x71) & 0xFF if r & 0x80 else (r << 1) & 0xFF
        rc.append(c)
    rot, (x, y) = [0] * 25, (1, 0)
    for t in range(24):
        rot[x + 5 * y] = ((t + 1) * (t + 2) // 2) % 64
        x, y = y, (2 * x + 3 * y) % 5
    return rc, rot


_RC, _ROT = _keccak_consts()
_M64 = (1 << 64) - 1


def _rol(v, n):
    return ((v << n) | (v >> (64 - n))) & _M64 if n else v


def keccak256(data: bytes) -> bytes:
    a = [0] * 25
    p = bytearray(data) + b"\x01" + b"\x00" * ((-len(data) - 1) % 136)
    p[-1] |= 0x80
    for off in range(0, len(p), 136):
        for i in range(17):
            a[i] ^= int.from_bytes(p[off + 8 * i: off + 8 * i + 8], "little")
        for rnd in range(24):
            c = [a[x] ^ a[x + 5] ^ a[x + 10] ^ a[x + 15] ^ a[x + 20] for x in range(5)]
            d = [c[(x - 1) % 5] ^ _rol(c[(x + 1) % 5], 1) for x in range(5)]
            a = [a[i] ^ d[i % 5] for i in range(25)]
            b = [0] * 25
            for x in range(5):
                for y in range(5):
                    b[y + 5 * ((2 * x + 3 * y) % 5)] = _rol(a[x + 5 * y], _ROT[x + 5 * y])
            a = [b[i] ^ (~b[(i % 5 + 1) % 5 + 5 * (i // 5)] & b[(i % 5 + 2) % 5 + 5 * (i // 5)]) for i in range(25)]
            a[0] ^= _RC[rnd]
    return b"".join(a[i].to_bytes(8, "little") for i in range(4))


def selector(sig):
    return "0x" + keccak256(sig.encode()).hex()[:8]


# ------------------------------------------------------------------ raw reader

class RpcError(Exception):
    pass


class RPC:
    def __init__(self, url):
        self._url, self._n = url, 0

    def __call__(self, method, params):
        self._n += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self._n, "method": method, "params": params}).encode()
        req = urllib.request.Request(self._url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.load(r)
        if "error" in out:
            raise RpcError(str(out["error"].get("message", "error"))[:200])
        return out["result"]


def _u256(n):
    return f"{n:064x}"


def _field(word, offset, size):
    """A packed field: `offset` bytes from the low end, `size` bytes wide (solc storage layout)."""
    return (word >> (8 * offset)) & ((1 << (8 * size)) - 1)


def _words(hexstr):
    h = hexstr[2:]
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def read_sepolia(rpc_url, registry, agent_id, vault, hook, block="latest", grid=20) -> tuple[dict[str, Any], dict]:
    rpc = RPC(rpc_url)
    n = int(rpc("eth_blockNumber", []), 16) if block == "latest" else int(block)
    tag = hex(n)

    def call(to, data):
        return rpc("eth_call", [{"to": to, "data": data}, tag])

    def sload(addr, slot):
        return int(rpc("eth_getStorageAt", [addr, hex(slot), tag]), 16)

    def ident(sig):  # d6: exactly 32 bytes, a clean address; a revert or anything else = None
        try:
            ret = call(IDENTITY, selector(sig) + _u256(agent_id))
        except RpcError:
            return None
        if len(ret) != 66 or int(ret, 16) >> 160:
            return None
        return int(ret, 16)

    w = _words(call(registry, selector("warrant(uint256)") + _u256(agent_id)))
    if len(w) < 16:
        raise RpcError("warrant(uint256) returned fewer than 16 words")
    (r_vault, bind_block, synced, r_hook, q_block, q_reason, max_breaches, owner, void_block, void_reason, wallet,
     max_bond_burn, min_bond, acc) = w[:14]
    K = _words(call(registry, selector("K()")))[0]
    floor = _words(call(registry, selector("EPOCH_FLOOR()")))[0]
    bound = r_vault != 0
    if bound and (r_vault != int(vault, 16) or r_hook != int(hook, 16)):
        raise RpcError("the registry's stored vault/hook differ from --vault/--hook")
    s8, s17, s19 = sload(vault, 8), sload(vault, 17), sload(vault, 19)
    vault_epoch = _field(s8, 5, 4)  # _epoch: slot 8, offset 5, uint32
    h0, h2 = sload(hook, 0), sload(hook, 2)
    burns: dict[int, int] = {}
    s: dict[str, Any] = dict(bound=bound, bind_block=bind_block, synced=synced, acc=acc, max_breaches=max_breaches,
             max_bond_burn=max_bond_burn, min_bond=min_bond, owner_at_bind=owner, wallet_at_bind=wallet,
             q_block=q_block, q_reason=q_reason, void_block=void_block, void_reason=void_reason, K=K,
             vault_epoch=vault_epoch, burns=burns, mode=_field(s19, 4, 1), bond_shares=_field(s17, 0, 16),
             breach_seq=_field(h2, 0, 4), ref_cached_at=_field(h0, 22, 5), grid=grid, block=n,
             id_owner=ident("ownerOf(uint256)"), id_wallet=ident("getAgentWallet(uint256)"))
    lag = max(0, vault_epoch - synced)
    for e in sorted(set(range(synced, synced + min(lag, K))) | {vault_epoch}):
        base = int.from_bytes(keccak256(bytes.fromhex(_u256(e) + _u256(29))), "big")  # _records: slot 29
        burns[e] = _field(sload(vault, base + 4), 0, 16)  # EpochRecord slot 4, low 128 bits: bondBurned
    obs = _words(call(hook, selector("obs()")))
    extra = dict(block=n, epoch_floor=floor, obs_ref_fresh=bool(obs[4]), obs_breach_seq=obs[11])
    return s, extra


def chain_status(rpc_url, registry, agent_id, block):
    w = _words(RPC(rpc_url)("eth_call", [{"to": registry, "data": selector("status(uint256)") + _u256(agent_id)},
                                         hex(block)]))
    return (STATUS[w[0]], REASON[w[1]], w[2])


# ------------------------------------------------------------------ selftest (hand-written from the spec text)

OWN, WAL, OTHER = "0x" + "11" * 20, "0x" + "22" * 20, "0x" + "33" * 20


def _base(**kw):
    s = dict(bound=True, bind_block=1000, synced=100, acc=0, max_breaches=2, max_bond_burn=50, min_bond=500,
             owner_at_bind=OWN, wallet_at_bind=WAL, q_block=0, q_reason=0, void_block=0, void_reason=0, K=40,
             vault_epoch=105, burns={}, mode=0, bond_shares=1000, breach_seq=0, ref_cached_at=5000, grid=20,
             block=5010, id_owner=OWN, id_wallet=WAL)
    s.update(kw)
    return s


Q, V, S, L, A = "QUARANTINED", "VOID", "STALE", "LAPSED", "ACTIVE"
VLATCH = dict(void_block=1500, void_reason=5)
VECTORS = [
    # (name, overrides, expected)  -- citation in the name's comment
    ("unbound", dict(bound=False), ("UNBOUND", "NONE", 0)),                                  # §3.1 UNBOUND
    ("active", {}, (A, "NONE", 1000)),                                                       # §3.1 ACTIVE; d7 since=bind
    # §3.1 QUARANTINED "latched ... never returns"; d4 I-MONO; d7 since = latch block: stays whatever the inputs
    ("q latched stays", dict(q_block=2000, q_reason=1, mode=2, bond_shares=0, block=99999, vault_epoch=900,
                             id_owner=None, id_wallet=OTHER, **VLATCH), (Q, "BREACHES", 2000)),
    ("q latched bond burn", dict(q_block=2000, q_reason=2), (Q, "BOND_BURN", 2000)),
    ("q latched > void latched", dict(q_block=2000, q_reason=1, **VLATCH), (Q, "BREACHES", 2000)),  # §3.1 Q > VOID
    ("(a) unlatched", dict(breach_seq=2), (Q, "UNLATCHED_BREACHES", 1000)),                   # d4 (a); d7
    ("(a) one short", dict(breach_seq=1), (A, "NONE", 1000)),                                 # §3.1 (a) control
    ("(a) beats retire", dict(breach_seq=3, mode=2), (Q, "UNLATCHED_BREACHES", 1000)),        # §3.1 (b) dropped, W-M1
    ("(c) acc", dict(acc=50), (Q, "UNLATCHED_BOND_BURN", 1000)),                              # §3.1 (c); d4
    ("(c) acc short", dict(acc=49), (A, "NONE", 1000)),                                       # §3.1 (c) control
    ("(c) open record counted", dict(acc=30, burns={105: 20}), (Q, "UNLATCHED_BOND_BURN", 1000)),  # d4 + open record
    ("(c) unsynced closed counted", dict(burns={100: 25, 104: 25}), (Q, "UNLATCHED_BOND_BURN", 1000)),  # d4 window
    ("(c) synced epoch not recounted", dict(burns={99: 100}), (A, "NONE", 1000)),             # d1 synced = next to add
    ("(a) before (c)", dict(breach_seq=2, acc=50), (Q, "UNLATCHED_BREACHES", 1000)),          # d5 order; ambiguity 4
    ("lag == K not stale", dict(vault_epoch=140), (A, "NONE", 1000)),                         # §3.1 "more than K"
    ("lag > K, bound short", dict(vault_epoch=141), (S, "STALE_LAG", 1000)),                  # d4 STALE only if short
    ("lag > K, window crosses", dict(vault_epoch=141, burns={139: 50}), (Q, "UNLATCHED_BOND_BURN", 1000)),  # d4
    ("lag > K, open record crosses", dict(vault_epoch=200, burns={200: 50}), (Q, "UNLATCHED_BOND_BURN", 1000)),
    ("lag > K, burn past window", dict(vault_epoch=141, burns={140: 50}), (S, "STALE_LAG", 1000)),  # d4 lower bound
    ("void latched owner", dict(**VLATCH), (V, "VOID_OWNER", 1500)),                          # §3.1 VOID; d7
    ("void latched wallet", dict(void_block=1500, void_reason=6), (V, "VOID_WALLET", 1500)),
    ("void live owner", dict(id_owner=OTHER), (V, "VOID_OWNER", 1000)),                       # §3.1; ambiguity 1
    ("void live wallet", dict(id_wallet=OTHER), (V, "VOID_WALLET", 1000)),
    ("void live both", dict(id_owner=OTHER, id_wallet=OTHER), (V, "VOID_OWNER", 1000)),       # ambiguity 2
    ("void, partial outage", dict(id_owner=None, id_wallet=OTHER), (V, "VOID_WALLET", 1000)),  # ambiguity 2
    ("void + (a) -> Q", dict(breach_seq=2, **VLATCH), (Q, "UNLATCHED_BREACHES", 1000)),       # d3; §3.1 Q > VOID
    ("void + (c) -> Q", dict(acc=50, **VLATCH), (Q, "UNLATCHED_BOND_BURN", 1000)),            # d3
    ("void > stale", dict(block=5040, vault_epoch=141, **VLATCH), (V, "VOID_OWNER", 1500)),   # §3.1 VOID > STALE
    ("void > lapsed", dict(mode=2, bond_shares=0, **VLATCH), (V, "VOID_OWNER", 1500)),        # §3.1 VOID > LAPSED
    ("ref fresh at 2G-1", dict(block=5039), (A, "NONE", 1000)),                               # hook refFresh rule
    ("ref stale at 2G", dict(block=5040), (S, "STALE_REF", 1000)),                            # §3.6 STALE at 40; d8
    ("stale ref before lag", dict(block=5040, vault_epoch=141), (S, "STALE_REF", 1000)),      # ambiguity 4
    ("stale > retired", dict(block=5040, mode=2), (S, "STALE_REF", 1000)),                    # §3.1 STALE > LAPSED
    ("stale lag > bond", dict(vault_epoch=141, bond_shares=0), (S, "STALE_LAG", 1000)),       # §3.1 STALE > LAPSED
    ("retired", dict(mode=2), (L, "RETIRED", 1000)),                                          # §3.1 LAPSED/RETIRED
    ("breached mode is not lapsed", dict(mode=1), (A, "NONE", 1000)),                         # §3.1 EXITED only
    ("bond below min", dict(bond_shares=499), (L, "BOND", 1000)),                             # §3.1 LAPSED/BOND
    ("bond at min", dict(bond_shares=500), (A, "NONE", 1000)),                                # §3.1 strict "<"
    ("retired over bond", dict(mode=2, bond_shares=0), (L, "RETIRED", 1000)),                 # ambiguity 4
    ("identity unknown (owner)", dict(id_owner=None), (S, "IDENTITY_UNKNOWN", 1000)),         # §3.1 r9-m3; d6
    ("identity unknown (wallet)", dict(id_wallet=None), (S, "IDENTITY_UNKNOWN", 1000)),
    ("identity unknown never VOID", dict(id_owner=None, id_wallet=None), (S, "IDENTITY_UNKNOWN", 1000)),  # §3.1
    ("IU leaves LAPSED/RETIRED", dict(id_owner=None, mode=2), (L, "RETIRED", 1000)),          # replaces ACTIVE only
    ("IU leaves LAPSED/BOND", dict(id_wallet=None, bond_shares=0), (L, "BOND", 1000)),        # ambiguity 3
    ("IU leaves STALE_REF", dict(id_owner=None, block=5040), (S, "STALE_REF", 1000)),
    ("IU leaves unlatched Q", dict(id_owner=None, breach_seq=2), (Q, "UNLATCHED_BREACHES", 1000)),  # §3.1 latches
    ("IU leaves VOID latch", dict(id_owner=None, **VLATCH), (V, "VOID_OWNER", 1500)),
]


def selftest():
    fails = []
    if keccak256(b"").hex() != "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470":
        fails.append("keccak256('')")
    if selector("transfer(address,uint256)") != "0xa9059cbb":
        fails.append("selector")
    for name, kw, want in VECTORS:
        got = sepolia_status(_base(**kw))
        if got != want:
            fails.append(f"{name}: got {got}, want {want}")
    for f in fails:
        print("FAIL", f)
    print(f"selftest: {len(VECTORS) + 2 - len(fails)}/{len(VECTORS) + 2} passed")
    return 1 if fails else 0


# ------------------------------------------------------------------ CLI

def check(a):
    url = a.rpc or os.environ.get("RPC_URL")
    if not url:
        print("no RPC: pass --rpc or set RPC_URL")
        return 2
    try:
        s, extra = read_sepolia(url, a.registry, a.agent, a.vault, a.hook, a.block, a.grid)
        model = sepolia_status(s)
        chain = chain_status(url, a.registry, a.agent, extra["block"])
    except Exception as e:  # never echo the URL: report the error class and a scrubbed message
        print(f"read failed: {type(e).__name__}: {str(e).replace(url, '<rpc>')[:200]}")
        return 2
    fresh = s["block"] < s["ref_cached_at"] + 2 * s["grid"]
    print(f"block {extra['block']}  agent {a.agent}  epoch {s['vault_epoch']}  synced {s['synced']}  acc {s['acc']}"
          f"  bound {bond_bound(s)[0]}/{s['max_bond_burn']}  breachSeq {s['breach_seq']}/{s['max_breaches']}"
          f"  mode {s['mode']}  bond {s['bond_shares']}/{s['min_bond']}  refFresh {fresh}")
    print(f"model {model}")
    print(f"chain {chain}")
    bad = model != chain
    if fresh != extra["obs_ref_fresh"] or s["breach_seq"] != extra["obs_breach_seq"]:
        print(f"raw read disagrees with hook.obs() (refFresh {extra['obs_ref_fresh']}; check --grid)")
        bad = True
    print("DIFFERENT" if bad else "MATCH")
    return 1 if bad else 0


def main(argv):
    p = argparse.ArgumentParser(prog="warrant.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("selftest")
    c = sub.add_parser("check")
    c.add_argument("--rpc", help="JSON-RPC URL (or env RPC_URL); never printed")
    c.add_argument("--registry", required=True)
    c.add_argument("--agent", required=True, type=int)
    c.add_argument("--vault", required=True)
    c.add_argument("--hook", required=True)
    c.add_argument("--block", default="latest")
    c.add_argument("--grid", type=int, default=20, help="the hook's GRID (spec §3.6: 20)")
    a = p.parse_args(argv)
    return selftest() if a.cmd == "selftest" else check(a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
