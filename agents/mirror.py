#!/usr/bin/env python3
"""The mirror relayer (spec §5; disclosed as ours): it keeps OUR Sepolia reference pool at the mainnet Uniswap v4
ETH/USDC price, and keeps the vault's reference cache fresh.

  python3 agents/mirror.py run [--dry] [--once]
  python3 agents/mirror.py --selftest

Every MIRROR_EVERY Sepolia blocks it reads the mainnet pool's slot0 through StateView at one pinned mainnet block,
inverts it to the Sepolia orientation (token0 = mUSDC, token1 = mWETH), and, if the reference pool is THRESHOLD
ticks or more away, swaps through the relayer's own RefDriver with an exact-input swap stopped at the target price
(multiplier 1: the target is the mainnet price itself). It reads nothing else: it never reacts to agent
transactions, and it touches only the reference pool (and, as the keeper, the vault's open `refreshRef`/`poke`).

Keeper duty (spec §3.6 GRID): once per GRID-block window it calls the hook's open `refreshRef()` and the vault's open
`poke()`, so the reference cache stays fresh (STALE at 2·GRID) and epochs are recorded. Both are open calls any
party may make; they move no price.

Refusal before the FIRST trade (D4): `audits/preregistration.json` must exist, and the anchor recorded in
`audits/preregistration.anchor.json` must be a landed Sepolia transaction from the deployer whose calldata is the
file's sha256. The keeper runs regardless (it trades nothing).

Signer: the RELAYER keystore. Log: output/agents/mirror.jsonl; liveness: output/agents/mirror.alive.
"""
import hashlib, json, sys, time, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import wt  # noqa: E402

STATE_VIEW = '0x7ffe42c4a5deea5b0fec41c94c136cf115597227'
MAINNET_POOL_ID = '0x21c67e77068de97969ba93d4aab21826d33ca12bb9f565d8496e8fda8a82ca27'  # ETH/USDC 0.05%, no hook
REF_POOL = '0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12'
DRIVER = '0x5C79950039a5Ee6551dd430078F8735504Dc83C3'  # RefDriver, owner = RELAYER (immutable)
HOOK = '0x72EF34fBf99f4Dae3A3e933bC5623fef57f2e0a0'
OUR_DRIVERS = {'0x5c79950039a5ee6551dd430078f8735504dc83c3', '0x5575c2ac8519faedbd7d5387e7a133ca1020735f'}  # ours (G0's is the deployer's)
DEPLOYER = '0x07F30b8e65938aBC2F728878e8AFc51FfEdB8213'
MIRROR_EVERY, THRESHOLD, MULTIPLIER, GRID = 5, 2, 1, 20
IN_USDC, IN_WETH = 2_000_000 * 10**6, 1_000 * 10**18  # exact-input caps; the swap stops at the target price
PREREG = wt.ROOT / 'audits' / 'preregistration.json'
ANCHOR = wt.ROOT / 'audits' / 'preregistration.anchor.json'
Q192 = 2 ** 192


def invert(sqrt_main):
    """Mainnet orientation (token0 = ETH, token1 = USDC) -> Sepolia (token0 = mUSDC, token1 = mWETH): price inverts,
    so sqrtPrice inverts: floor(2^192 / s). Decimals are the same pair (6 and 18), so nothing else changes."""
    return Q192 // sqrt_main


def mainnet_target():
    b = wt.block_number('mainnet')
    s = wt.call('mainnet', STATE_VIEW, 'getSlot0(bytes32)(uint160,int24,uint24,uint24)', MAINNET_POOL_ID, block=b)
    sm, tm = wt.to_int(s[0]), wt.to_int(s[1])
    st = invert(sm)
    return {'mainnetBlock': b, 'mainnetSqrt': str(sm), 'mainnetTick': tm, 'targetSqrt': str(st), 'targetTick': wt.tick_at(st)}


def ref_slot0(block=None):
    s = wt.call('sepolia', REF_POOL, 'slot0()(uint160,int24,uint16,uint16,uint16,uint8,bool)', block=block)
    return wt.to_int(s[0]), wt.to_int(s[1])


def anchored():
    """True iff the pre-registration exists and its sha256 is the calldata of one landed deployer tx on Sepolia."""
    if not PREREG.exists() or not ANCHOR.exists():
        return False, 'no pre-registration or no anchor record'
    h = hashlib.sha256(PREREG.read_bytes()).hexdigest()
    a = json.loads(ANCHOR.read_text())
    if a.get('sha256') != h:
        return False, 'the anchor names a different pre-registration hash'
    tx = json.loads(wt.cast('sepolia', 'tx', '--json', a['tx']))
    r = wt.receipt('sepolia', a['tx'], tries=3)
    ok = (r is not None and int(r['status'], 16) == 1 and tx['from'].lower() == DEPLOYER.lower()
          and tx['input'].lower().removeprefix('0x') == h)
    return ok, 'anchored' if ok else 'the anchor tx does not carry the hash from the deployer'


def mirror_once(dry, gate):
    t = mainnet_target()
    s0, cur = ref_slot0()
    gap = t['targetTick'] - cur
    entry = {'kind': 'mirror', 'refTickBefore': cur, 'gap': gap, **t}
    if abs(gap) < THRESHOLD:
        return wt.log('mirror', **entry, action='none')
    if not gate[0]:
        return wt.log('mirror', **entry, action='refused', why=gate[1])
    up = gap > 0  # target price above the current price: buy token0 with token1 (zeroForOne = false)
    amt = IN_WETH if up else IN_USDC
    r = wt.send('sepolia', 'RELAYER', DRIVER, 'swap(bool,uint256,uint160)', 'false' if up else 'true', str(amt),
                t['targetSqrt'], purpose='mirror swap', dry=dry, gas_floor=400_000,
                extra={'mainnetBlock': t['mainnetBlock'], 'targetTick': t['targetTick'], 'refTickBefore': cur})
    if dry:
        return wt.log('mirror', **entry, action='dry-run-ok')
    b = int(r['blockNumber'], 16)
    _, after = ref_slot0(block=b)
    wt.record_update(r['tx'], refTickAfter=after)
    return wt.log('mirror', **entry, action='swap', tx=r['tx'], block=b, refTickAfter=after)


def vaults():
    """The vaults the keeper serves: every curator vault in agents/fleet.json (read each time, so a new vault is served
    without a code change)."""
    f = json.loads((wt.ROOT / 'agents' / 'fleet.json').read_text())
    return [c['vault'] for c in f['sepolia']['curators'] if c.get('vault')]


def keep_once(dry):
    out = []
    out.append(wt.send('sepolia', 'RELAYER', HOOK, 'refreshRef()', purpose='keeper refreshRef', dry=dry,
                       gas_floor=600_000))
    for v in vaults():
        out.append(wt.send('sepolia', 'RELAYER', v, 'poke()', purpose='keeper poke', dry=dry, gas_floor=2_000_000))
    return wt.log('mirror', kind='keeper', dry=dry, txs=[r['tx'] for r in out if r])


def run(dry, once):
    wt.load_env()
    gate = anchored()
    wt.log('mirror', kind='start', dry=dry, gate=gate[1], threshold=THRESHOLD, multiplier=MULTIPLIER,
           every=MIRROR_EVERY, codeSha256=code_hash())
    last_m, last_grid = -10**9, -1
    while True:
        try:
            b = wt.block_number('sepolia')
            if b // GRID != last_grid:
                try:
                    keep_once(dry)  # isolated: a failing keeper call never stops the mirror
                except Exception as e:
                    wt.log('mirror', kind='keeper-error', why=wt.redact(str(e))[:300])
                last_grid = b // GRID
            if b - last_m >= MIRROR_EVERY:
                if not gate[0]:
                    gate = anchored()
                e = mirror_once(dry, gate)
                last_m = b
                print(json.dumps({k: e[k] for k in ('utc', 'action', 'targetTick', 'refTickBefore', 'gap')}), flush=True)
            wt.beat('mirror', block=b, gate=gate[1])
        except wt.Refused as e:
            wt.log('mirror', kind='refused', why=str(e))
            print(e, flush=True)
            if 'recorded as pending' in str(e):
                raise  # a send with no receipt: stop and let the owner look (never auto-retry blind)
        except Exception as e:  # a read failure: logged, retried at the next tick
            wt.log('mirror', kind='error', why=wt.redact(str(e))[:300])
        if once:
            return
        time.sleep(12)


def code_hash():
    h = hashlib.sha256()
    for p in ('agents/mirror.py', 'agents/wt.py'):
        h.update((wt.ROOT / p).read_bytes())
    return h.hexdigest()


def selftest():
    # G0 (e): mainnet block 26552092 sqrtPriceX96 3168797718084079761675787, tick -202545 -> Sepolia
    # 1980909573231435392941420125043418, tick 202544 (deployments/sepolia.json refPool.init*)
    s = invert(3168797718084079761675787)
    assert s == 1980909573231435392941420125043418, s
    assert wt.tick_at(s) == 202544, wt.tick_at(s)
    for t in (-887000, -202545, -1, 0, 1, 202544, 887000):
        assert wt.tick_at(wt.sqrt_at(t)) == t, t
    assert THRESHOLD == 2 and MULTIPLIER == 1 and MIRROR_EVERY == 5
    print('mirror selftest OK')


if __name__ == '__main__':
    a = sys.argv[1:]
    if '--selftest' in a:
        selftest()
    elif a[:1] == ['run']:
        run('--dry' in a, '--once' in a)
    else:
        print(__doc__)
