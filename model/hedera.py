#!/usr/bin/env python3
"""Independent model of the Hedera warrant status (spec §9.2), written from WARRANTINE-SPEC §3.1 and §4.3 GH1 items
8a, 8b, 8c, 9 and 10 only, never from the Warrantine Solidity (src/hedera/*.sol was not read to write it). Stdlib only.

    python3 model/hedera.py selftest
    python3 model/hedera.py check --rpc URL --warrant ADDR --fund ADDR --agent ID [--block N]

`hedera_status(s)` inputs (raw facts; ints unless noted):
  bound            bool; the warrant holds a bind for the agent (terms.bindTime != 0).
  bind_time        terms.bindTime (seconds).
  heartbeat        terms.heartbeat: the bound policy's HEARTBEAT (seconds).
  owner_at_bind, wallet_at_bind   terms.owner / terms.wallet (the Identity reads stored at bind).
  last_heartbeat   book.lastHeartbeat.
  shares           book.shares (live).
  void_at, void_shares, void_reason   the VOID latch (void_at 0 = not latched; void_shares bool; reason 5 or 6).
  q_block, q_reason                   the quarantine latch (q_block 0 = not latched).
  id_owner, id_wallet   live Identity reads at the judged block; None = a failed read ("unknown").
  now              the judged block's timestamp.
  end_time         END_TIME.
  last_check       fund.lastCheck (0 = no checkpoint yet).
  stale_run        fund.staleRun: consecutive checkpoints that saw a stale price.
  check_interval   CHECK_INTERVAL.
  n_stale          N_STALE (spec: 2).
Returns (status, reason, since) with since = qBlock for a latched quarantine and None otherwise (the spec defines
`since` only for item 10.2).

Spec ambiguities (each reading chosen here is marked "model:")
 1. "no checkpoint within 2*CHECK_INTERVAL of now" (10.6). model: STALE/R_STALE_CHECK iff now > ref + 2*CHECK_INTERVAL
    (age exactly 2*CHECK_INTERVAL is still "within").
 2. "until the first checkpoint, the reference time is bindTime" (10.6). model: ref = lastCheck if lastCheck != 0,
    else bindTime (the literal reading; a checkpoint before this book's bind would then count).
 3. "the last N_STALE checkpoints were stale" (10.6). model: staleRun >= N_STALE.
 4. Inside 10.6, R_STALE_PRICE is checked before R_STALE_CHECK (listed first).
 5. A live VOID with both the owner and the wallet changed, or a partial outage (one read fails, the other succeeds and
    differs). model: as the Sepolia model: R_VOID_OWNER before R_VOID_WALLET; a successful differing read is VOID even
    if the other read failed ("unknown identity = not VOID" read per field). Same rule for the as-if-latched VOID of 10.3.
 6. The latched VOID shows its stored voidReason (10.4).
 7. Identity read failure (§2 isolation): a JSON-RPC error, a return that is not exactly 32 bytes, or non-zero upper
    12 bytes = None. The on-chain gas cap G_ID cannot be reproduced by eth_call.
 8. The judged time: eth_call at block tag N sees block.timestamp = timestamp(N) (anvil/geth semantics).
 9. LATE (8a) on an unbound book is false; HEARTBEAT is the bound policy's heartbeat (terms.heartbeat).
10. 10.3 for a VOID-latched book uses the frozen 8a clause (voidShares, voidAt < END_TIME, voidAt > ref + HEARTBEAT),
    AND 10.3's own `now < END_TIME`.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from warrant import RPC, RpcError, selector, _u256, _words, IDENTITY  # noqa: E402  (stdlib keccak/RPC helpers only)

STATUS = ("UNBOUND", "ACTIVE", "LAPSED", "STALE", "QUARANTINED", "VOID")
REASON = ("NONE", "BREACHES", "BOND_BURN", "UNLATCHED_BREACHES", "UNLATCHED_BOND_BURN", "VOID_OWNER", "VOID_WALLET",
          "STALE_REF", "STALE_LAG", "IDENTITY_UNKNOWN", "BOND", "RETIRED",
          "DRAWDOWN", "MISSED_HEARTBEAT", "UNLATCHED_HEARTBEAT", "ENDED", "STALE_PRICE", "STALE_CHECK")
R_VOID_OWNER, R_VOID_WALLET, R_IDENTITY_UNKNOWN = 5, 6, 9
R_DRAWDOWN, R_MISSED_HEARTBEAT, R_UNLATCHED_HEARTBEAT, R_ENDED, R_STALE_PRICE, R_STALE_CHECK = 12, 13, 14, 15, 16, 17


def _addr(x):
    if x is None:
        return None
    return int(x, 16) if isinstance(x, str) else int(x)


def live_void(s):
    """The live VOID read: R_VOID_OWNER / R_VOID_WALLET if a successful read differs from bind, else None."""
    own, wal = _addr(s["id_owner"]), _addr(s["id_wallet"])
    if own is not None and own != _addr(s["owner_at_bind"]):
        return R_VOID_OWNER
    if wal is not None and wal != _addr(s["wallet_at_bind"]):
        return R_VOID_WALLET
    return None


def late(s, void_at=None, void_shares=None):
    """8a LATE. With a VOID latch (stored, or the as-if-latched one of 10.3) the frozen clause, else the live one."""
    if not s["bound"]:
        return False
    ref = max(s["last_heartbeat"], s["bind_time"])
    if void_at is None and s["void_at"]:
        void_at, void_shares = s["void_at"], s["void_shares"]
    if void_at is not None:
        return bool(void_shares) and void_at < s["end_time"] and void_at > ref + s["heartbeat"]
    return s["shares"] > 0 and s["now"] < s["end_time"] and s["now"] > ref + s["heartbeat"]


def hedera_status(s):
    now, end = s["now"], s["end_time"]
    # 10.1 UNBOUND
    if not s["bound"]:
        return ("UNBOUND", R_NONE_NAME, None)
    # 10.2 the latched quarantine
    if s["q_block"]:
        return ("QUARANTINED", REASON[s["q_reason"]], s["q_block"])
    # 10.3 the unlatched heartbeat predicate; a live unlatched VOID judged as if latched now
    if now < end:
        if s["void_at"]:
            is_late = late(s)
        elif live_void(s) is not None:
            is_late = late(s, void_at=now, void_shares=s["shares"] > 0)
        else:
            is_late = late(s)
        if is_late:
            return ("QUARANTINED", REASON[R_UNLATCHED_HEARTBEAT], None)
    # 10.4 the VOID latch, else a live VOID read
    if s["void_at"]:
        return ("VOID", REASON[s["void_reason"]], None)
    lv = live_void(s)
    if lv is not None:
        return ("VOID", REASON[lv], None)
    # 10.5 LAPSED/ENDED
    if now >= end:
        return ("LAPSED", REASON[R_ENDED], None)
    # 10.6 STALE (ambiguities 1-4)
    if s["stale_run"] >= s["n_stale"]:
        return ("STALE", REASON[R_STALE_PRICE], None)
    ref = s["last_check"] if s["last_check"] else s["bind_time"]
    if now > ref + 2 * s["check_interval"]:
        return ("STALE", REASON[R_STALE_CHECK], None)
    # 10.7 IDENTITY_UNKNOWN in place of ACTIVE
    if s["id_owner"] is None or s["id_wallet"] is None:
        return ("STALE", REASON[R_IDENTITY_UNKNOWN], None)
    # 10.8
    return ("ACTIVE", R_NONE_NAME, None)


R_NONE_NAME = "NONE"


# ------------------------------------------------------------------ reader (raw fields only; never the fund's isLate)

def read_hedera(rpc_url, warrant, fund, agent_id, block="latest"):
    rpc = RPC(rpc_url)
    n = int(rpc("eth_blockNumber", []), 16) if block == "latest" else int(block)
    tag = hex(n)

    def call(to, data):
        return rpc("eth_call", [{"to": to, "data": data}, tag])

    def ident(sig):  # ambiguity 7
        try:
            ret = call(IDENTITY, selector(sig) + _u256(agent_id))
        except RpcError:
            return None
        if len(ret) != 66 or int(ret, 16) >> 160:
            return None
        return int(ret, 16)

    def word(to, sig):
        return _words(call(to, selector(sig)))[0]

    t = _words(call(warrant, selector("terms(uint256)") + _u256(agent_id)))
    b = _words(call(fund, selector("book(uint256)") + _u256(agent_id)))
    now = int(rpc("eth_getBlockByNumber", [tag, False])["timestamp"], 16)
    s = dict(bound=t[1] != 0, bind_time=t[1], heartbeat=t[2], owner_at_bind=t[0], wallet_at_bind=t[3],
             last_heartbeat=b[1], shares=b[12], void_at=b[5], void_shares=bool(b[6]), void_reason=b[7],
             q_block=b[3], q_reason=b[4], id_owner=ident("ownerOf(uint256)"), id_wallet=ident("getAgentWallet(uint256)"),
             now=now, end_time=word(warrant, "END_TIME()"), last_check=word(fund, "lastCheck()"),
             stale_run=word(fund, "staleRun()"), check_interval=word(fund, "CHECK_INTERVAL()"), n_stale=2)
    extra = dict(block=n, n_stale_contract=word(warrant, "N_STALE()"), fund_end=word(fund, "END_TIME()"))
    return s, extra


def chain_status(rpc_url, warrant, agent_id, block):
    w = _words(RPC(rpc_url)("eth_call", [{"to": warrant, "data": selector("status(uint256)") + _u256(agent_id)},
                                         hex(block)]))
    return (STATUS[w[0]], REASON[w[1]], w[2])


def same(model, chain):
    """(status, reason) must agree; since only where the spec defines it (10.2: qBlock)."""
    return model[:2] == chain[:2] and (model[2] is None or model[2] == chain[2])


# ------------------------------------------------------------------ selftest (hand-written from the spec text)

OWN, WAL, OTHER = "0x" + "11" * 20, "0x" + "22" * 20, "0x" + "33" * 20
H = 6 * 3600
CI = 5400


def _base(**kw):
    s = dict(bound=True, bind_time=1000, heartbeat=H, owner_at_bind=OWN, wallet_at_bind=WAL, last_heartbeat=1000,
             shares=10, void_at=0, void_shares=False, void_reason=0, q_block=0, q_reason=0, id_owner=OWN, id_wallet=WAL,
             now=2000, end_time=1000 + 60 * 3600, last_check=0, stale_run=0, check_interval=CI, n_stale=2)
    s.update(kw)
    return s


LATE_NOW = 1000 + H + 1
END = 1000 + 60 * 3600
VECTORS = [
    ("unbound", dict(bound=False, bind_time=0), ("UNBOUND", "NONE", None)),                               # 10.1
    ("active", {}, ("ACTIVE", "NONE", None)),                                                             # 10.8
    ("latched MH", dict(q_block=77, q_reason=13, now=END + 5), ("QUARANTINED", "MISSED_HEARTBEAT", 77)),  # 10.2, I-MONO
    ("latched drawdown", dict(q_block=9, q_reason=12, void_at=1500, void_reason=5), ("QUARANTINED", "DRAWDOWN", 9)),
    ("late unlatched", dict(now=LATE_NOW), ("QUARANTINED", "UNLATCHED_HEARTBEAT", None)),                  # 10.3, 8a
    ("late boundary is strict", dict(now=1000 + H, last_check=1000 + H - 10), ("ACTIVE", "NONE", None)),  # 8a '>'
    ("late, zero shares", dict(now=LATE_NOW, shares=0), ("STALE", "STALE_CHECK", None)),                  # 8a shares>0
    ("late ref is max(lastHeartbeat, bindTime)", dict(now=LATE_NOW, last_heartbeat=0), ("QUARANTINED", "UNLATCHED_HEARTBEAT", None)),
    ("late after a heartbeat is not late", dict(now=LATE_NOW, last_heartbeat=LATE_NOW - 10, last_check=LATE_NOW - 10), ("ACTIVE", "NONE", None)),
    ("late at END -> ENDED", dict(now=END), ("LAPSED", "ENDED", None)),                                    # 10.3/10.5 tail
    ("VOID latched, not late", dict(void_at=1500, void_shares=True, void_reason=6, id_wallet=0), ("VOID", "VOID_WALLET", None)),
    ("VOID latched early, later past HEARTBEAT", dict(void_at=1500, void_shares=True, void_reason=6, now=LATE_NOW + 99), ("VOID", "VOID_WALLET", None)),  # frozen
    ("VOID latched late", dict(void_at=LATE_NOW, void_shares=True, void_reason=5, now=LATE_NOW + 5), ("QUARANTINED", "UNLATCHED_HEARTBEAT", None)),
    ("VOID latched late, no shares at latch", dict(void_at=LATE_NOW, void_shares=False, void_reason=5, now=LATE_NOW + 5), ("VOID", "VOID_OWNER", None)),
    ("VOID latched late, at END", dict(void_at=LATE_NOW, void_shares=True, void_reason=5, now=END), ("VOID", "VOID_OWNER", None)),  # VOID > ENDED
    ("live VOID wallet", dict(id_wallet=0), ("VOID", "VOID_WALLET", None)),                                # 10.4
    ("live VOID owner first", dict(id_owner=OTHER, id_wallet=OTHER), ("VOID", "VOID_OWNER", None)),        # ambiguity 5
    ("live VOID late", dict(id_wallet=0, now=LATE_NOW), ("QUARANTINED", "UNLATCHED_HEARTBEAT", None)),     # 10.3 as-if-latched
    ("live VOID at END", dict(id_wallet=0, now=END + 1), ("VOID", "VOID_WALLET", None)),                   # VOID > ENDED
    ("unknown is not VOID", dict(id_owner=None, id_wallet=None), ("STALE", "IDENTITY_UNKNOWN", None)),      # 10.7
    ("unknown, late", dict(id_owner=None, now=LATE_NOW), ("QUARANTINED", "UNLATCHED_HEARTBEAT", None)),
    ("unknown at END", dict(id_wallet=None, now=END), ("LAPSED", "ENDED", None)),                          # LAPSED/ENDED > IU
    ("unknown, stale check", dict(id_wallet=None, now=1000 + 2 * CI + 1), ("STALE", "STALE_CHECK", None)),
    ("ENDED", dict(now=END, shares=0), ("LAPSED", "ENDED", None)),                                         # 10.5
    ("stale price", dict(stale_run=2, last_check=1900), ("STALE", "STALE_PRICE", None)),                   # 10.6
    ("stale run 1 is not stale", dict(stale_run=1, last_check=1900), ("ACTIVE", "NONE", None)),
    ("stale price over stale check", dict(stale_run=2, now=1000 + 2 * CI + 1), ("STALE", "STALE_PRICE", None)),
    ("stale check from bind", dict(now=1000 + 2 * CI + 1), ("STALE", "STALE_CHECK", None)),
    ("stale check boundary", dict(now=1000 + 2 * CI), ("ACTIVE", "NONE", None)),                           # ambiguity 1
    ("stale check from lastCheck", dict(now=1000 + 2 * CI + 1, last_check=1000 + CI), ("ACTIVE", "NONE", None)),
]


def selftest():
    fails = []
    for name, kw, want in VECTORS:
        got = hedera_status(_base(**kw))
        if got != want:
            fails.append(f"{name}: got {got}, want {want}")
    for f in fails:
        print("FAIL", f)
    print(f"selftest: {len(VECTORS) - len(fails)}/{len(VECTORS)} passed")
    return 1 if fails else 0


def check(a):
    url = a.rpc or os.environ.get("RPC_URL")
    if not url:
        print("no RPC: pass --rpc or set RPC_URL")
        return 2
    try:
        s, extra = read_hedera(url, a.warrant, a.fund, a.agent, a.block)
        model = hedera_status(s)
        chain = chain_status(url, a.warrant, a.agent, extra["block"])
    except Exception as e:  # never echo the URL
        print(f"read failed: {type(e).__name__}: {str(e).replace(url, '<rpc>')[:200]}")
        return 2
    print(f"block {extra['block']}  agent {a.agent}  now {s['now']}  bindTime {s['bind_time']}  lastHeartbeat "
          f"{s['last_heartbeat']}  shares {s['shares']}  q {s['q_block']}/{s['q_reason']}  void {s['void_at']}/"
          f"{s['void_shares']}/{s['void_reason']}  id {s['id_owner'] is not None}/{s['id_wallet'] is not None}  "
          f"lastCheck {s['last_check']}  staleRun {s['stale_run']}  END {s['end_time']}")
    print(f"model {model}")
    print(f"chain {chain}")
    bad = not same(model, chain)
    if extra["n_stale_contract"] != s["n_stale"] or extra["fund_end"] != s["end_time"]:
        print(f"constants disagree with the spec: N_STALE {extra['n_stale_contract']}, fund END {extra['fund_end']}")
        bad = True
    print("DIFFERENT" if bad else "MATCH")
    return 1 if bad else 0


def main(argv):
    p = argparse.ArgumentParser(prog="hedera.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("selftest")
    c = sub.add_parser("check")
    c.add_argument("--rpc", help="JSON-RPC URL (or env RPC_URL); never printed")
    c.add_argument("--warrant", required=True)
    c.add_argument("--fund", required=True)
    c.add_argument("--agent", required=True, type=int)
    c.add_argument("--block", default="latest")
    a = p.parse_args(argv)
    return selftest() if a.cmd == "selftest" else check(a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
