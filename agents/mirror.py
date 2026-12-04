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

Referee duty (deviation 003; only when the bound fleet file names the registry and the agents' ids): once per GRID
window, for each bound agent it reads the registry's open views and
- calls `sync(id, K)` when the accumulator lags by SYNC_AT closed epochs or more, so the lag stays below K (above K
  the status is STALE);
- calls `latchVoid(id)` when the status is VOID and the registry's VOID latch is still empty (an NFT owner or agent
  wallet changed; the chain, not this process, says whether it is latched);
- calls `quarantine(id)` when the status is QUARANTINED by a predicate that holds but is not latched, if and only if
  the fleet file's `sepolia.keeper.quarantine` is true.
All three are open calls anyone may make; none of them can create a breach or a burn. They only record what the
vault already measured.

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


K = 40  # WarrantRegistry.K
SYNC_AT = 8
ST_QUARANTINED, ST_VOID = 4, 5  # WarrantCore.Status
R_UNLATCHED = (3, 4)  # R_UNLATCHED_BREACHES, R_UNLATCHED_BOND_BURN


def agents():
    """(registry, [(name, agentId)], keeper quarantines?) from the bound agents/fleet.json (read once, at start);
    (None, [], False) while no registry is named."""
    f = json.loads((wt.ROOT / 'agents' / 'fleet.json').read_text())['sepolia']
    reg = f.get('registry')
    ids = [(c['name'], int(c['agentId'])) for c in f['curators'] if c.get('agentId') is not None]
    q = (f.get('keeper') or {}).get('quarantine', False)
    if q is not True and q is not False:  # only the JSON literals: "false" or 0 must never mean yes (e-m7)
        wt.refuse(f'sepolia.keeper.quarantine must be true or false, not {q!r}')
    return (reg, ids, q) if reg and ids else (None, [], False)


WARRANT_SIG = ('warrant(uint256)(address,uint64,uint32,address,uint64,uint8,uint8,address,uint64,uint8,address,uint128,uint128,uint128,bytes32,bytes32)')  # the stored struct: 16 static words; voidBlock is word 8


def referee_once(dry, reg, agent_list, quarantines, send=None, view=None):
    """One pass over the bound agents. Each agent and each call is isolated: a refusal or a read error is logged and
    the next one still runs. Only a send with no receipt stops the agent."""
    send = send or wt.send
    view = view or (lambda to, sig, *a: [wt.to_int(x) for x in wt.call('sepolia', to, sig, *a)])
    txs, errors, seen = [], [], []
    for name, aid in agent_list:
        try:
            st, reason, _ = view(reg, 'status(uint256)(uint8,uint8,uint64)', str(aid))
            _, lag = view(reg, 'bondBurnedLowerBound(uint256)(uint256,uint256)', str(aid))
            seen.append({'agent': name, 'status': st, 'reason': reason, 'lag': lag})
            calls = []
            if lag >= SYNC_AT:
                calls.append(('sync(uint256,uint256)', (str(aid), str(K)), 'referee sync', 1_000_000))
            if st == ST_VOID and view(reg, WARRANT_SIG, str(aid))[8] == 0:
                calls.append(('latchVoid(uint256)', (str(aid),), 'referee latchVoid', 600_000))
            if quarantines and st == ST_QUARANTINED and reason in R_UNLATCHED:
                calls.append(('quarantine(uint256)', (str(aid),), 'referee quarantine', 2_500_000))
            for sig, args, purpose, floor in calls:
                try:
                    r = send('sepolia', 'RELAYER', reg, sig, *args, purpose=purpose, dry=dry, gas_floor=floor,
                             extra={'agent': name})
                    if r:
                        txs.append(r['tx'])
                except (Exception, wt.Refused) as e:
                    if isinstance(e, wt.Refused) and 'recorded as pending' in str(e):
                        raise
                    errors.append({'agent': name, 'call': sig, 'why': wt.redact(str(e))[:200]})
        except (Exception, wt.Refused) as e:
            if isinstance(e, wt.Refused) and 'recorded as pending' in str(e):
                raise
            errors.append({'agent': name, 'call': 'read', 'why': wt.redact(str(e))[:200]})
    return wt.log('mirror', kind='referee', dry=dry, seen=seen, txs=txs, **({'errors': errors} if errors else {}))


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
    reg, agent_list, quarantines = agents()
    wt.log('mirror', kind='start', dry=dry, boundTo=bound, threshold=THRESHOLD, multiplier=MULTIPLIER,
           every=MIRROR_EVERY, codeSha256=code_hash(), vaults=vault_list, registry=reg, agents=agent_list,
           keeperQuarantines=quarantines)
    last_m, last_grid = -10**9, -1
    while True:
        try:
            b = wt.block_number('sepolia')
            if b // GRID != last_grid:
                try:
                    keep_once(dry, vault_list)
                    if reg:  # after the keeper calls, so the referee reads a fresh reference and epoch
                        referee_once(dry, reg, agent_list, quarantines)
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
    # the referee pass: sync at the lag threshold, latchVoid while the chain shows no VOID latch, quarantine only when
    # the fleet allows it, and a failing agent never stops the next one
    voidblock = {2: 0}  # agent 2: VOID, not latched yet
    states = {1: (1, 0, 5, 0), 2: (5, 5, 5, SYNC_AT), 3: (4, 3, 5, 0), 4: (4, 1, 5, 0)}  # (status, reason, since, lag)

    def view(to, sig, aid):
        if int(aid) not in states:
            raise RuntimeError('cast call failed: HTTP 429')
        st, r, since, lag = states[int(aid)]
        if sig.startswith('warrant('):
            return [0] * 8 + [voidblock.get(int(aid), 0)] + [0] * 7
        return [st, r, since] if sig.startswith('status') else [0, lag]
    send = lambda chain, key, to, sig, *a, **k: sent.append(sig) or {'tx': '0x1'}
    for quarantines, want in ((False, ['sync(uint256,uint256)', 'latchVoid(uint256)']),
                              (True, ['sync(uint256,uint256)', 'latchVoid(uint256)', 'quarantine(uint256)'])):
        sent, logged = [], []
        try:
            wt.log = lambda agent, **o: logged.append(o) or o
            referee_once(False, 'REG', [('a', 1), ('b', 2), ('x', 9), ('c', 3), ('d', 4)], quarantines, send=send, view=view)
            assert sent == want, (quarantines, sent)
            assert logged[0]['errors'][0]['agent'] == 'x', logged
            # (e-m8) the latch tx landed but latched nothing (the owner restored the wallet in between): the next
            # pass still sees voidBlock 0 and tries again; once the chain shows a latch, it stops
            sent.clear()
            referee_once(False, 'REG', [('b', 2)], quarantines, send=send, view=view)
            assert sent == ['sync(uint256,uint256)', 'latchVoid(uint256)'], sent
            voidblock[2] = 123
            sent.clear()
            referee_once(False, 'REG', [('b', 2)], quarantines, send=send, view=view)
            assert sent == ['sync(uint256,uint256)'], sent
            voidblock[2] = 0
        finally:
            wt.log = real_log
    # (e-m7) the keeper flag accepts only the JSON literals
    import tempfile
    real_root = wt.ROOT
    for flag, ok in ((True, True), (False, True), ('false', False), (0, False), (None, False)):
        d = pathlib.Path(tempfile.mkdtemp())
        (d / 'agents').mkdir()
        (d / 'agents' / 'fleet.json').write_text(json.dumps({'sepolia': {'registry': '0xR', 'keeper': {'quarantine': flag},
                                                                        'curators': [{'name': 'k', 'agentId': 3}]}}))
        wt.ROOT = d
        try:
            got = agents()
            assert ok and got == ('0xR', [('k', 3)], flag), (flag, got)
        except wt.Refused:
            assert not ok, flag
        finally:
            wt.ROOT = real_root
    print('mirror selftest OK')


if __name__ == '__main__':
    a = sys.argv[1:]
    if '--selftest' in a:
        selftest()
    elif a[:1] == ['run']:
        run('--dry' in a, '--once' in a)
    else:
        print(__doc__)
