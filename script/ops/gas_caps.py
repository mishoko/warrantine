#!/usr/bin/env python3
"""Pre-deploy check of the isolation caps against LIVE Sepolia costs (spec §4.2 decision 5, review g1-code c-M1).

Forge's fork runs a `cancun` gas schedule; live Sepolia does not (a plain transfer's intrinsic cost is 15,000, and a
first ERC-8004 validation write costs ~4x the fork). So each capped call is measured live, read-only:

    execution = eth_estimateGas(call) - eth_estimateGas(the SAME calldata, from the same sender, to a codeless address)

which removes the intrinsic and calldata cost exactly. Each cap must be >= 4x its execution cost. The constants are read
from the source file (or from a deployed registry with --registry). Writes audits/g1/gas-caps.json with --write.
Nothing is sent. The RPC URL comes from ETH_SEPOLIA_RPC_URL and is never printed.

usage: gas_caps.py [--registry ADDR] [--write]
"""
import json, os, re, subprocess, sys, pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]
IDENTITY = "0x8004A818BFB912233c491871b3d84c89A494BD9e"
VALIDATION = "0x8004Cb1BF31DAf7788923b405b754f57acEB4272"
# the G0 test request (audits/g0/sepolia.json d): unanswered, its validator has no key, so a FIRST write is estimated
G0_REQUEST = "0x686d5cdd3f8117fac296789a41924f119c6a015ba7169431e63891d350231234"
G0_VALIDATOR = "0xFE56d7A5b0A749C4A71085AEA1faEd8038B07f7A"
G0_AGENT = "11563"
CODELESS = "0x000000000000000000000000000000000000dEaD"
MARGIN = 4


def rpc_env():
    env = dict(os.environ)
    if "ETH_SEPOLIA_RPC_URL" not in env:
        for line in (ROOT / ".env").read_text().splitlines():
            if line.startswith("ETH_SEPOLIA_RPC_URL="):
                env["ETH_SEPOLIA_RPC_URL"] = line.split("=", 1)[1].strip().strip('"')
    env["ETH_RPC_URL"] = env["ETH_SEPOLIA_RPC_URL"]
    return env


def cast(env, *args):
    r = subprocess.run(["cast", *args], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        msg = r.stderr.replace(env["ETH_RPC_URL"], "<rpc>")
        sys.exit(f"cast {args[0]} failed: {msg.strip()[:300]}")
    return r.stdout.strip()


def execution(env, sender, to, sig, *a):
    data = cast(env, "calldata", sig, *a)
    full = int(cast(env, "estimate", "--from", sender, to, data))
    base = int(cast(env, "estimate", "--from", sender, CODELESS, data))
    return full - base, full, base


def caps(env, registry):
    if registry:
        return {k: int(cast(env, "call", registry, f"{k}()(uint256)").split()[0]) for k in ("G_ID", "G_VAL", "G_REC")}
    src = (ROOT / "src/WarrantRegistry.sol").read_text()
    return {k: int(re.search(rf"{k} = ([0-9_]+);", src).group(1).replace("_", "")) for k in ("G_ID", "G_VAL", "G_REC")}


def main():
    env = rpc_env()
    reg = sys.argv[sys.argv.index("--registry") + 1] if "--registry" in sys.argv else None
    block = int(cast(env, "block-number"))
    m = {
        "validationResponse": execution(env, G0_VALIDATOR, VALIDATION, "validationResponse(bytes32,uint8,string,bytes32,string)",
                                        G0_REQUEST, "0", "warrantine:quarantine:v1", "0x" + "11" * 32, "warrant:v1"),
        "getValidationStatus": execution(env, G0_VALIDATOR, VALIDATION, "getValidationStatus(bytes32)", G0_REQUEST),
        "ownerOf": execution(env, G0_VALIDATOR, IDENTITY, "ownerOf(uint256)", G0_AGENT),
        "getAgentWallet": execution(env, G0_VALIDATOR, IDENTITY, "getAgentWallet(uint256)", G0_AGENT),
    }
    c = caps(env, reg)
    need = {"G_REC": m["validationResponse"][0], "G_VAL": m["getValidationStatus"][0],
            "G_ID": max(m["ownerOf"][0], m["getAgentWallet"][0])}
    ok = True
    for k, cost in need.items():
        good = c[k] >= MARGIN * cost
        ok &= good
        print(f"{k:6} cap {c[k]:>9,}  live execution {cost:>8,}  ratio {c[k] / cost:5.2f}x  {'OK' if good else 'BELOW 4x'}")
    out = {"block": block, "chain": 11155111, "method": __doc__.split("\n\n")[1].strip(),
           "measured": {k: {"execution": v[0], "estimate": v[1], "same_calldata_to_codeless": v[2]} for k, v in m.items()},
           "caps": c, "source": "registry " + reg if reg else "src/WarrantRegistry.sol", "margin": MARGIN, "ok": ok}
    if "--write" in sys.argv:
        p = ROOT / "audits/g1/gas-caps.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, indent=1) + "\n")
        print("wrote", p.relative_to(ROOT))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
