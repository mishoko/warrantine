#!/usr/bin/env python3
"""Drives a LOCAL anvil fork of Hedera testnet (296) through every Hedera status and compares model/hedera.py with
HederaWarrant.status at each state (spec §9.2 "an independent model", GH1). Fork-local transactions only (anvil
--auto-impersonate on 127.0.0.1); nothing reaches 296.

Deploys tUSD, OracleSwap and the test-only WarrantFundHarness in the GH1 item 2 order (the venue first, naming the
fund's predicted CREATE address), registers three agents with the REAL ERC-8004 Identity, files their requests with the
REAL Validation registry and binds them. States are reached by real actions (bind, harness funding, trade, heartbeat,
unsetAgentWallet, an NFT transfer, latchVoid, latchMissedHeartbeat, quarantine, evm_increaseTime) in snapshot branches.
States that GH1 cannot reach by an action are INJECTED and labelled so, each in a throwaway snapshot reverted after:
the Identity outage (anvil_setCode), staleRun / lastCheck (GF's checkpoint writes them), a latched DRAWDOWN (GF).
Writes audits/gh1/model-check-fork.json.

usage: model_states_hedera.py   (needs out/ built: output/s4/forge-lock.sh forge build)
"""
import json, pathlib, subprocess, sys, time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "model"))
import hedera  # noqa: E402

PORT = 8551
A = f"http://127.0.0.1:{PORT}"
FORK_URL = "https://testnet.hashio.io/api"
FORK_BLOCK = 43_915_000  # test/hedera/HederaBase.sol DEFAULT_FORK_BLOCK_296
IDENTITY = "0x8004A818BFB912233c491871b3d84c89A494BD9e"
VALIDATION = "0x8004Cb1BF31DAf7788923b405b754f57acEB4272"
FEED = "0x59bC155EB6c6C415fE43255aF66EcF0523c92B4a"
# fork-local EOAs (impersonated; arbitrary addresses with no key)
DEPLOYER = "0x5eA1000000000000000000000000000000005eA1"
OPS = "0x0B50000000000000000000000000000000000B50"
ALLOCATOR = "0xA110000000000000000000000000000000000A11"
STRANGER = "0x5714000000000000000000000000000000005714"
CURATOR = ["0xC0A0000000000000000000000000000000000C00", "0xC0A1000000000000000000000000000000000C01",
           "0xC0A2000000000000000000000000000000000C02"]
NEW_OWNER = "0x000000000000000000000000000000000000B0B0"
MAX_PRICE_AGE, CHECK_INTERVAL, MAX_NOTIONAL, RUN = 14_400, 90 * 60, 5_000_000, 60 * 3600
HEARTBEAT, MIN_TRADE, G_POST, C_FRAME = 6 * 3600, 30 * 60, 40_000, 20_000
BUY, SELL = 0, 1
NAMES = ["agent0", "agent1", "agent2"]
POLICY_T = "(address,address,address,uint32,uint16,uint32,uint64,uint32,uint32)"
CONFIG_T = ("(address,address,address,address,address,address,address,uint256,uint256,uint256,uint256,uint256,uint256,"
            "uint256,uint256,uint256,uint256,uint256[])")

results, actions = [], []
ids, addr = [], {}
EXPECTED = {("UNBOUND", "NONE"), ("ACTIVE", "NONE"), ("QUARANTINED", "UNLATCHED_HEARTBEAT"),
            ("QUARANTINED", "MISSED_HEARTBEAT"), ("VOID", "VOID_WALLET"), ("VOID", "VOID_OWNER"), ("LAPSED", "ENDED"),
            ("STALE", "STALE_CHECK"), ("STALE", "STALE_PRICE"), ("STALE", "IDENTITY_UNKNOWN"),
            ("QUARANTINED", "DRAWDOWN")}


def sh(*a, check=True):
    r = subprocess.run(list(a), capture_output=True, text=True, cwd=ROOT)
    if check and r.returncode != 0:
        raise SystemExit(f"{a[0]} {a[1]} failed: {r.stderr.strip()[-600:]}")
    return r


def send(frm, to, sig, *args, value=None, gas=None, expect_ok=True, label=None):
    extra = (["--value", str(value)] if value is not None else []) + (["--gas-limit", str(gas)] if gas else [])
    r = sh("cast", "send", "--unlocked", "--from", frm, "--rpc-url", A, "--json", *extra, to, sig, *args, check=False)
    ok = r.returncode == 0 and json.loads(r.stdout).get("status") in ("0x1", 1)
    if label is not None:
        err = "" if ok else (r.stderr.strip().splitlines() or ["reverted"])[-1][-160:]
        actions.append({"action": label, "expected": "succeeds" if expect_ok else "reverts", "ok": ok, "error": err,
                        "as_expected": ok == expect_ok})
        print(f"  action {label:60} {'ok' if ok else 'reverted'} ({'as expected' if ok == expect_ok else 'UNEXPECTED'})")
    elif not ok:
        raise SystemExit(f"send {sig} failed: {r.stderr.strip()[-600:]}")
    return ok


def call(to, sig, *args):
    return sh("cast", "call", "--rpc-url", A, to, sig, *args).stdout.strip()


def rpc(method, *params):
    return sh("cast", "rpc", "--rpc-url", A, method, *params).stdout.strip()


def snap():
    return rpc("evm_snapshot").strip('"')


def revert(s):
    rpc("evm_revert", s)


def warp(seconds):
    rpc("evm_increaseTime", hex(seconds))
    rpc("evm_mine")


def now():
    return int(json.loads(rpc("eth_getBlockByNumber", "latest", "false"))["timestamp"], 16)


def warp_to(t):
    d = t - now()
    if d > 0:
        warp(d)


def create(name, args_sig=None, *args, gas=14_000_000):
    art = json.loads((ROOT / f"out/{name}.sol/{name}.json").read_text())
    code = art["bytecode"]["object"]
    if args_sig:
        code += sh("cast", "abi-encode", f"constructor({args_sig})", *args).stdout.strip()[2:]
    r = sh("cast", "send", "--unlocked", "--from", DEPLOYER, "--rpc-url", A, "--json", "--gas-limit", str(gas),
           "--create", code)
    rec = json.loads(r.stdout)
    if rec.get("status") not in ("0x1", 1):
        raise SystemExit(f"create {name} failed")
    return rec["contractAddress"]


def estimate(frm, to, sig, *args):
    return int(sh("cast", "estimate", "--rpc-url", A, "--from", frm, to, sig, *args).stdout.strip())


def check(label, injected=False, agents=(0, 1, 2)):
    blk = int(rpc("eth_blockNumber").strip('"'), 16)
    for i in agents:
        s, extra = hedera.read_hedera(A, addr["warrant"], addr["fund"], ids[i], blk)
        model = hedera.hedera_status(s)
        chain = hedera.chain_status(A, addr["warrant"], ids[i], blk)
        same = hedera.same(model, chain) and extra["n_stale_contract"] == 2 and extra["fund_end"] == s["end_time"]
        results.append({"state": label, "agent": NAMES[i], "agent_id": ids[i], "block": blk, "injected": injected,
                        "model": list(model), "chain": list(chain), "match": same,
                        "raw": {k: (v if not isinstance(v, int) or v < 2**64 else hex(v)) for k, v in s.items()}})
        print(f"{label:58} {NAMES[i]:7} {chain[0]}/{chain[1]:20} {'MATCH' if same else 'DIFFERENT model=' + str(model)}")


def policy_tuple():
    return (f"({addr['fund']},{addr['venue']},{FEED},{MAX_PRICE_AGE},800,{HEARTBEAT},{MAX_NOTIONAL},{MIN_TRADE},1)")


def request_hash(i, salt):
    """spec §3.2 (as test/hedera/HederaBase._rh): policyHash = keccak(abi.encode(keccak('warrantine-v1/hedera-policy'),
    policy)); requestHash = keccak(abi.encode('warrantine-v1/bind', chainid, warrant, VALIDATION, id, fund, ph, salt))."""
    th = sh("cast", "keccak", "warrantine-v1/hedera-policy").stdout.strip()
    ph = sh("cast", "keccak", sh("cast", "abi-encode", f"f(bytes32,{POLICY_T})", th, policy_tuple()).stdout.strip()).stdout.strip()
    enc = sh("cast", "abi-encode", "f(string,uint256,address,address,uint256,address,bytes32,bytes32)",
             "warrantine-v1/bind", "296", addr["warrant"], VALIDATION, str(ids[i]), addr["fund"], ph, salt).stdout.strip()
    return sh("cast", "keccak", enc).stdout.strip()


def bind(i):
    salt = sh("cast", "keccak", f"salt-{i}").stdout.strip()
    rh = request_hash(i, salt)
    send(CURATOR[i], VALIDATION, "validationRequest(address,uint256,string,bytes32)", addr["warrant"], str(ids[i]),
         "warrantine:bind", rh)
    send(CURATOR[i], addr["warrant"], f"bind(uint256,{POLICY_T},bytes32)", str(ids[i]), policy_tuple(), salt)
    send(CURATOR[i], addr["fund"], "openBook(uint256)", str(ids[i]))


def fund_book(i, usd):
    send(OPS, addr["tusd"], "approve(address,uint256)", addr["fund"], str(usd))
    send(OPS, addr["fund"], "deposit(uint256)", str(usd))
    send(DEPLOYER, addr["fund"], "h_settleDeposits()")
    send(DEPLOYER, addr["fund"], "h_mint(uint256,uint256,uint256)", str(ids[i]), str(usd), str(usd * 10**12))


def set_slot_bytes(contract, slot, offset, size, value):
    """INJECTION helper: overwrite `size` bytes at byte `offset` (from the low end) of a storage slot."""
    w = int(sh("cast", "storage", "--rpc-url", A, contract, hex(slot)).stdout.strip(), 16)
    mask = ((1 << (8 * size)) - 1) << (8 * offset)
    w = (w & ~mask) | ((value << (8 * offset)) & mask)
    rpc("anvil_setStorageAt", contract, hex(slot), "0x" + f"{w:064x}")


def book_slot(i):
    """_books mapping at slot 0 (forge inspect storageLayout of the harness, used only to inject)."""
    k = sh("cast", "index", "uint256", str(ids[i]), "0").stdout.strip()
    return int(k, 16)


TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def minted_id(to):
    logs = json.loads(sh("cast", "logs", "--rpc-url", A, "--json", "--from-block", "latest", "--address", IDENTITY).stdout)
    return next(int(l["topics"][3], 16) for l in logs if len(l["topics"]) == 4 and l["topics"][0] == TRANSFER
                and int(l["topics"][1], 16) == 0 and int(l["topics"][2], 16) == int(to, 16))


def measure_caps():
    """4x cast-estimate (tx-level, so above the inner call cost) on the fork; the record in a throwaway snapshot."""
    s = snap()
    g_id = 4 * max(estimate(STRANGER, IDENTITY, "getAgentWallet(uint256)", str(ids[0])),
                   estimate(STRANGER, IDENTITY, "ownerOf(uint256)", str(ids[0])))
    g_feed = 4 * estimate(STRANGER, FEED, "latestRoundData()")
    probe = "0x9806000000000000000000000000000000009806"
    rpc("anvil_setBalance", probe, hex(10**30))
    rh = "0x" + "ab" * 32
    send(probe, IDENTITY, "register(string)", "warrantine:cap-probe")
    pid = minted_id(probe)
    send(probe, VALIDATION, "validationRequest(address,uint256,string,bytes32)", probe, str(pid), "warrantine:cap-probe", rh)
    g_val = 4 * estimate(STRANGER, VALIDATION, "getValidationStatus(bytes32)", rh)
    g_rec = 4 * estimate(probe, VALIDATION, "validationResponse(bytes32,uint8,string,bytes32,string)", rh, "0",
                         "warrantine:quarantine:v1", "0x" + "cd" * 32, "warrant:v1")
    revert(s)
    return g_id, g_val, g_feed, g_rec


def register(i):
    send(CURATOR[i], IDENTITY, "register(string)", "warrantine:model-check-agent")
    return minted_id(CURATOR[i])


def scenario():
    for a in [DEPLOYER, OPS, ALLOCATOR, STRANGER, *CURATOR]:
        rpc("anvil_setBalance", a, hex(10**30))
    for i in range(3):
        ids.append(register(i))
    g_id, g_val, g_feed, g_rec = measure_caps()
    addr["caps"] = dict(G_ID=g_id, G_VAL=g_val, G_FEED=g_feed, G_REC=g_rec, G_POST=G_POST, C_FRAME=C_FRAME,
                        note="4x cast-estimate on the fork (tx-level, so above the call cost)")
    end = now() + RUN
    addr["tusd"] = create("TUSD", "address,uint256", OPS, str(1_000_000 * 10**6))
    nonce = int(sh("cast", "nonce", "--rpc-url", A, DEPLOYER).stdout.strip())
    predicted = sh("cast", "compute-address", "--nonce", str(nonce + 1), DEPLOYER).stdout.strip().split()[-1]
    addr["venue"] = create("OracleSwap", "address,address,address,address,uint256,uint256,uint256", predicted, FEED,
                           addr["tusd"], OPS, str(MAX_PRICE_AGE), str(end), str(g_feed))
    cfg = (f"({IDENTITY},{VALIDATION},{FEED},{addr['venue']},{addr['tusd']},{OPS},{ALLOCATOR},{end},{MAX_PRICE_AGE},"
           f"{CHECK_INTERVAL},{MAX_NOTIONAL},{g_id},{g_val},{g_feed},{g_rec},{G_POST},{C_FRAME},[{ids[0]},{ids[1]},{ids[2]}])")
    addr["fund"] = create("WarrantFundHarness", CONFIG_T, cfg, gas=14_500_000)
    if addr["fund"].lower() != predicted.lower():
        raise SystemExit("fund not at the predicted address")
    addr["warrant"] = call(addr["fund"], "WARRANT()(address)")
    addr["end_time"] = end
    send(OPS, addr["tusd"], "approve(address,uint256)", addr["venue"], str(30 * 10**6))
    send(OPS, addr["venue"], "stock(uint256)", str(30 * 10**6), value=900 * 10**8)

    check("deployed, nothing bound")
    bind(0)
    check("agent0 bound (agent1, agent2 not yet)")
    bind(1)
    bind(2)
    for i in range(3):
        fund_book(i, 10 * 10**6)
    send(CURATOR[0], addr["fund"], "trade(uint256,uint8,uint256,uint256)", str(ids[0]), str(BUY), str(10**6), "0",
         label="agent0 trades 1 tUSD -> HBAR at the live feed price")
    send(CURATOR[1], addr["fund"], "heartbeat(uint256)", str(ids[1]), label="agent1 heartbeat")
    check("all bound, funded (harness), agent0 traded")
    t_base = now()
    base = snap()

    # --- injected: Identity outage
    s = snap()
    rpc("anvil_setCode", IDENTITY, "0xfe")
    check("Identity outage (injected: anvil_setCode 0xfe)", injected=True)
    revert(s)

    # --- STALE_CHECK by time (real), then checkpoint fields (injected)
    s = snap()
    warp_to(t_base + 2 * CHECK_INTERVAL + 60)
    check("2*CHECK_INTERVAL + 60 s after the base, no checkpoint")
    s2 = snap()
    set_slot_bytes(addr["fund"], 2, 0, 8, now() - 60)
    check("lastCheck = now - 60 (injected: GF writes it)", injected=True)
    set_slot_bytes(addr["fund"], 2, 8, 1, 1)
    check("+ staleRun = 1 (injected)", injected=True)
    set_slot_bytes(addr["fund"], 2, 8, 1, 2)
    check("+ staleRun = 2 = N_STALE (injected)", injected=True)
    revert(s2)
    s2 = snap()
    set_slot_bytes(addr["fund"], book_slot(1) + 1, 8, 8, int(rpc("eth_blockNumber").strip('"'), 16))
    set_slot_bytes(addr["fund"], book_slot(1) + 1, 16, 1, 12)
    check("agent1 DRAWDOWN latched (injected: GF's checkpoint latches it)", injected=True, agents=(1,))
    revert(s2)
    revert(s)

    # --- late, latches through heartbeat / trade / latchMissedHeartbeat / quarantine, then END
    s = snap()
    warp_to(t_base + HEARTBEAT + 60)
    check("HEARTBEAT + 60 s after the last heartbeat, nobody latched")
    send(CURATOR[0], addr["fund"], "heartbeat(uint256)", str(ids[0]), label="agent0 late heartbeat (latches, no revert)")
    send(STRANGER, addr["fund"], "latchMissedHeartbeat(uint256)", str(ids[1]), label="stranger latchMissedHeartbeat(agent1)")
    check("agent0 latched by its own late heartbeat; agent1 by latchMissedHeartbeat")
    send(CURATOR[0], addr["fund"], "heartbeat(uint256)", str(ids[0]), expect_ok=False,
         label="agent0 heartbeat after its latch (reverts)")
    send(STRANGER, addr["warrant"], "quarantine(uint256)", str(ids[2]), gas=3_000_000,
         label="stranger quarantine(agent2) (late: latches + 8004 record)")
    check("agent2 quarantined through HederaWarrant.quarantine")
    s2 = snap()
    send(STRANGER, addr["warrant"], "quarantine(uint256)", str(ids[0]), gas=3_000_000,
         label="stranger quarantine(agent0) (latched: record only)")
    warp_to(end_of() + 10)
    check("at END_TIME + 10 s: latched quarantines stay")
    revert(s2)
    revert(s)

    s = snap()
    warp_to(t_base + HEARTBEAT + 60)
    send(CURATOR[2], addr["fund"], "trade(uint256,uint8,uint256,uint256)", str(ids[2]), str(BUY), str(10**6), "0",
         label="agent2 late trade (latches MISSED_HEARTBEAT, returns)")
    check("agent2 latched by its own late trade", agents=(2,))
    warp_to(end_of())
    check("at END_TIME: unlatched late books turn LAPSED/ENDED (disclosed tail)")
    send(STRANGER, addr["fund"], "latchMissedHeartbeat(uint256)", str(ids[0]), expect_ok=False,
         label="latchMissedHeartbeat(agent0) at END (no latch at/after END)")
    send(STRANGER, addr["warrant"], "quarantine(uint256)", str(ids[0]), gas=3_000_000, expect_ok=False,
         label="quarantine(agent0) at END (NotBreached)")
    check("after the refused END latches")
    revert(s)

    # --- VOID: wallet reset, NFT transfer; latched early (frozen not late) and latched late
    s = snap()
    send(CURATOR[2], IDENTITY, "unsetAgentWallet(uint256)", str(ids[2]), label="agent2 owner unsetAgentWallet")
    check("agent2 wallet reset, VOID not latched", agents=(2,))
    send(CURATOR[2], addr["fund"], "heartbeat(uint256)", str(ids[2]), expect_ok=False,
         label="agent2 heartbeat on a live VOID (reverts)")
    send(STRANGER, addr["fund"], "latchVoid(uint256)", str(ids[2]), label="stranger latchVoid(agent2)")
    check("agent2 VOID latched", agents=(2,))
    send(STRANGER, addr["warrant"], "quarantine(uint256)", str(ids[2]), gas=3_000_000, expect_ok=False,
         label="quarantine(agent2) on VOID alone (NotBreached; A15/V-S analogue)")
    send(CURATOR[1], IDENTITY, "transferFrom(address,address,uint256)", CURATOR[1], NEW_OWNER, str(ids[1]),
         label="agent1 owner transfers the agent NFT")
    check("agent1 NFT transferred, VOID not latched")
    warp_to(t_base + HEARTBEAT + 60)
    check("HEARTBEAT + 60 s: agent0 late; agent1 live VOID late; agent2 VOID latched early")
    send(STRANGER, addr["fund"], "latchVoid(uint256)", str(ids[1]), label="stranger latchVoid(agent1) while late")
    check("agent1 VOID latched late (frozen LATE)", agents=(1,))
    send(STRANGER, addr["warrant"], "quarantine(uint256)", str(ids[1]), gas=3_000_000,
         label="stranger quarantine(agent1) (VOID-latched and late)")
    send(STRANGER, addr["warrant"], "quarantine(uint256)", str(ids[2]), gas=3_000_000, expect_ok=False,
         label="quarantine(agent2) VOID latched early, later past HEARTBEAT (NotBreached)")
    check("agent1 quarantined after its VOID latch")
    warp_to(end_of() + 10)
    check("END_TIME + 10 s with VOID books")
    revert(s)

    s = snap()
    send(CURATOR[0], IDENTITY, "unsetAgentWallet(uint256)", str(ids[0]), label="agent0 owner unsetAgentWallet")
    warp_to(end_of())
    check("at END_TIME: agent0 live VOID (VOID outranks ENDED)")
    send(STRANGER, addr["fund"], "latchVoid(uint256)", str(ids[0]), label="latchVoid(agent0) at END (allowed, 8b)")
    check("at END_TIME: agent0 VOID latched", agents=(0,))
    s2 = snap()
    rpc("anvil_setCode", IDENTITY, "0xfe")
    check("at END_TIME + Identity outage (injected)", injected=True)
    revert(s2)
    revert(s)
    revert(base)


def end_of():
    return addr["end_time"]


def main():
    log = open(ROOT / "output/s4/model-hedera-anvil.log", "w")
    anvil = subprocess.Popen(["anvil", "--fork-url", FORK_URL, "--fork-block-number", str(FORK_BLOCK), "--chain-id",
                              "296", "--port", str(PORT), "--host", "127.0.0.1", "--auto-impersonate"],
                             stdout=log, stderr=subprocess.STDOUT, cwd=ROOT)
    err = None
    try:
        for _ in range(90):
            if subprocess.run(["cast", "block-number", "--rpc-url", A], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        else:
            raise SystemExit("anvil did not start")
        scenario()
    except SystemExit as e:
        err = str(e)
        print("ABORTED:", err)
    finally:
        anvil.terminate()
        try:
            anvil.wait(timeout=20)
        except subprocess.TimeoutExpired:
            anvil.kill()
        log.close()
    pairs = sorted({tuple(r["chain"][:2]) for r in results})
    missing = sorted(EXPECTED - set(pairs))
    real_pairs = sorted({tuple(r["chain"][:2]) for r in results if not r["injected"]})
    ok = err is None and all(r["match"] for r in results) and not missing and all(a["as_expected"] for a in actions)
    src_dirty = bool(sh("git", "status", "--porcelain", "src", "test/hedera").stdout.strip())
    out = {"fork": {"chain_id": 296, "rpc": FORK_URL, "fork_block": FORK_BLOCK, "anvil": f"127.0.0.1:{PORT}",
                    "note": "fork-local only: every transaction ran on the local anvil fork; nothing reached 296"},
           "addresses_fork_local": {k: v for k, v in addr.items() if k in ("tusd", "venue", "fund", "warrant")},
           "addresses_note": "FORK-LOCAL deployments (they do not exist on 296)",
           "real_on_296": {"identity": IDENTITY, "validation": VALIDATION, "feed": FEED},
           "agent_ids_fork_local": ids, "deploy_params": {**{k: v for k, v in addr.items() if k in ("caps", "end_time")},
                                                          "HEARTBEAT": HEARTBEAT, "CHECK_INTERVAL": CHECK_INTERVAL},
           "source_commit": sh("git", "rev-parse", "--short", "HEAD").stdout.strip(), "source_dirty": src_dirty,
           "aborted": err, "comparisons": len(results), "matches": sum(r["match"] for r in results),
           "pairs_compared": [list(p) for p in pairs], "pairs_reached_by_real_actions": [list(p) for p in real_pairs],
           "pairs_missing": [list(p) for p in missing], "actions": actions, "results": results}
    p = ROOT / "audits/gh1/model-check-fork.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=1) + "\n")
    print(f"{out['matches']} of {out['comparisons']} match; pairs {len(pairs)}/{len(EXPECTED)} (missing: "
          f"{missing or 'none'}); actions as expected: {sum(a['as_expected'] for a in actions)}/{len(actions)}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
