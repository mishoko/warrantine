#!/usr/bin/env python3
"""Refusal evidence on Hedera testnet (296): `quarantine(320)` on the HederaWarrant (address from
audits/gf/deploy.json) simulated with eth_call at two recorded blocks, read-only, it sends nothing.
- during the run: the block of a scheduled check (audits/gf/gh.json scheduledRuns[5]), heron healthy;
- after the end: a block after END_TIME (audits/gf/deploy.json).
Each must revert with NotBreached() (0x4f19fb95), the selector of src/hedera/HederaWarrant.sol's error.
Writes audits/gf/notbreached.json; refuses (exit 1) if any read differs.

  notbreached_evidence.py write [afterBlock]
"""
import json, sys, urllib.request
RPC = "https://testnet.hashio.io/api"
SEL_Q = "0xe583dc22"          # quarantine(uint256)
NOT_BREACHED = "0x4f19fb95"   # NotBreached()
ENDED = "0x477383f3"          # Ended()

def rpc(method, params):
    req = urllib.request.Request(RPC, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"Content-Type": "application/json", "User-Agent": "warrantine-evidence"})
    return json.load(urllib.request.urlopen(req, timeout=30))

def call_at(to, data, block):
    r = rpc("eth_call", [{"to": to, "data": data}, hex(block)])
    err = r.get("error") or {}
    out = err.get("data") or r.get("result") or ""
    return out if isinstance(out, str) else json.dumps(out)

def block_ts(block):
    return int(rpc("eth_getBlockByNumber", [hex(block), False])["result"]["timestamp"], 16)

def main():
    dep = json.load(open("audits/gf/deploy.json")); gh = json.load(open("audits/gf/gh.json"))
    warrant, end = dep["addresses"]["warrant"], int(dep["inputs"]["END_TIME"])
    assert int(rpc("eth_chainId", [])["result"], 16) == 296, "not Hedera testnet"
    during = int(gh["scheduledRuns"][5]["block"])
    latest = int(rpc("eth_blockNumber", [])["result"], 16)
    after = int(sys.argv[2]) if len(sys.argv) > 2 else latest - 10
    data = SEL_Q + (320).to_bytes(32, "big").hex()
    rows = []
    for label, b in (("during the run", during), ("after END_TIME", after)):
        ts = block_ts(b); rev = call_at(warrant, data, b)
        ok = rev[:10].lower() == NOT_BREACHED
        rows.append({"label": label, "block": b, "timestamp": ts, "afterEnd": ts >= end, "revertData": rev[:10], "notBreached": ok})
    assert rows[0]["afterEnd"] is False and rows[1]["afterEnd"] is True, "block placement wrong"
    if not all(r["notBreached"] for r in rows):
        print(json.dumps(rows, indent=1)); sys.exit(1)
    rec = {"chainId": 296, "rpc": RPC, "warrant": warrant, "call": "quarantine(320)", "calldata": data,
           "expect": {"NotBreached()": NOT_BREACHED, "Ended()": ENDED}, "END_TIME": end, "reads": rows,
           "note": "eth_call simulations; nothing was sent. After END_TIME the contract still answers NotBreached "
                   "(src/hedera/HederaWarrant.sol: block.timestamp >= END_TIME || !isLate), not Ended."}
    json.dump(rec, open("audits/gf/notbreached.json", "w"), indent=1); print("wrote audits/gf/notbreached.json", [(r['block'], r['revertData']) for r in rows])

if __name__ == "__main__" and sys.argv[1:2] == ["write"]: main()
