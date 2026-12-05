#!/usr/bin/env python3
"""The README's live status rows, derived (never typed), and the agents' published logs.

  python3 script/ops/status.py publish    copy each agent's log (output/agents/<agent>.jsonl) to audits/logs/, after a
                                          secret scan (no .env value may appear in it)
  python3 script/ops/status.py rows       print the derived rows
  python3 script/ops/status.py write      publish, then rewrite the README rows "Price mirror", "Curator agents
                                          (Ethereum)", the registry row and the Hedera fund row from the derivation
  python3 script/ops/status.py check      exit 1 if the README rows differ from the derivation (run before each
                                          public commit that touches status)

Derivation, per agent: RUNNING only when the last lifecycle entry in its log (start or stopped, dry or not) is a real
start, its liveness file (output/agents/<agent>.alive) is younger than LIVE_S and written after that start, and the
operator's pid file (output/agents/pids) names a live process running exactly that agent; the record it is bound to
is that start entry's boundTo; counts come from the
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
ROW_REGISTRY = '| WarrantCore + WarrantRegistry (Ethereum) |'
ROW_HFUND = '| Swap venue, fund and scheduled checks (Hedera) |'


def fleet():
    return json.loads((ROOT / 'agents' / 'fleet.json').read_text())


def agents():
    h = fleet()['hedera']  # every agent run is published, the Hedera agents too (deviation 004)
    return ['mirror', 'watchdog'] + [c['name'] for c in fleet()['sepolia']['curators']] + \
        [c['name'] for c in h['curators']] + [h['allocator']['name'], 'hwatchdog']


def secrets():
    vals = []
    for line in (ROOT / '.env').read_text().splitlines() if (ROOT / '.env').exists() else []:
        if '=' in line and not line.lstrip().startswith('#'):
            v = line.split('=', 1)[1].strip().strip('"').strip("'")
            bare = v[2:] if v.startswith('0x') else v
            if len(bare) == 40 and all(ch in '0123456789abcdefABCDEF' for ch in bare):
                continue  # an address: public
            if len(v) >= 16:  # RPC URLs (they carry a provider key) and private keys, with or without 0x
                vals += [v.lower(), bare.lower()]
                if '://' in v:  # a provider key alone (in a path or query segment) is a secret too
                    import re
                    vals += [seg.lower() for seg in re.split(r'[/?&=:]', v.split('://', 1)[1]) if len(seg) >= 16]
    return vals


def publish():
    LOGS.mkdir(parents=True, exist_ok=True)
    sec = secrets()
    done = []
    if any(s in (ROOT / 'audits' / 'runs.json').read_text().lower() for s in sec):
        sys.exit('refused: audits/runs.json contains a value from .env')
    for a in agents():
        src = OUT / f'{a}.jsonl'
        if not src.exists():
            continue
        data = src.read_text()
        if any(s in data.lower() for s in sec):
            sys.exit(f'refused: {src.name} contains a value from .env; nothing published')
        (LOGS / src.name).write_text(data)
        done.append(src.name)
    return done


def log(a):
    p = LOGS / f'{a}.jsonl'
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def runs():
    return json.loads((ROOT / 'audits' / 'runs.json').read_text())


def utc_ts(u):
    import datetime as dt
    return dt.datetime.strptime(u, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc).timestamp()


def pid_alive(a):
    """The agent's own liveness file names its pid (deviation 003 on); before that, the operator's pid file
    (output/agents/pids, `<agent> <pid>` lines). Either way the pid must be a live process running this agent."""
    import subprocess
    cands = []
    f = OUT / f'{a}.alive'
    try:
        pid = json.loads(f.read_text()).get('pid') if f.exists() else None
    except ValueError:
        pid = None
    if isinstance(pid, int):
        cands.append([a, str(pid)])
    p = OUT / 'pids'
    if not cands and p.exists():
        cands = [line.split() for line in p.read_text().splitlines()]
    for parts in cands:
        if len(parts) == 2 and parts[0] == a:
            r = subprocess.run(['ps', '-o', 'command=', '-p', parts[1]], capture_output=True, text=True)
            cmd = r.stdout.strip()
            want = {'mirror': 'agents/mirror.py', 'watchdog': 'agents/watchdog.py'}.get(a, f'agents/curator.py run {a}')
            toks = cmd.split()
            return r.returncode == 0 and (want in cmd) and any(t.endswith(want.split()[0]) for t in toks) and (
                a in ('mirror', 'watchdog') or toks[-1] == a or f'run {a} ' in cmd + ' ')
    return False


PID_ALIVE = pid_alive


def last_start(a):
    s = [e for e in log(a) if e.get('kind') == 'start' and not e.get('dry')]
    return s[-1] if s else None


def running(a, now=None):
    """Running only if the LAST lifecycle entry (start or stopped, dry or not) is a real start, the liveness file is
    fresh and written after that start, and the pid file names a live process for the agent."""
    life = [e for e in log(a) if e.get('kind') in ('start', 'stopped')]
    if not life or life[-1].get('kind') != 'start' or life[-1].get('dry'):
        return False
    p = OUT / f'{a}.alive'
    if not p.exists():
        return False
    ts = json.loads(p.read_text())['ts']
    return (now or time.time()) - ts < LIVE_S and ts >= utc_ts(life[-1]['utc']) and PID_ALIVE(a)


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
    tx_word = 'setPositions transaction' if ok_tx == 1 else 'setPositions transactions'
    if st is None:
        return f'`{n}` vault deployed, not started', 'built'
    since = sum(1 for e in entries[entries.index(st):] if e.get('kind') == 'ask')
    counts = (f'{since} {"ask" if since == 1 else "asks"} since that start ({asks} in [its log](audits/logs/{n}.jsonl)), '
              f'{ok_tx} {tx_word}')
    q = [r for r in rs if r.get('purpose') == 'referee quarantine' and r.get('agent') == n and r.get('status') == 'ok']
    if q:  # the licence outcome, from the recorded quarantine transaction (public review s10 M1)
        counts += f'; quarantined in block {q[-1]["block"]:,} (tx `{q[-1]["tx"][:10]}…`), its process still asks'
    if running(n, now):
        return f'`{n}` running since {dev_link(st.get("boundTo"))}: {counts}', 'tx' if ok_tx else 'running'
    return f'`{n}` stopped (last start {st["utc"]}): {counts}', 'built'


def registry_row(dep=None, rs=None):
    """The registry row from public records only: deployments/sepolia.json `registry` and its deploy and bind
    transactions landed in audits/runs.json. None until a deploy is recorded (the README row is then left as it is)."""
    dep = dep if dep is not None else json.loads((ROOT / 'deployments' / 'sepolia.json').read_text()).get('registry')
    rs = rs if rs is not None else runs()
    ok = lambda purpose, tx: any(r.get('purpose') == purpose and r.get('tx') == tx and r.get('status') == 'ok' for r in rs)
    if not dep or not ok('003 WarrantRegistry deploy', dep.get('deploy_tx')):
        return None
    bound = [(n, a['agentId']) for n, a in dep.get('agents', {}).items() if ok(f'003 {n} bind', a.get('bind_tx'))]
    names = ', '.join(f'`{n}` (ERC-8004 agent {i})' for n, i in bound)
    return (f"{ROW_REGISTRY} ✅ deployed at `{dep['address']}` ([deployments/sepolia.json](deployments/sepolia.json)) "
            f"under {dev_link('003')}; {len(bound)} agent{'' if len(bound) == 1 else 's'} bound under the pre-registered terms, each by its own key"
            + (f': {names}' if bound else '') + ' |')


def hfund_row(dep=None, gh=None, names=None):
    """The Hedera fund row from public records only: audits/gf/deploy.json (addresses, the first scheduled run) and
    audits/gf/gh.json (every scheduled run paid by the clock and the allocations, written by gh_evidence.py). None
    until the deploy is recorded (the README row is then left as it is)."""
    gf = ROOT / 'audits' / 'gf'
    dep = dep if dep is not None else (json.loads((gf / 'deploy.json').read_text()) if (gf / 'deploy.json').exists() else {})
    gh = gh if gh is not None else (json.loads((gf / 'gh.json').read_text()) if (gf / 'gh.json').exists() else {})
    names = names if names is not None else {c['agentId']: c['name'] for c in fleet()['hedera']['curators']}
    ad = dep.get('addresses') or {}
    if not all(ad.get(k) for k in ('fund', 'venue', 'clock')):
        return None
    head = (f"{ROW_HFUND} ✅ fund `{ad['fund']}`, venue `{ad['venue']}`, scheduled clock `{ad['clock']}` "
            f"([audits/gf/deploy.json](audits/gf/deploy.json))")
    runs_ = [r for r in gh.get('scheduledRuns') or [] if r.get('checkpointRan')]  # ghe-1: the fund's Checked
    if not runs_:
        cr = dep.get('clockRun') or {}
        if cr.get('result') != 'SUCCESS':
            return head + ' |'
        return head + (f"; the clock's first scheduled check ran on its own (Hedera transaction "
                       f"`{cr['transaction_id']}`, SUCCESS) |")
    n = len(runs_)
    out = head + (f"; {n} scheduled {'check' if n == 1 else 'checks'} ran on their own by {gh['utc']}, each paid by "
                  f"the clock ([audits/gf/gh.json](audits/gf/gh.json)), the first in tx `{runs_[0]['hash'][:10]}…`")
    al = [r for r in runs_ if r.get('allocated')]
    if al:
        r = al[0]
        usd = sum(x['usd'] for x in r['allocated'])
        w = r['basis']['weightsBps']
        ids = gh['agentIds']
        split = ', '.join(f"`{names.get(i, i)}` {x / 1e6:g}" for i, x in
                          ((x['agentId'], x['usd']) for x in r['allocated']))
        b = r['basis']
        capped = any(x['usd'] < b['base'] * b['weightsBps'][ids.index(x['agentId'])] // 10_000
                     for x in r['allocated'] if x['agentId'] in ids)
        of = f" of {b['base'] / 1e6:g} tUSD" + (f", each agent's share capped at {gh['cap'] / 1e6:g} tUSD" if capped else '')
        out += (f"; the first capital allocation, {usd / 1e6:g} tUSD{of}, by the Claude allocator's weights "
                f"({'/'.join(str(b) for b in w)} bps for {', '.join(f'`{names.get(i, i)}`' for i in ids)}, set in tx "
                f"`{r['basis']['weightsFrom']['tx'][:10]}…`), ran in the scheduled check of {r['utc']} "
                f"(tx `{r['hash'][:10]}…`, block {r['block']:,}): {split} tUSD")
    return out + ' |'


def rows(now=None):
    rs = runs()
    cells = [curator_cell(c, rs, now) for c in fleet()['sepolia']['curators']]
    kinds = {k for _, k in cells}
    badge = '✅' if 'tx' in kinds else '🟨' if kinds & {'running', 'built'} else '🟦'
    cur = f'{ROW_CURATORS} {badge} ' + '; '.join(t for t, _ in cells) + ' |'
    swaps = sum(1 for r in rs if r.get('purpose') == 'mirror swap' and r.get('status') == 'ok')
    keeper = sum(1 for r in rs if r.get('purpose', '').startswith('keeper ') and r.get('status') == 'ok')
    st = last_start('mirror')
    total = (f'{swaps} mirror swaps and {keeper} keeper calls recorded in total (the keeper refreshes each vault '
             f'hook\'s reference)')
    if st and running('mirror', now):
        mir = f'{ROW_MIRROR} {"✅" if swaps else "🟨"} running since {dev_link(st.get("boundTo"))}: {total} |'
    else:
        mir = f'{ROW_MIRROR} 🟨 stopped: {total} |'
    out = {ROW_MIRROR: mir, ROW_CURATORS: cur}
    reg = registry_row()
    if reg:
        out[ROW_REGISTRY] = reg
    hf = hfund_row()
    if hf:
        out[ROW_HFUND] = hf
    return out


def apply(text, want):
    lines = text.split('\n')
    for prefix, row in want.items():
        idx = [i for i, l in enumerate(lines) if l.startswith(prefix)]
        if len(idx) != 1:
            sys.exit(f'refused: README has {len(idx)} rows starting {prefix!r}')
        lines[idx[0]] = row
    return '\n'.join(lines)


def selftest_registry_row():
    d = {'address': '0xR', 'deploy_tx': '0xd', 'agents': {'kestrel': {'agentId': 7, 'bind_tx': '0xb1'},
                                                         'magpie': {'agentId': 8, 'bind_tx': '0xb2'}}}
    ok = lambda p, t: {'purpose': p, 'tx': t, 'status': 'ok'}
    assert registry_row(d, []) is None, 'no recorded deploy: no row'
    assert registry_row(None or {}, [ok('003 WarrantRegistry deploy', '0xd')]) is None
    r = registry_row(d, [ok('003 WarrantRegistry deploy', '0xd'), ok('003 kestrel bind', '0xb1'),
                         dict(ok('003 magpie bind', '0xb2'), status='pending')])
    assert '✅' in r and '1 agent bound' in r and 'kestrel' in r and 'magpie' not in r, r


def selftest_hfund_row():
    dep = {'addresses': {'fund': '0xF', 'venue': '0xV', 'clock': '0xC'},
           'clockRun': {'result': 'SUCCESS', 'transaction_id': '0.0.1-2-3'}}
    assert hfund_row({}, {}, {}) is None, 'no deploy: no row'
    assert 'first scheduled check ran on its own (Hedera transaction `0.0.1-2-3`' in hfund_row(dep, {}, {})
    run0 = {'hash': '0x' + 'a' * 64, 'allocated': [], 'utc': 'T0', 'block': 1, 'checkpointRan': True}
    run1 = {'hash': '0x' + 'b' * 64, 'utc': '2026-12-05T10:09:01Z', 'block': 43_958_198, 'checkpointRan': True,
            'allocated': [{'agentId': 320, 'usd': 10_000_000}, {'agentId': 321, 'usd': 9_999_000}],
            'basis': {'weightsBps': [3334, 3333, 3333], 'weightsFrom': {'tx': '0x' + 'c' * 64}, 'base': 30_000_000}}
    failed = {'hash': '0x' + 'd' * 64, 'allocated': [], 'utc': 'T', 'block': 0, 'checkpointRan': False}
    gh = {'agentIds': [320, 321, 322], 'cap': 10_000_000, 'utc': 'U1', 'scheduledRuns': [failed, run0, run1]}
    r = hfund_row(dep, gh, {320: 'heron', 321: 'plover'})
    assert '2 scheduled checks ran on their own by U1' in r and 'first in tx `0xaaaaaaaa…`' in r, r  # ghe-1, ghe-3
    assert "of 30 tUSD, each agent's share capped at 10 tUSD" in r, r  # ghe-2: heron's 10.002 capped at 10
    gh['cap'], run1['allocated'] = 20_000_000, [{'agentId': 320, 'usd': 10_002_000}]
    assert 'capped' not in hfund_row(dep, gh, {}), 'no cap clause when no share was capped'
    gh['cap'], run1['allocated'] = 10_000_000, [{'agentId': 320, 'usd': 10_000_000}, {'agentId': 321, 'usd': 9_999_000}]
    assert '19.999 tUSD' in r and '3334/3333/3333 bps' in r and '`heron` 10, `plover` 9.999 tUSD' in r, r
    assert 'block 43,958,198' in r and '`0xcccccccc…`' in r, r
    r = hfund_row(dep, {'agentIds': [320], 'utc': 'U', 'scheduledRuns': [run0]}, {})
    assert '1 scheduled check ran' in r and 'allocation' not in r, 'no allocation claimed without an Allocated event'


def selftest():
    import tempfile
    selftest_registry_row()
    selftest_hfund_row()
    global OUT, LOGS, PID_ALIVE
    o, l, pa = OUT, LOGS, PID_ALIVE
    PID_ALIVE = lambda a: True  # noqa: E731
    with tempfile.TemporaryDirectory() as d:
        OUT, LOGS = pathlib.Path(d) / 'out', pathlib.Path(d) / 'logs'
        OUT.mkdir(); LOGS.mkdir()
        # (e-m9) pid_alive: the pid in `.alive` is preferred over the pids file; malformed JSON falls back to the pids
        # file; a dead pid is not alive; the process must be this agent
        import os, subprocess
        me = subprocess.Popen(['sleep', '30'])  # a live process that is not an agent
        try:
            (OUT / 'pids').write_text(f'mirror {os.getpid()}\n')
            (OUT / 'mirror.alive').write_text(json.dumps({'ts': 1, 'pid': me.pid}))
            assert pid_alive('mirror') is False, 'the .alive pid wins over the pids file, and it is not the mirror'
            (OUT / 'mirror.alive').write_text('{"ts": 1, "pid"')  # truncated mid-write
            assert pid_alive('mirror') is False, 'falls back to the pids file (this python is not the mirror)'
            (OUT / 'mirror.alive').write_text(json.dumps({'ts': 1, 'pid': 'x'}))
            assert pid_alive('mirror') is False
        finally:
            me.kill(); me.wait()
        (OUT / 'mirror.alive').write_text(json.dumps({'ts': 1, 'pid': me.pid}))  # now dead
        assert pid_alive('mirror') is False
        fake = pathlib.Path(d) / 'agents' / 'mirror.py'  # a live process that IS the mirror, by its command line
        fake.parent.mkdir()
        fake.write_text('import time; time.sleep(30)')
        m = subprocess.Popen(['python3', str(fake)])
        try:
            (OUT / 'mirror.alive').write_text(json.dumps({'ts': 1, 'pid': m.pid}))
            assert pid_alive('mirror') is True, 'the pid in .alive runs agents/mirror.py'
            (OUT / 'mirror.alive').write_text('not json')
            (OUT / 'pids').write_text(f'mirror {m.pid}\n')
            assert pid_alive('mirror') is True, 'malformed .alive: the pids file is used'
        finally:
            m.kill(); m.wait()
        for f in ('mirror.alive', 'pids'):
            (OUT / f).unlink()
        now = utc_ts('2026-12-04T00:00:00Z')
        c = {'name': 'k', 'vault': '0x1'}
        # planned / deployed, never started
        assert curator_cell({'name': 'k', 'vault': None}, [], now)[1] == 'planned'
        assert curator_cell(c, [], now) == ('`k` vault deployed, not started', 'built')
        # a dry start does not count as a start
        (LOGS / 'k.jsonl').write_text(json.dumps({'utc': 'u0', 'kind': 'start', 'dry': True, 'boundTo': '001'}) + '\n')
        assert curator_cell(c, [], now)[1] == 'built'
        (LOGS / 'k.jsonl').write_text('\n'.join(json.dumps(e) for e in [
            {'utc': '2026-12-03T23:00:00Z', 'kind': 'start', 'dry': False, 'boundTo': '002'}, {'kind': 'ask'}, {'kind': 'ask'}]) + '\n')
        # fresh liveness -> running; stale -> stopped (status is never written from intent)
        (OUT / 'k.alive').write_text(json.dumps({'ts': now - 30}))
        t, k = curator_cell(c, [], now)
        assert k == 'running' and 'deviation 002' in t and '2 asks since' in t and '0 setPositions transactions' in t, t
        # a dry start after the real one, with a fresh liveness file: not running
        base = (LOGS / 'k.jsonl').read_text()
        (LOGS / 'k.jsonl').write_text(base + json.dumps({'utc': '2026-12-03T23:30:00Z', 'kind': 'start', 'dry': True}) + '\n')
        assert curator_cell(c, [], now)[1] == 'built', 'a dry run is not running'
        # a stop after the start, with a fresh liveness file: stopped
        (LOGS / 'k.jsonl').write_text(base + json.dumps({'utc': '2026-12-03T23:30:00Z', 'kind': 'stopped'}) + '\n')
        assert curator_cell(c, [], now)[1] == 'built', 'a stopped agent is not running'
        (LOGS / 'k.jsonl').write_text(base)
        # a liveness file older than the start (left from an earlier run): not running
        (OUT / 'k.alive').write_text(json.dumps({'ts': utc_ts('2026-12-03T22:59:00Z')}))
        assert curator_cell(c, [], utc_ts('2026-12-03T23:01:00Z'))[1] == 'built'
        # no live process (a --once run that exited): not running
        (OUT / 'k.alive').write_text(json.dumps({'ts': now - 30}))
        PID_ALIVE = lambda a: False  # noqa: E731
        assert curator_cell(c, [], now)[1] == 'built', 'no live pid: not running'
        PID_ALIVE = lambda a: True  # noqa: E731
        # asks before the latest start are counted in the log total, not since the start
        (LOGS / 'k.jsonl').write_text('\n'.join(json.dumps(e) for e in [{'kind': 'ask'},
            {'utc': '2026-12-03T23:00:00Z', 'kind': 'start', 'dry': False, 'boundTo': '002'}, {'kind': 'ask'}]) + '\n')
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
    OUT, LOGS, PID_ALIVE = o, l, pa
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
