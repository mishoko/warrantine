#!/usr/bin/env python3
"""Fills deviation 003 from the live tool's state (output/registry-live/), never by hand: the registry and the binds
into audits/deviations/003.json, and sepolia.registry, each curator's agentId and sepolia.keeper.quarantine = true into
agents/fleet.json, and the registry with the bound agents into deployments/sepolia.json; then recomputes the
record's file hashes (script/ops/deviation_hashes.py 003). Refuses unless the deploy and both binds passed their read-back checks (registry_live.py deploy verify / bind <name> verify), and on an
anchored record. Usage: fill_003.py
"""
import json, pathlib, subprocess, sys, time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
import wt  # noqa: E402

STATE = ROOT / 'output' / 'registry-live'
REC = ROOT / 'audits' / 'deviations' / '003.json'
FLEET = ROOT / 'agents' / 'fleet.json'
NAMES = ('kestrel', 'magpie')
STATUS = ['UNBOUND', 'ACTIVE', 'LAPSED', 'STALE', 'QUARANTINED', 'VOID']
SEED = 10 ** 24 - 10 ** 15
import re  # noqa: E402


def runs():
    return json.loads(wt.RUNS.read_text())


def the_stop(name):
    """The curator's planned stop before its key's first 003 transaction: the last planned `stopped` entry (not a
    refused start) before the first `003 <name> ...` entry in audits/runs.json. Refuses if none, or if the curator
    started again after it (a restart under 002 would make "stays stopped" false)."""
    first = min((r['utc'] for r in runs() if r.get('purpose', '').startswith(f'003 {name} ')), default=None)
    if first is None:
        wt.refuse(f'no 003 transaction of {name} is recorded')
    log = [json.loads(x) for x in (ROOT / 'output' / 'agents' / f'{name}.jsonl').read_text().splitlines()]
    stops = [e for e in log if e.get('kind') == 'stopped' and e.get('planned') is True
             and not str(e.get('why', '')).startswith('start refused') and e['utc'] <= first]
    if not stops:
        wt.refuse(f'{name} has no planned stop before its first 003 transaction')
    st = stops[-1]
    if any(e.get('kind') == 'start' and e['utc'] > st['utc'] for e in log):
        wt.refuse(f'{name} started again after its planned stop ({st["utc"]})')
    return st


def mirror_log():
    return [json.loads(x) for x in (ROOT / 'output' / 'agents' / 'mirror.jsonl').read_text().splitlines()]


def ts(u):
    import calendar
    return calendar.timegm(time.strptime(u, '%Y-%m-%dT%H:%M:%SZ'))


def keeper_window(since):
    """The keeper's side of the stopped window, measured (r3 d-m2): keeper entries from `since` to now, the widest
    gap between them (and from the last one to now), and whether the mirror process stopped or started meanwhile."""
    log = mirror_log()
    k = [ts(e['utc']) for e in log if e.get('kind') == 'keeper' and e['utc'] >= since]
    life = [e for e in log if e.get('kind') in ('stopped', 'start') and e['utc'] >= since]
    pts = [ts(since)] + k + [int(time.time())]
    widest = max(b - a for a, b in zip(pts, pts[1:]))
    return {'keeper_entries': len(k), 'widest_gap_s': widest, 'mirror_stopped_or_started': bool(life),
            'over_2_grid_windows': widest > 480}


def mirror_loop_gap():
    """The mirror's widest gap between consecutive log entries since its last live start (r3 d-M1)."""
    log = mirror_log()
    start = max(e['utc'] for e in log if e.get('kind') == 'start' and e.get('dry') is False)
    t = [ts(e['utc']) for e in log if e['utc'] >= start]
    return start, max(b - a for a, b in zip(t, t[1:]))


def git_out(*a):
    return subprocess.run(['git', *a], cwd=ROOT, capture_output=True, text=True).stdout.strip()


def first_commit_utc(path):
    out = subprocess.run(['git', 'log', '--diff-filter=A', '--format=%cI', '--', path], cwd=ROOT, capture_output=True,
                         text=True).stdout.split()
    if not out:
        wt.refuse(f'{path} is not committed')
    import datetime as dt
    return dt.datetime.fromisoformat(out[-1]).astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def curator_vault(name):
    return next(c['vault'] for c in json.loads(FLEET.read_text())['sepolia']['curators'] if c['name'] == name)


def main(check=False):
    if REC.with_name('003.anchor.json').exists():
        wt.refuse('003 is anchored; publish a new record instead')
    dep = json.loads((STATE / 'deploy.json').read_text())
    if dep.get('checks') != 'ok':
        wt.refuse('the deploy has not passed `registry_live.py deploy verify`')
    binds = {n: json.loads((STATE / f'{n}.json').read_text()) for n in NAMES}
    for n, b in binds.items():
        if b.get('bindChecks') != 'ok' or b.get('registry') != dep['address']:
            wt.refuse(f'{n} has not passed `registry_live.py bind {n} verify` against this registry')
    d = json.loads(REC.read_text())
    p = dep['plan']
    # the record's terms are the ones each bind stored (verify_bind checked the stored fields at the bind block against
    # these same literals): assert, never trust a typed number (003 review d-B1)
    for n, b in binds.items():
        if int(b['maxBondBurn']) != SEED * 5 // 100 or int(b['minBond']) != SEED // 2:
            wt.refuse(f'{n}: the plan terms differ from the record literals')
    t = d['warrant_terms']
    nums = lambda txt: [int(x) for x in re.findall(r'\d{6,}', txt)]  # parsed values, never substrings (r2 d-m1)
    if nums(t['maxBondBurn']) != [SEED * 5 // 100] or nums(t['minBond']) != [SEED // 2] or t['maxBreaches'] != 2:
        wt.refuse('the record states other terms than the ones bound')
    t['checked'] = ('script/ops/fill_003.py: these numbers equal the terms each bind stored, which registry_live.py bind '
                    'verify read at the bind block')
    d['the_stopped_window']['intervals'] = {
        n: {'stopped': the_stop(n)['utc'],
            'restart': f'its first start entry bound to "003" in output/agents/{n}.jsonl (published with the run)'}
        for n in NAMES}
    d['the_stopped_window']['intervals']['mirror'] = ('stopped just before its own restart under this record, after '
                                                      'the anchor; both times are in output/agents/mirror.jsonl')
    d['transactions_before_this_record'] = [
        {k: r[k] for k in ('purpose', 'tx', 'status', 'block', 'gasUsed', 'resolved', 'resolvedFrom') if k in r}
        for r in runs() if r.get('purpose', '').startswith('003 ')]
    first_stop = min(d['the_stopped_window']['intervals'][n]['stopped'] for n in NAMES)
    kw = keeper_window(first_stop)
    if kw['mirror_stopped_or_started']:
        wt.refuse('the mirror process stopped or started during the curators\' stopped window: the record must say so')
    d['the_stopped_window']['keeper_measured'] = {
        **kw, 'from': first_stop, 'to': wt.now_utc(),
        'note': 'from output/agents/mirror.jsonl by script/ops/fill_003.py; 480 s is about 2 GRID windows at 12 s '
                'blocks; any gap the hook marked is in its GapSet events'}
    start, gap = mirror_loop_gap()
    d['the_watchdog'] = (
        f"unchanged. It alerts on keeper errors, not on referee errors, which are in the mirror's log. Its liveness limit "
        f"for the mirror is 180 s; the mirror's widest gap between log entries since its live start ({start}) is "
        f"{gap} s (measured by script/ops/fill_003.py), and the referee pass adds to that loop.")
    d['utc_drafted'] = first_commit_utc('audits/deviations/003.json')  # the draft's first commit (r2 d-B1)
    d['drafted_in'] = git_out('log', '--diff-filter=A', '--format=%h', '--', 'audits/deviations/003.json').split()[-1]
    d['last_draft_commit_before_fill'] = next(  # the newest commit of the record that is not yet filled
        c for c in git_out('log', '--format=%h', '--', 'audits/deviations/003.json').split()
        if 'utc_filled' not in git_out('show', f'{c}:audits/deviations/003.json'))
    d['utc_filled'] = wt.now_utc()
    if not d['utc_drafted'] <= d['utc_filled']:
        wt.refuse('utc_drafted is later than the fill')
    d['the_registry'] = {
        'address': dep['address'], 'deploy_tx': dep['tx'], 'block': dep['block'], 'gasUsed': dep['gasUsed'],
        'source_commit': p['commit'], 'runtime_codehash': dep['codehash'],
        'codehash_equals_simulation': dep['codehash'].lower() == p['simCodehash'].lower(),
        'EPOCH_FLOOR': p['floor'], 'EPOCH': p['epoch'], 'GRID': p['grid'],
        'checked_by': 'script/ops/registry_live.py deploy verify: the live code hash equals the forge simulation of the '
                      'same commit, and every immutable and constant equals a literal or a value computed without the '
                      'registry'}
    d['the_binds'] = {n: {
        'agentId': b['agentId'], 'agentURI': f'warrantine:sepolia:{n}', 'vault': curator_vault(n),
        'owner_and_wallet': b['owner'], 'register_tx': b['registerTx'],
        'request_salt': b['salt'], 'requestHash': b['requestHash'], 'policyHash': b['policyHash'],
        'validationRequest_tx': b['requestTx'], 'bind_tx': b['bindTx'], 'bind_block': b['bindBlock'],
        'simulated_status_before_bind': f"{STATUS[b['simulatedStatus'][0]]} (reason {b['simulatedStatus'][1]})",
        'status_after_bind': f"{STATUS[b['statusAfterBind'][0]]} (reason {b['statusAfterBind'][1]})",
        'checked_by': 'script/ops/registry_live.py bind verify: every stored warrant field but the running total (acc), '
                      'read at the bind block, against the pre-registered terms as literals, the fleet file and the '
                      'curator key'} for n, b in binds.items()}
    if check:  # re-assert everything right before the anchor: the filled record must not change (r3 d-m5)
        old = json.loads(REC.read_text())
        for k in ('utc_filled', 'files_sha256_before', 'files_sha256_after', 'mirror_code_sha256_after'):
            d[k] = old.get(k)
        d['the_stopped_window']['keeper_measured'] = old['the_stopped_window'].get('keeper_measured')
        d['the_watchdog'] = old.get('the_watchdog')
        if d != old:
            diff = [k for k in set(d) | set(old) if d.get(k) != old.get(k)]
            wt.refuse(f'the filled record no longer matches its sources: {diff}')
        print('003 check: the filled record matches its sources')
        return
    REC.write_text(json.dumps(d, indent=1, ensure_ascii=False) + '\n')
    dp = ROOT / 'deployments' / 'sepolia.json'
    dj = json.loads(dp.read_text())
    dj['registry'] = {
        'note': 'Deviation 003: WarrantRegistry and the two bound agents; values copied from the live tool\'s checked '
                'state (output/registry-live/) by script/ops/fill_003.py',
        'address': dep['address'], 'deploy_tx': dep['tx'], 'block': dep['block'], 'runtime_codehash': dep['codehash'],
        'source_commit': p['commit'], 'EPOCH_FLOOR': p['floor'],
        'agents': {n: {'agentId': b['agentId'], 'owner': b['owner'], 'register_tx': b['registerTx'],
                       'validationRequest_tx': b['requestTx'], 'bind_tx': b['bindTx'], 'bind_block': b['bindBlock']}
                   for n, b in binds.items()}}
    end = '\n' if dp.read_text().endswith('\n') else ''
    dp.write_text(json.dumps(dj, indent=1) + end)  # the file's own format (indent 1, ASCII escapes)
    f = json.loads(FLEET.read_text())
    s = f['sepolia']
    s['registry'] = dep['address']
    s['keeper'] = {'quarantine': True}
    for c in s['curators']:
        if c['name'] in binds:
            c['agentId'] = binds[c['name']]['agentId']
    FLEET.write_text(json.dumps(f, indent=1, ensure_ascii=False) + '\n')
    r = subprocess.run([sys.executable, 'script/ops/deviation_hashes.py', '003'], cwd=ROOT, capture_output=True,
                       text=True)
    print(r.stdout.strip() or r.stderr.strip())
    if r.returncode != 0:
        sys.exit(1)


if __name__ == '__main__':
    main(check=sys.argv[1:] == ['--check'])
