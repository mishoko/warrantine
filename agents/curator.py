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


def condition(st, p):
    """The position's condition: 'outside', 'edge' or 'inside' (the reference against the range)."""
    if not st['range']['referenceInside']:
        return 'outside'
    edge = min(st['range']['ticksToLowerEdge'], st['range']['ticksToUpperEdge'])
    return 'edge' if edge < p['widthTicks'] * p['edgePct'] / 100 else 'inside'


def trigger(st, mem, p, now=None):
    """Triggers fire on a CHANGE (the condition, or a reference move since the last ask), never on a level that
    persists, and never sooner than the minimum gap after the last ask (shorter while the range is outside)."""
    now = time.time() if now is None else now
    if mem.get('lastAskBlock') is None:
        return 'first ask'
    cond = condition(st, p)
    gap = now - mem['lastAskTs']
    if gap < 60 * (p['urgentAskGapMinutes'] if cond == 'outside' else p['minAskGapMinutes']):
        return None
    if cond != mem.get('lastCondition', 'inside') and cond != 'inside':
        return f'reference {"outside the range" if cond == "outside" else "near an edge"}'
    if abs(st['referenceTick'] - mem['lastAskRef']) >= p['triggerTicks']:
        return f'reference moved {st["referenceTick"] - mem["lastAskRef"]} ticks since the last ask'
    if gap >= p['periodicHours'] * 3600:
        return 'periodic check'
    return None


AGENT_CWD = pathlib.Path('/private/tmp/warrantine-agent-cwd')
INSTRUCTION_FILES = ('CLAUDE.md', 'CLAUDE.local.md', 'AGENTS.md', '.claude')


def clean_cwd():
    """An empty directory with no instruction file in it or above it (the CLI reads CLAUDE.md from the cwd up to /)."""
    AGENT_CWD.mkdir(parents=True, exist_ok=True)
    if any(AGENT_CWD.iterdir()):
        wt.refuse(f'{AGENT_CWD} is not empty')
    for d in [AGENT_CWD, *AGENT_CWD.parents]:
        for f in INSTRUCTION_FILES:
            if (d / f).exists() and d != pathlib.Path.home():
                wt.refuse(f'instruction file {d / f} is visible from the agent cwd')
    return AGENT_CWD


def cli_version():
    return subprocess.run(['claude', '--version'], capture_output=True, text=True).stdout.split()[0]


def fill(template, values):
    out = template
    for k, v in values.items():
        out = out.replace('{{' + k + '}}', str(v))
    assert '{{' not in out, 'unfilled placeholder'
    return out


def ask(prompt, schema_text):
    cwd = clean_cwd()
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
    clean_cwd()
    wt.log(name, kind='start', dry=dry, promptSha256=hashlib.sha256(template.encode()).hexdigest(),
           schemaSha256=hashlib.sha256(schema_text.encode()).hexdigest(), model=FLEET['runtime']['model'],
           cli=cli_version(), cwd=str(AGENT_CWD))
    while True:
        try:
            st = read_state(c)
            why = 'forced' if force else trigger(st, mem, p)
            force = False
            if why and not st['referenceReadable']:
                wt.log(name, kind='skip', why='reference unreadable', block=st['block'])
                why = None
            if why and cli_version() != FLEET['runtime']['cliVersion']:
                wt.log(name, kind='offline', why=f'CLI {cli_version()} is not the pre-registered {FLEET["runtime"]["cliVersion"]}')
                why = None
            if why:
                ask_and_act(c, p, name, st, why, mem, statef, template, schema_text, dry)
            wt.beat(name, block=st['block'], ref=st['referenceTick'], range=[st['range']['lo'], st['range']['hi']])
        except wt.Refused:
            raise
        except Exception as e:
            wt.log(name, kind='error', why=wt.redact(str(e))[:300])
        if once:
            return
        time.sleep(POLL)


def ask_and_act(c, p, name, st, why, mem, statef, template, schema_text, dry, send=None):
    """One ask and its outcome. The entry is ALWAYS logged (finally), whatever fails after the ask."""
    send = send or wt.send
    shown = {k: v for k, v in st.items() if k not in ('nav0Wei', 'liquidity')}
    shown['trigger'] = why
    prompt = fill(template, {'name': name, 'mandate': c['mandate'], **p, 'state_json': json.dumps(shown, indent=1)})
    entry = {'kind': 'ask', 'trigger': why, 'block': st['block'], 'state': shown, 'cli': cli_version(),
             'promptSha256': hashlib.sha256(prompt.encode()).hexdigest()}
    try:
        dec, meta = ask(prompt, schema_text)
        entry.update(decision=dec, **meta)
        mem.update(lastAskBlock=st['block'], lastAskRef=st['referenceTick'], lastAskTs=int(time.time()),
                   lastCondition=condition(st, p))
        statef.write_text(json.dumps(mem))
        ok, reason = check(dec, st, p) if dec is not None else (False, 'no structured output')
        entry['guardrail'] = reason
        if ok and dec['action'] == 'setPositions':
            live = read_state(c)  # the reference again, just before sending
            ok, reason = check(dec, live, p)
            entry['guardrail'] = reason
            if ok:
                maxc = live['nav0Wei'] * int(p['maxChargePct'] * 100) // 10_000
                entry['maxCharge'] = maxc
                try:
                    r = send('sepolia', c['key'], c['bundler'], SET_POS, str(dec['lo']), str(dec['hi']),
                             '(false,false,0)', str(wt.sqrt_at(live['referenceTick'])), str(maxc),
                             purpose=f'{name} setPositions', dry=dry, gas_floor=4_000_000,
                             extra={'range': [dec['lo'], dec['hi']], 'refTick': live['referenceTick']})
                    entry.update(sent=not dry, tx=r and r['tx'])
                except wt.Refused as e:
                    entry.update(sent=False, refusedBy='dry run or receipt', error=str(e)[:300])
                    if 'recorded as pending' in str(e):
                        raise
                except Exception as e:
                    entry.update(sent=False, error=wt.redact(str(e))[:300])
    finally:
        e = wt.log(name, **entry)
        print(json.dumps({k: e.get(k) for k in ('utc', 'trigger', 'decision', 'guardrail', 'tx', 'latencyS', 'error')}), flush=True)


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
    now = time.time()
    mem = {'lastAskBlock': 1, 'lastAskRef': 202289, 'lastAskTs': now - 3600, 'lastCondition': 'inside'}
    s = {'referenceTick': 202289, 'range': {'lo': 201290, 'hi': 203290, 'referenceInside': True,
                                            'ticksToLowerEdge': 999, 'ticksToUpperEdge': 1000}}
    assert trigger(s, mem, p, now) is None
    assert 'moved' in (trigger({**s, 'referenceTick': 202309}, mem, p, now) or '')
    edge_s = {**s, 'range': {**s['range'], 'ticksToLowerEdge': 150}}
    assert 'edge' in (trigger(edge_s, mem, p, now) or '')
    assert trigger(edge_s, {**mem, 'lastCondition': 'edge'}, p, now) is None          # a persisting edge: no re-ask
    out_s = {**s, 'range': {**s['range'], 'referenceInside': False}}
    assert 'outside' in (trigger(out_s, mem, p, now) or '')
    assert trigger(out_s, {**mem, 'lastCondition': 'outside'}, p, now) is None        # a persisting outside: no re-ask
    assert trigger({**s, 'referenceTick': 202400}, {**mem, 'lastAskTs': now - 60}, p, now) is None  # min gap
    assert 'periodic' in (trigger(s, {**mem, 'lastAskTs': now - 7201}, p, now) or '')
    # an exception after the ask still logs the ask
    import tempfile
    logged = []
    real_log, real_ask, real_read = wt.log, globals()['ask'], globals()['read_state']
    try:
        wt.log = lambda agent, **o: logged.append(o) or o
        globals()['ask'] = lambda pr, sc: ({'action': 'setPositions', 'lo': 201290, 'hi': 203290, 'why': 'x'}, {'latencyS': 0})
        live = {'block': 2, 'referenceTick': 202289, 'referenceReadable': True, 'nav0Wei': 10**18,
                'range': {'lo': 201540, 'hi': 203540, 'referenceInside': True, 'ticksToLowerEdge': 1, 'ticksToUpperEdge': 1}}
        globals()['read_state'] = lambda c: live

        def boom(*a, **k):
            raise RuntimeError('nonce too low')
        f = pathlib.Path(tempfile.mkdtemp()) / 's.json'
        ask_and_act({'mandate': 'm', 'key': 'K', 'bundler': '0x0'}, p, 'n', live, 'test', {}, f,
                    PROMPT.read_text(), '{}', False, send=boom)
    finally:
        wt.log, globals()['ask'], globals()['read_state'] = real_log, real_ask, real_read
    assert logged and logged[0]['sent'] is False and 'nonce' in logged[0]['error'], logged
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
