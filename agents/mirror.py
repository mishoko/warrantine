#!/usr/bin/env python3
"""The mirror relayer (disclosed as ours): it keeps OUR Sepolia reference pool at the mainnet Uniswap v4
ETH/USDC price, and keeps the vault's reference cache fresh.

  python3 agents/mirror.py run [--dry] [--once]
  python3 agents/mirror.py --selftest

Every MIRROR_EVERY Sepolia blocks it reads the mainnet pool's slot0 through StateView at one pinned mainnet block,
inverts it to the Sepolia orientation (token0 = mUSDC, token1 = mWETH), and, if the reference pool is THRESHOLD
ticks or more away, swaps through the relayer's own RefDriver with an exact-input swap stopped at the target price
(multiplier 1: the target is the mainnet price itself). It reads nothing else: it never reacts to agent
transactions, and it touches only the reference pool (and, as the keeper, each vault's hook `refreshRef` and the vault's `poke`, both open).

Keeper duty (the GRID freshness rule): once per GRID-block window it calls each vault hook's open `refreshRef()` and the vault's open
`poke()`, so the reference cache stays fresh (STALE at 2·GRID) and epochs are recorded. Both are open calls any
party may make; they move no price.

Refusal at start: the harness files must equal the latest anchored record (the pre-registration, then each anchored
deviation; `wt.check_binding`), each anchored by a landed Sepolia transaction from the deployer whose calldata is the
record's sha256. The vault list is read once, at start, from the bound `agents/fleet.json`.

Signer: the RELAYER keystore. Log: output/agents/mirror.jsonl; liveness: output/agents/mirror.alive.
"""
import hashlib, json, sys, time, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import wt  # noqa: E402

STATE_VIEW = '0x7ffe42c4a5deea5b0fec41c94c136cf115597227'
MAINNET_POOL_ID = '0x21c67e77068de97969ba93d4aab21826d33ca12bb9f565d8496e8fda8a82ca27'  # ETH/USDC 0.05%, no hook
REF_POOL = '0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12'
DRIVER = '0x5C79950039a5Ee6551dd430078F8735504Dc83C3'  # RefDriver, owner = RELAYER (immutable)
MIRROR_EVERY, THRESHOLD, MULTIPLIER, GRID = 5, 2, 1, 20
IN_USDC, IN_WETH = 2_000_000 * 10**6, 1_000 * 10**18  # exact-input caps; the swap stops at the target price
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


def mirror_once(dry):
    t = mainnet_target()
    s0, cur = ref_slot0()
    gap = t['targetTick'] - cur
    entry = {'kind': 'mirror', 'refTickBefore': cur, 'gap': gap, **t}
    if abs(gap) < THRESHOLD:
        return wt.log('mirror', **entry, action='none')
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
    """The (hook, vault) pairs the keeper serves: every curator vault in the bound agents/fleet.json (read once, at
    start)."""
    f = json.loads((wt.ROOT / 'agents' / 'fleet.json').read_text())
    return [(c['hook'], c['vault']) for c in f['sepolia']['curators'] if c.get('vault')]


def keep_once(dry, vault_list, send=None):
    """One refreshRef per hook and one poke per vault. Each call is isolated: a refusal or error is logged and the next call
    (and the mirror step) still runs. Only a send with no receipt stops the agent."""
    send = send or wt.send
    hooks = list(dict.fromkeys(h for h, _ in vault_list))
    calls = ([(h, 'refreshRef()', 'keeper refreshRef', 600_000) for h in hooks]
             + [(v, 'poke()', 'keeper poke', 2_000_000) for _, v in vault_list])
    txs, errors = [], []
    for to, sig, purpose, floor in calls:
        try:
            r = send('sepolia', 'RELAYER', to, sig, purpose=purpose, dry=dry, gas_floor=floor)
            if r:
                txs.append(r['tx'])
        except (Exception, wt.Refused) as e:
            if isinstance(e, wt.Refused) and 'recorded as pending' in str(e):
                raise
            errors.append({'to': to, 'call': sig, 'why': wt.redact(str(e))[:200]})
    return wt.log('mirror', kind='keeper', dry=dry, txs=txs, **({'errors': errors} if errors else {}))


def run(dry, once):
    wt.load_env()
    bound = wt.check_binding()
    vault_list = vaults()
    wt.log('mirror', kind='start', dry=dry, boundTo=bound, threshold=THRESHOLD, multiplier=MULTIPLIER,
           every=MIRROR_EVERY, codeSha256=code_hash(), vaults=vault_list)
    last_m, last_grid = -10**9, -1
    while True:
        try:
            b = wt.block_number('sepolia')
            if b // GRID != last_grid:
                try:
                    keep_once(dry, vault_list)
                finally:
                    last_grid = b // GRID  # once per GRID window, whatever happened
            if b - last_m >= MIRROR_EVERY:
                e = mirror_once(dry)
                last_m = b
                print(json.dumps({k: e[k] for k in ('utc', 'action', 'targetTick', 'refTickBefore', 'gap')}), flush=True)
            wt.beat('mirror', block=b, boundTo=bound)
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
    # a refusing poke (or an RPC error) never stops the other keeper calls, and is logged
    seen, logged = [], []
    real_log = wt.log
    try:
        wt.log = lambda agent, **o: logged.append(o) or o

        def fake(chain, key, to, sig, **k):
            seen.append(sig)
            if sig == 'poke()' and to == 'V1':
                wt.refuse('dry run of poke() reverts: Cooldown')
            if sig == 'poke()' and to == 'V2':
                raise RuntimeError('cast call failed: HTTP 429')
            return {'tx': '0x' + sig[:4]}
        keep_once(False, [('H', 'V1'), ('H', 'V2'), ('H', 'V3')], send=fake)
    finally:
        wt.log = real_log
    assert seen == ['refreshRef()', 'poke()', 'poke()', 'poke()'], seen
    assert len(logged[0]['errors']) == 2 and len(logged[0]['txs']) == 2, logged
    print('mirror selftest OK')


if __name__ == '__main__':
    a = sys.argv[1:]
    if '--selftest' in a:
        selftest()
    elif a[:1] == ['run']:
        run('--dry' in a, '--once' in a)
    else:
        print(__doc__)
