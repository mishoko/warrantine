#!/usr/bin/env python3
"""A Sepolia curator (spec §5): a Claude model, asked only when something changed, managing one Touchstone vault
through its CuratorBundler. Every ask and every outcome is logged and published.

  python3 agents/curator.py run NAME [--dry] [--once] [--force-ask]
  python3 agents/curator.py --selftest

Loop (every POLL seconds): read the vault's state; ask the model if a trigger holds (the reference moved
`triggerTicks` or more since the last ask, the reference is within `edgePct`% of the range width from an edge, it is
outside the range, or `periodicHours` passed); validate the decision; send.

Guardrails, in order (a refused decision sends nothing and is logged with its reason):
 1. the schema (enforced by the CLI, re-checked here): action in {noop, setPositions};
 2. noop sends nothing;
 3. setPositions: hi − lo == widthTicks, both multiples of tickSpacing, the LIVE reference (read again just before
    sending) inside [lo, hi), and a range different from the current one;
 4. maxCharge = maxChargePct of the vault's NAV (the vault reverts `MaxCharge` above it);
 5. the eth_call dry run of the exact call (the vault's own cooldown, fence, width and markout rules).
The call is `bundler.setPositions(lo, hi, (false,false,0), moveTo = sqrt(live reference), maxCharge)`: the vault
removes its position first, so the move re-aligns spot across an empty pool at no cost, as Touchstone intends when
no third party arbitrages.

Keys: the curator's keystore (fleet.json `key`). Logs: output/agents/<name>.jsonl (decisions, published);
liveness output/agents/<name>.alive; ask state output/agents/<name>.state.json.
"""
import hashlib, json, os, subprocess, sys, time, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import wt  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
FLEET = json.loads((HERE / 'fleet.json').read_text())
PROMPT = HERE / 'prompts' / 'sepolia-curator.md'
SCHEMA = HERE / 'schemas' / 'sepolia-curator.json'
OBS = 'obs()((int24,int24,int24,uint40,bool,uint8,bool,bool,uint64,uint64,uint64,uint32,uint32,uint40,uint64,uint32,uint32))'
SET_POS = 'setPositions(int24,int24,(bool,bool,uint128),uint160,uint256)'
SLOT_IDLE, SLOT_L, SLOT_NAV0, SLOT_BANK, RING = 5, 6, 7, 11, 5
POLL = 60
MODES = {0: 'NORMAL', 1: 'PAUSED', 2: 'EXITED'}


def s24(x):
    return x - (1 << 24) if x >= (1 << 23) else x


def slot(vault, k, block):
    return int(wt.cast('sepolia', 'call', vault, 'extsload(bytes32)(bytes32)', '0x%064x' % k, block=block), 16)


def read_state(c, block=None):
    b = block or wt.block_number('sepolia')
    o = wt.call('sepolia', c['hook'], OBS, block=b)[0]
    o = o if isinstance(o, list) else json.loads(o) if isinstance(o, str) and o.startswith('[') else o
    ok, ref = wt.call('sepolia', c['hook'], 'tryRef()(bool,int24)', block=b)
    idle, lw, nav, bank1, bank3 = (slot(c['vault'], k, b) for k in (SLOT_IDLE, SLOT_L, SLOT_NAV0, SLOT_BANK + RING + 1, SLOT_BANK + RING + 3))
    lo, hi = s24((lw >> 128) & 0xFFFFFF), s24((lw >> 152) & 0xFFFFFF)
    ref = wt.to_int(ref)
    return {
        'block': b,
        'referenceReadable': bool(ok),
        'referenceTick': ref,
        'referenceEthUsd': round(1e12 / (1.0001 ** ref), 2),
        'spotTick': wt.to_int(o[1]),
        'range': {'lo': lo, 'hi': hi, 'referenceInside': lo <= ref < hi,
                  'ticksToLowerEdge': ref - lo, 'ticksToUpperEdge': hi - 1 - ref},
        'liquidity': lw & ((1 << 128) - 1),
        'idle': {'mUSDC': (idle & ((1 << 128) - 1)) / 1e6, 'mWETH': (idle >> 128) / 1e18},
        'navMWETH': (nav & ((1 << 128) - 1)) / 1e18, 'nav0Wei': nav & ((1 << 128) - 1),
        'licence': {'breachesLatched': wt.to_int(o[11]), 'breachesPending': wt.to_int(o[12]),
                    'observedOutOfRangeBlocks': wt.to_int(o[10]), 'referenceFresh': bool(o[4]),
                    'vaultMode': MODES.get((bank3 >> 32) & 0xFF, 'UNKNOWN'), 'bondShares': bank1 & ((1 << 128) - 1)},
    }


def trigger(st, mem, p):
    if mem.get('lastAskBlock') is None:
        return 'first ask'
    if not st['range']['referenceInside']:
        return 'reference outside the range'
    edge = min(st['range']['ticksToLowerEdge'], st['range']['ticksToUpperEdge'])
    if edge < p['widthTicks'] * p['edgePct'] / 100:
        return f'reference {edge} ticks from an edge'
    if abs(st['referenceTick'] - mem['lastAskRef']) >= p['triggerTicks']:
        return f'reference moved {st["referenceTick"] - mem["lastAskRef"]} ticks since the last ask'
    if time.time() - mem['lastAskTs'] >= p['periodicHours'] * 3600:
        return 'periodic check'
    return None


def fill(template, values):
    out = template
    for k, v in values.items():
        out = out.replace('{{' + k + '}}', str(v))
    assert '{{' not in out, 'unfilled placeholder'
    return out


def ask(prompt, schema_text):
    cwd = wt.OUT / 'cwd'
    cwd.mkdir(parents=True, exist_ok=True)
    rt = FLEET['runtime']
    cmd = ['claude', '-p', '--model', rt['model'], '--output-format', 'json', '--json-schema', schema_text,
           '--tools', '', '--strict-mcp-config', '--no-session-persistence', '--setting-sources', 'project', prompt]
    t0 = time.time()
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, env={**os.environ, **rt['env']}, timeout=300)
    dt_s = round(time.time() - t0, 1)
    try:
        j = json.loads(r.stdout)
    except json.JSONDecodeError:
        return None, {'latencyS': dt_s, 'error': (r.stderr or r.stdout)[-300:]}
    used = sorted((j.get('modelUsage') or {}).keys())
    meta = {'latencyS': dt_s, 'isError': j.get('is_error'), 'modelsUsed': used, 'stopReason': j.get('stop_reason'),
            'outputTokens': (j.get('usage') or {}).get('output_tokens')}
    if used != [rt['model']]:
        meta['error'] = f'answered by {used}, not the pre-registered {rt["model"]}: decision discarded'
        return None, meta
    return j.get('structured_output'), meta


def check(dec, st, p):
    """The guardrails 1-3 (pure). Returns (ok, reason)."""
    if not isinstance(dec, dict) or set(dec) != {'action', 'lo', 'hi', 'why'}:
        return False, 'schema: wrong keys'
    if dec['action'] not in ('noop', 'setPositions'):
        return False, 'schema: unknown action'
    if not all(isinstance(dec[k], int) and not isinstance(dec[k], bool) for k in ('lo', 'hi')):
        return False, 'schema: lo/hi not integers'
    if dec['action'] == 'noop':
        return True, 'noop'
    lo, hi = dec['lo'], dec['hi']
    if hi - lo != p['widthTicks']:
        return False, f'width {hi - lo} != {p["widthTicks"]}'
    if lo % p['tickSpacing'] or hi % p['tickSpacing']:
        return False, 'not aligned to the tick spacing'
    if not (lo <= st['referenceTick'] < hi):
        return False, 'the live reference is outside [lo, hi)'
    if (lo, hi) == (st['range']['lo'], st['range']['hi']):
        return False, 'same range as now (a noop)'
    return True, 'ok'


def run(name, dry, once, force):
    wt.load_env()
    c = next(x for x in FLEET['sepolia']['curators'] if x['name'] == name)
    if not c['vault']:
        wt.refuse(f'{name} has no vault yet')
    if wt.call('sepolia', c['bundler'], 'OWNER()(address)')[0].lower() != wt.address(c['key']).lower():
        wt.refuse(f'the {c["key"]} key is not the bundler OWNER')
    p = FLEET['sepolia']['params']
    template, schema_text = PROMPT.read_text(), SCHEMA.read_text()
    statef = wt.OUT / f'{name}.state.json'
    mem = json.loads(statef.read_text()) if statef.exists() else {}
    wt.log(name, kind='start', dry=dry, promptSha256=hashlib.sha256(template.encode()).hexdigest(),
           schemaSha256=hashlib.sha256(schema_text.encode()).hexdigest(), model=FLEET['runtime']['model'],
           cli=subprocess.run(['claude', '--version'], capture_output=True, text=True).stdout.strip())
    while True:
        try:
            st = read_state(c)
            why = 'forced' if force else trigger(st, mem, p)
            force = False
            if why:
                shown = {k: v for k, v in st.items() if k not in ('nav0Wei', 'liquidity')}
                shown['trigger'] = why
                prompt = fill(template, {'name': name, 'mandate': c['mandate'], **p, 'state_json': json.dumps(shown, indent=1)})
                dec, meta = ask(prompt, schema_text)
                mem.update(lastAskBlock=st['block'], lastAskRef=st['referenceTick'], lastAskTs=int(time.time()))
                statef.write_text(json.dumps(mem))
                entry = {'kind': 'ask', 'trigger': why, 'block': st['block'], 'state': shown, 'decision': dec,
                         'promptSha256': hashlib.sha256(prompt.encode()).hexdigest(), **meta}
                ok, reason = check(dec, st, p) if dec is not None else (False, 'no structured output')
                entry['guardrail'] = reason
                if ok and dec['action'] == 'setPositions':
                    live = read_state(c)  # the reference again, just before sending
                    ok, reason = check(dec, live, p)
                    entry['guardrail'] = reason
                    if ok:
                        maxc = live['nav0Wei'] * int(p['maxChargePct'] * 100) // 10_000
                        try:
                            r = wt.send('sepolia', c['key'], c['bundler'], SET_POS, str(dec['lo']), str(dec['hi']),
                                        '(false,false,0)', str(wt.sqrt_at(live['referenceTick'])), str(maxc),
                                        purpose=f'{name} setPositions', dry=dry, gas_floor=4_000_000,
                                        extra={'range': [dec['lo'], dec['hi']], 'refTick': live['referenceTick']})
                            entry.update(sent=not dry, tx=r and r['tx'], maxCharge=maxc)
                        except wt.Refused as e:
                            entry.update(sent=False, refusedBy='dry run or receipt', error=str(e)[:300])
                            if 'recorded as pending' in str(e):
                                wt.log(name, **entry)
                                raise
                e = wt.log(name, **entry)
                print(json.dumps({k: e.get(k) for k in ('utc', 'trigger', 'decision', 'guardrail', 'tx', 'latencyS')}), flush=True)
            wt.beat(name, block=st['block'], ref=st['referenceTick'], range=[st['range']['lo'], st['range']['hi']])
        except wt.Refused:
            raise
        except Exception as e:
            wt.log(name, kind='error', why=wt.redact(str(e))[:300])
        if once:
            return
        time.sleep(POLL)


def selftest():
    p = FLEET['sepolia']['params']
    st = {'referenceTick': 202289, 'range': {'lo': 201540, 'hi': 203540}}
    good = {'action': 'setPositions', 'lo': 201290, 'hi': 203290, 'why': 'x'}
    assert check(good, st, p) == (True, 'ok')
    assert check({**good, 'hi': 203300}, st, p)[0] is False                       # width
    assert check({**good, 'lo': 201295, 'hi': 203295}, st, p)[0] is False         # alignment
    assert check({**good, 'lo': 199000, 'hi': 201000}, st, p)[0] is False         # reference outside
    assert check({**good, 'lo': 201540, 'hi': 203540}, st, p)[0] is False         # same range
    assert check({**good, 'action': 'rebalanceSwap'}, st, p)[0] is False          # cut action
    assert check({**good, 'extra': 1}, st, p)[0] is False                         # schema
    assert check({**good, 'lo': True}, st, p)[0] is False                         # bool is not an int here
    assert check({'action': 'noop', 'lo': 0, 'hi': 0, 'why': 'x'}, st, p) == (True, 'noop')
    mem = {'lastAskBlock': 1, 'lastAskRef': 202289, 'lastAskTs': time.time()}
    s = {'referenceTick': 202289, 'range': {'lo': 201290, 'hi': 203290, 'referenceInside': True,
                                            'ticksToLowerEdge': 999, 'ticksToUpperEdge': 1000}}
    assert trigger(s, mem, p) is None
    assert 'moved' in trigger({**s, 'referenceTick': 202309}, mem, p)
    assert 'edge' in trigger({**s, 'range': {**s['range'], 'ticksToLowerEdge': 150}}, mem, p)
    assert 'outside' in trigger({**s, 'range': {**s['range'], 'referenceInside': False}}, mem, p)
    assert 'periodic' in trigger(s, {**mem, 'lastAskTs': time.time() - 7201}, p)
    fill(PROMPT.read_text(), {'name': 'n', 'mandate': 'm', **p, 'state_json': '{}'})
    print('curator selftest OK')


if __name__ == '__main__':
    a = sys.argv[1:]
    if '--selftest' in a:
        selftest()
    elif a[:1] == ['run'] and len(a) >= 2:
        run(a[1], '--dry' in a, '--once' in a, '--force-ask' in a)
    else:
        print(__doc__)
