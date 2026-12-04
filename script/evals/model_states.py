#!/usr/bin/env python3
"""Drives a LOCAL anvil fork of Sepolia through every Sepolia status and compares model/warrant.py with
WarrantRegistry.status at each state (review g1-code c-m5). Fork-local transactions only (anvil --auto-impersonate on
127.0.0.1); nothing reaches Sepolia. States reached by real actions: the keeper path, a curator placement that burns
bond, the mirror driver moving the reference out of range, the owner clearing its wallet, retire. Two states are
INJECTED and labelled so (a failure or a storage write under an anvil snapshot, reverted after): the Identity outage
and a bond below the policy minimum. Writes audits/g1/model-check-fork.json.

usage: model_states.py  (needs the ETH_SEPOLIA_RPC_URL env or .env for the fork; never printed)
"""
import json, os, pathlib, subprocess, sys, time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "agents"))
import wt  # noqa: E402  (the exact TickMath port)

A = "http://127.0.0.1:8549"
FORK_BLOCK = 12266140
DEPLOYER = "0x07F30b8e65938aBC2F728878e8AFc51FfEdB8213"
IDENTITY = "0x8004A818BFB912233c491871b3d84c89A494BD9e"
RELAYER, DRIVER = "0x8c53DdcD411E7a6FF2A8cc061329AAbc4EbfdC81", "0x5C79950039a5Ee6551dd430078F8735504Dc83C3"
REF_POOL = "0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12"
AG = {
    "kestrel": dict(owner="0x04039D5CE50180f638D267a70B9D1e1425B72799", vault="0x731aD0fCA264f784C812d91580bE4c747f54F1b9",
                    hook="0x72EF34fBf99f4Dae3A3e933bC5623fef57f2e0a0", bundler="0x35AB2086dE43a305Ce8aD1a9A8796b4c2629f446"),
    "magpie": dict(owner="0x47b62112fb9dc5f51738bbD44d6395AF51b5D168", vault="0x1A1a9A8eaE9f621ed373A2740220a255C3d041e1",
                   hook="0xE0AB65831D7Bb2612c6dC83Ec53c1Cf0797620a0", bundler="0x8946919A41f3298441565292575d599Cc9Af5a4F"),
}
results = []
CODEHASH = None
# every Sepolia (status, reason) pair the spec defines for a bound agent (spec §3.1, §4.2); each must be compared
EXPECTED = {("ACTIVE", "NONE"), ("LAPSED", "RETIRED"), ("LAPSED", "BOND"), ("STALE", "STALE_REF"), ("STALE", "STALE_LAG"),
            ("STALE", "IDENTITY_UNKNOWN"), ("QUARANTINED", "BREACHES"), ("QUARANTINED", "BOND_BURN"),
            ("QUARANTINED", "UNLATCHED_BREACHES"), ("QUARANTINED", "UNLATCHED_BOND_BURN"), ("VOID", "VOID_OWNER"),
            ("VOID", "VOID_WALLET")}
UNREACHABLE = {"UNBOUND/NONE": "the model's reader refuses an id whose stored vault differs from --vault; UNBOUND is "
                               "compared in the model's selftest and asserted in test/attack/Bind.t.sol"}


def sh(*a, check=True, env=None):
    r = subprocess.run(list(a), capture_output=True, text=True, cwd=ROOT, env=env)
    if check and r.returncode != 0:
        sys.exit(f"{a[0]} {a[1]} failed: {r.stderr.strip()[-400:]}")
    return r.stdout.strip()


def send(frm, to, sig, *args):
    sh("cast", "send", "--unlocked", "--from", frm, "--rpc-url", A, to, sig, *args)


def call(to, sig, *args):
    return sh("cast", "call", "--rpc-url", A, to, sig, *args).split()[0]


def rpc(method, *params):
    return sh("cast", "rpc", "--rpc-url", A, method, *params)


def ref_tick(hook):
    s0 = int(sh("cast", "storage", "--rpc-url", A, hook, "0"), 16)
    t = (s0 >> 120) & 0xFFFFFF
    return t - (1 << 24) if t >= 1 << 23 else t


def breach_seq(hook):
    return int(sh("cast", "storage", "--rpc-url", A, hook, "2"), 16) & 0xFFFFFFFF


def keep(grids, blocks=20):
    for _ in range(grids):
        rpc("anvil_mine", hex(blocks), hex(12))
        for a in AG.values():
            send(DEPLOYER, a["hook"], "refreshRef()")
            send(DEPLOYER, a["vault"], "poke()")


def check(label, injected=False):
    for name, a in AG.items():
        out = sh("python3", "model/warrant.py", "check", "--rpc", A, "--registry", REG, "--agent", a["id"],
                 "--vault", a["vault"], "--hook", a["hook"], check=False)
        lines = out.splitlines()
        model = next((l for l in lines if l.startswith("model")), "?")
        chain = next((l for l in lines if l.startswith("chain")), "?")
        same = "MATCH" in lines
        results.append({"state": label, "agent": name, "model": model[6:], "chain": chain[6:], "match": same,
                        "injected": injected})
        print(f"{label:44} {name:8} {chain[6:]:44} {'MATCH' if same else 'DIFFERENT'}")


def burn(name):
    a = AG[name]
    keep(2)  # the cooldown and the previous markout (as test/fork/RegistryBase._burnAction)
    ref = ref_tick(a["hook"])
    cc = ref // 10 * 10
    send(a["owner"], a["bundler"], "setPositions(int24,int24,(bool,bool,uint128),uint160,uint256)",
         str(cc - 1000), str(cc + 1000), "(false,false,0)", str(wt.sqrt_at(ref - 55)), str(2**256 - 1))


def move_ref(delta, hook):
    target = wt.sqrt_at(ref_tick(hook) + delta)
    s = int(sh("cast", "call", "--rpc-url", A, REF_POOL, "slot0()(uint160)").split()[0])
    down = target < s
    send(RELAYER, DRIVER, "swap(bool,uint256,uint160)", str(down).lower(), str(2_000_000 * 10**6 if down else 1000 * 10**18), str(target))


def main():
    global REG
    env = dict(os.environ)
    if "ETH_SEPOLIA_RPC_URL" not in env:
        for line in (ROOT / ".env").read_text().splitlines():
            if line.startswith("ETH_SEPOLIA_RPC_URL="):
                env["ETH_SEPOLIA_RPC_URL"] = line.split("=", 1)[1].strip().strip('"')
    anvil = subprocess.Popen(["anvil", "-f", "sepolia",  # the foundry.toml alias: the URL stays in the env
                              "--fork-block-number", str(FORK_BLOCK),
                              "--auto-impersonate", "-p", "8549", "--silent"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, env=env, cwd=ROOT)
    try:
        for _ in range(60):
            if subprocess.run(["cast", "block-number", "--rpc-url", A], capture_output=True).returncode == 0:
                break
            time.sleep(1)
        out = sh("forge", "script", "script/deploy/DeployRegistry.s.sol", "--rpc-url", A, "--broadcast", "--unlocked",
                 "--sender", DEPLOYER)
        REG = next(l.split()[-1] for l in out.splitlines() if "WarrantRegistry" in l and "0x" in l)
        out = sh("forge", "script", "script/deploy/ForkBindScenario.s.sol", "--rpc-url", A, "--broadcast", "--unlocked",
                 "--sender", DEPLOYER, env={**os.environ, "REGISTRY": REG})
        ids = [l.split()[2] for l in out.splitlines() if "bound agent" in l]
        global CODEHASH
        CODEHASH = sh("cast", "codehash", "--rpc-url", A, REG)
        AG["kestrel"]["id"], AG["magpie"]["id"] = ids[0], ids[1]
        check("bound")
        snap = rpc("evm_snapshot").strip('"')
        rpc("anvil_setCode", IDENTITY, "0xfe")
        check("Identity outage (injected)", injected=True)
        rpc("evm_revert", snap)
        snap = rpc("evm_snapshot").strip('"')
        send(AG["magpie"]["owner"], AG["magpie"]["bundler"], "retire()")
        check("magpie retired")
        rpc("evm_revert", snap)
        snap = rpc("evm_snapshot").strip('"')
        slot = sh("cast", "storage", "--rpc-url", A, AG["magpie"]["vault"], "17")
        rpc("anvil_setStorageAt", AG["magpie"]["vault"], hex(17), "0x" + slot[2:].zfill(64)[:32] + hex(10**20)[2:].zfill(32))
        check("magpie bond below the minimum (injected)", injected=True)
        rpc("evm_revert", snap)
        rpc("anvil_mine", hex(45), hex(12))
        check("45 blocks, no keeper")
        rpc("anvil_mine", hex(120 * 42), hex(12))
        keep(1)
        check("42 epochs, unsynced")
        for a in AG.values():
            send(DEPLOYER, REG, "sync(uint256,uint256)", a["id"], "1000")
        check("synced")
        k = AG["kestrel"]
        send(k["owner"], IDENTITY, "transferFrom(address,address,uint256)", k["owner"], "0x000000000000000000000000000000000000B0B0", k["id"])
        check("kestrel's agent NFT transferred")
        send(DEPLOYER, REG, "latchVoid(uint256)", k["id"])
        check("kestrel VOID latched")
        burn("kestrel")
        check("kestrel burned past its limit")
        send(DEPLOYER, REG, "quarantine(uint256)", AG["kestrel"]["id"])
        check("kestrel quarantined")
        send(AG["magpie"]["owner"], IDENTITY, "unsetAgentWallet(uint256)", AG["magpie"]["id"])
        check("magpie wallet cleared")
        send(DEPLOYER, REG, "latchVoid(uint256)", AG["magpie"]["id"])
        check("magpie VOID latched")
        move_ref(1600, AG["magpie"]["hook"])
        s0, n = breach_seq(AG["magpie"]["hook"]), 0
        while breach_seq(AG["magpie"]["hook"]) < s0 + 2:
            keep(1)
            n += 1
            if n > 200:
                sys.exit("no breach after 200 grids")
        check("magpie 2 breaches after VOID")
        send(DEPLOYER, REG, "quarantine(uint256)", AG["magpie"]["id"])
        check("magpie quarantined")
    finally:
        anvil.terminate()
    import ast
    pairs = sorted({tuple(ast.literal_eval(r["chain"])[:2]) for r in results})
    missing = sorted(EXPECTED - set(pairs))
    ok = all(r["match"] for r in results) and not missing
    out = {"fork_block": FORK_BLOCK, "registry_on_fork": REG, "registry_runtime_codehash": CODEHASH,
           "source_commit": sh("git", "rev-parse", "--short", "HEAD"), "source_dirty": bool(sh("git", "status", "--porcelain", "src")), "comparisons": len(results),
           "matches": sum(r["match"] for r in results), "pairs_compared": [list(p) for p in pairs],
           "pairs_expected": len(EXPECTED), "pairs_missing": [list(p) for p in missing], "not_compared": UNREACHABLE,
           "results": results}
    p = ROOT / "audits/g1/model-check-fork.json"
    p.write_text(json.dumps(out, indent=1) + "\n")
    print(f"{out['matches']} of {out['comparisons']} match; {len(EXPECTED) - len(missing)} of {len(EXPECTED)} "
          f"(status, reason) pairs compared; missing: {missing or 'none'}; not compared: UNBOUND (see the JSON)")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
