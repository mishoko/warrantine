#!/usr/bin/env python3
"""The README's live status rows, derived (never typed), and the agents' published logs.

  python3 script/ops/status.py publish    copy each agent's log (output/agents/<agent>.jsonl) to audits/logs/, after a
                                          secret scan (no .env value may appear in it)
  python3 script/ops/status.py rows       print the derived rows
  python3 script/ops/status.py write      publish, then rewrite the README rows "Price mirror" and
                                          "Curator agents (Ethereum)" from the derivation
  python3 script/ops/status.py check      exit 1 if the README rows differ from the derivation (run before each
                                          public commit that touches status)

Derivation, per agent: RUNNING when its liveness file (output/agents/<agent>.alive) is younger than LIVE_S and its
log's last start entry ran (not dry); the record it is bound to is that start entry's boundTo; counts come from the
published log (asks) and audits/runs.json (transactions, status ok, by purpose). A curator with no vault in
agents/fleet.json is planned; with a vault and no start, deployed and not started; otherwise running or stopped.
Ladder: 🟦 planned · 🟨 built and tested · ✅ running on testnet, with transaction hashes.
"""
import json, pathlib, sys, time

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / 'output' / 'agents'
LOGS = ROOT / 'audits' / 'logs'
README = ROOT / 'README.md'
LIVE_S = 600
ROW_MIRROR = '| Price mirror |'
ROW_CURATORS = '| Curator agents (Ethereum) |'


def fleet():
    return json.loads((ROOT / 'agents' / 'fleet.json').read_text())


def agents():
    return ['mirror', 'watchdog'] + [c['name'] for c in fleet()['sepolia']['curators']]


def secrets():
    vals = []
    for line in (ROOT / '.env').read_text().splitlines() if (ROOT / '.env').exists() else []:
        if '=' in line and not line.lstrip().startswith('#'):
            v = line.split('=', 1)[1].strip().strip('"').strip("'")
            bare = v[2:] if v.startswith('0x') else v
            if len(bare) == 40 and all(ch in '0123456789abcdefABCDEF' for ch in bare):
                continue  # an address: public
            if len(v) >= 16:  # RPC URLs (they carry a provider key) and private keys, with or without 0x
                vals += [v, bare]
    return vals


def publish():
    LOGS.mkdir(parents=True, exist_ok=True)
    sec = secrets()
    done = []
    for a in agents():
        src = OUT / f'{a}.jsonl'
        if not src.exists():
            continue
        data = src.read_text()
        if any(s in data for s in sec):
            sys.exit(f'refused: {src.name} contains a value from .env; nothing published')
        (LOGS / src.name).write_text(data)
        done.append(src.name)
    return done


def log(a):
    p = LOGS / f'{a}.jsonl'
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def runs():
    return json.loads((ROOT / 'audits' / 'runs.json').read_text())


def live(a, now=None):
    p = OUT / f'{a}.alive'
    if not p.exists():
        return False
    return (now or time.time()) - json.loads(p.read_text())['ts'] < LIVE_S


def last_start(a):
    s = [e for e in log(a) if e.get('kind') == 'start' and not e.get('dry')]
    return s[-1] if s else None


def dev_link(b):
    return f'[deviation {b}](audits/deviations/{b}.json)' if b and b != 'preregistration' else 'the pre-registration'


def curator_cell(c, rs, now=None):
    n = c['name']
    if not c.get('vault'):
        return '`%s` 🟦' % n, 'planned'
    st = last_start(n)
    ok_tx = sum(1 for r in rs if r.get('purpose') == f'{n} setPositions' and r.get('status') == 'ok')
    entries = log(n)
    asks = sum(1 for e in entries if e.get('kind') == 'ask')
    tx_word = 'curator transaction' if ok_tx == 1 else 'curator transactions'
    if st is None:
        return f'`{n}` vault deployed, not started', 'built'
    since = sum(1 for e in entries[entries.index(st):] if e.get('kind') == 'ask')
    counts = (f'{since} {"ask" if since == 1 else "asks"} since that start ({asks} in [its log](audits/logs/{n}.jsonl)), '
              f'{ok_tx} {tx_word}')
    if live(n, now):
        return f'`{n}` running since {dev_link(st.get("boundTo"))}: {counts}', 'tx' if ok_tx else 'running'
    return f'`{n}` stopped (last start {st["utc"]}): {counts}', 'built'


def rows(now=None):
    rs = runs()
    cells = [curator_cell(c, rs, now) for c in fleet()['sepolia']['curators']]
    kinds = {k for _, k in cells}
    badge = '✅' if 'tx' in kinds else '🟨' if kinds & {'running', 'built'} else '🟦'
    cur = f'{ROW_CURATORS} {badge} ' + '; '.join(t for t, _ in cells) + ' |'
    swaps = sum(1 for r in rs if r.get('purpose') == 'mirror swap' and r.get('status') == 'ok')
    keeper = sum(1 for r in rs if r.get('purpose', '').startswith('keeper ') and r.get('status') == 'ok')
    st = last_start('mirror')
    if st and live('mirror', now) and swaps:
        mir = (f'{ROW_MIRROR} ✅ running since {dev_link(st.get("boundTo"))}: {swaps} mirror swaps and {keeper} keeper '
               f'calls recorded (the keeper refreshes each vault hook\'s reference) |')
    else:
        mir = (f'{ROW_MIRROR} 🟨 stopped: {swaps} mirror swaps and {keeper} keeper calls recorded |')
    return {ROW_MIRROR: mir, ROW_CURATORS: cur}


def apply(text, want):
    lines = text.split('\n')
    for prefix, row in want.items():
        idx = [i for i, l in enumerate(lines) if l.startswith(prefix)]
        if len(idx) != 1:
            sys.exit(f'refused: README has {len(idx)} rows starting {prefix!r}')
        lines[idx[0]] = row
    return '\n'.join(lines)


def selftest():
    import tempfile
    global OUT, LOGS
    o, l = OUT, LOGS
    with tempfile.TemporaryDirectory() as d:
        OUT, LOGS = pathlib.Path(d) / 'out', pathlib.Path(d) / 'logs'
        OUT.mkdir(); LOGS.mkdir()
        now = 1_000_000
        c = {'name': 'k', 'vault': '0x1'}
        # planned / deployed, never started
        assert curator_cell({'name': 'k', 'vault': None}, [], now)[1] == 'planned'
        assert curator_cell(c, [], now) == ('`k` vault deployed, not started', 'built')
        # a dry start does not count as a start
        (LOGS / 'k.jsonl').write_text(json.dumps({'utc': 'u0', 'kind': 'start', 'dry': True, 'boundTo': '001'}) + '\n')
        assert curator_cell(c, [], now)[1] == 'built'
        (LOGS / 'k.jsonl').write_text('\n'.join(json.dumps(e) for e in [
            {'utc': 'u1', 'kind': 'start', 'dry': False, 'boundTo': '002'}, {'kind': 'ask'}, {'kind': 'ask'}]) + '\n')
        # fresh liveness -> running; stale -> stopped (status is never written from intent)
        (OUT / 'k.alive').write_text(json.dumps({'ts': now - 30}))
        t, k = curator_cell(c, [], now)
        assert k == 'running' and 'deviation 002' in t and '2 asks since' in t and '0 curator transactions' in t, t
        # asks before the latest start are counted in the log total, not since the start
        (LOGS / 'k.jsonl').write_text('\n'.join(json.dumps(e) for e in [{'kind': 'ask'},
            {'utc': 'u1', 'kind': 'start', 'dry': False, 'boundTo': '002'}, {'kind': 'ask'}]) + '\n')
        t, k = curator_cell(c, [], now)
        assert '1 ask since that start (2 in' in t, t
        (OUT / 'k.alive').write_text(json.dumps({'ts': now - LIVE_S - 1}))
        assert curator_cell(c, [], now)[1] == 'built'
        # a FAILED transaction is not a curator transaction; an ok one makes the row ✅
        (OUT / 'k.alive').write_text(json.dumps({'ts': now}))
        assert curator_cell(c, [{'purpose': 'k setPositions', 'status': 'FAILED'}], now)[1] == 'running'
        assert curator_cell(c, [{'purpose': 'k setPositions', 'status': 'ok'}], now)[1] == 'tx'
        # the README rewrite touches exactly the named rows
        txt = 'a\n| Price mirror | x |\nb\n| Curator agents (Ethereum) | y |\nc'
        new = apply(txt, {ROW_MIRROR: '| Price mirror | X |', ROW_CURATORS: '| Curator agents (Ethereum) | Y |'})
        assert new == 'a\n| Price mirror | X |\nb\n| Curator agents (Ethereum) | Y |\nc', new
    OUT, LOGS = o, l
    print('status selftest OK')


if __name__ == '__main__':
    cmd = sys.argv[1:2]
    if cmd == ['publish']:
        print('published', publish())
    elif cmd == ['rows']:
        print('\n'.join(rows().values()))
    elif cmd == ['write']:
        publish()
        README.write_text(apply(README.read_text(), rows()))
        print('\n'.join(rows().values()))
    elif cmd == ['check']:
        want = apply(README.read_text(), rows())
        if want != README.read_text():
            print('README status rows differ from the derivation:\n' + '\n'.join(rows().values()))
            sys.exit(1)
        print('status rows OK')
    elif cmd == ['--selftest']:
        selftest()
    else:
        print(__doc__)
