#!/usr/bin/env python3
"""Fills deviation 004 from the checked 296 deploy (audits/gf/deploy.json, written and verified by gf_live.py) and the
chain, never by hand: agents/fleet.json's hedera block (fund, clock, clockGasLimit, each curator's agentId,
params.minAskGapMinutes, watch) and the record's live values (what it amends, the fund, the binds, the times); then
recomputes the record's file hashes (deviation_hashes.py 004 --add the four Hedera harness files).
Each curator's agentId is the one of the fund's agentIds() whose book's trader is that curator's key (one to one, or it
refuses). Refuses unless the deploy record passed `gf_live.py verify` (checks == "ok"), and on an anchored record.
Usage: fill_004.py           fill
       fill_004.py --check   re-assert the filled record, fleet.json and the hashes against their sources (before the anchor)
"""
import json, pathlib, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
import wt  # noqa: E402
import hfund  # noqa: E402

REC = ROOT / 'audits' / 'deviations' / '004.json'
PREV = ROOT / 'audits' / 'deviations' / '003.json'
DEPLOY = ROOT / 'audits' / 'gf' / 'deploy.json'
FLEET = ROOT / 'agents' / 'fleet.json'
ADD = ['agents/hcurator.py', 'agents/hfund.py', 'agents/allocator.py', 'agents/hwatchdog.py']
# The harness decisions of this record (its harness_decisions D1 and D7), the only literals the fill writes.
MIN_ASK_GAP_MINUTES = 15
FLOORS_HBAR = {'HED_CURATOR1': 3, 'HED_CURATOR2': 3, 'HED_CURATOR3': 3, 'HED_ALLOCATOR': 1, 'HED_OPS': 5}
BUDGET_TICKS = 3
CLOCK_KEYS = ('clockRun', 'clockVerified', 'clockFeesTinybar')  # the fields gf_live.py verify-clock adds


def hashes_now():
    """The record's three hash fields recomputed from the tree exactly as deviation_hashes.py writes them."""
    import hashlib
    before, _ = wt.bound_hashes()
    now = {f: wt.sha256(ROOT / f) for f in [*before, *ADD]}
    return {'files_sha256_before': {f: before[f] for f in before if before[f] != now[f]},
            'files_sha256_after': {f: now[f] for f in now if before.get(f) != now[f]},
            'mirror_code_sha256_after': hashlib.sha256((ROOT / 'agents/mirror.py').read_bytes() +
                                                       (ROOT / 'agents/wt.py').read_bytes()).hexdigest()}


def git_out(*a):
    return subprocess.run(['git', *a], cwd=ROOT, capture_output=True, text=True).stdout.strip()


def runs_tx(purpose):
    rs = [r for r in json.loads(wt.RUNS.read_text()) if r.get('purpose') == purpose and r.get('status') == 'ok']
    if len(rs) != 1:
        wt.refuse(f'expected exactly one landed "{purpose}" in audits/runs.json, found {len(rs)}')
    return {k: rs[0][k] for k in ('tx', 'block') if k in rs[0]}


def live(dep):
    """The fund's agentIds() and each book's trader, read now; matched one to one to the curators' keys."""
    r = hfund.Reader()
    fund = dep['addresses']['fund']
    ids = [wt.to_int(x) for x in hfund._tuple(r.call(fund, 'agentIds()(uint256[3])'))]
    traders = {aid: hfund.read_book(r, fund, aid)['trader'].lower() for aid in ids}
    h = json.loads(FLEET.read_text())['hedera']
    out = {}
    for c in h['curators']:
        k = wt.address(c['key']).lower()
        m = [aid for aid, t in traders.items() if t == k]
        if len(m) != 1:
            wt.refuse(f'{c["name"]}: {len(m)} of the fund\'s books have its key as trader')
        out[c['name']] = m[0]
    if sorted(out.values()) != sorted(ids):
        wt.refuse('the curators do not cover the fund\'s agentIds() one to one')
    return out, ids, r.block


def build(dep, ids_by_name, fund_ids, block):
    d = json.loads(REC.read_text())
    prev_anchor = json.loads(PREV.with_name('003.anchor.json').read_text())
    pre_anchor = json.loads((ROOT / 'audits' / 'preregistration.anchor.json').read_text())
    d['amends'] = {
        'file': 'audits/preregistration.json', 'sha256': wt.sha256(wt.PREREG),
        'preregistration_anchor_tx': pre_anchor['tx'],
        'previous_record': 'audits/deviations/003.json', 'previous_record_anchor_tx': prev_anchor['tx'],
        'previous_record_anchor_commit': prev_anchor['commit']}
    tx = dep['txs']
    per_agent = {k for k in tx if any(k.startswith(f'GF {n} ') for n in ids_by_name)}
    d['diff_since_previous_record'] = d['diff_since_previous_record'].replace('<003 anchor commit>', prev_anchor['commit'][:7])
    d['the_fund'] = {
        'chain': 'hedera-testnet (296)', 'addresses': dep['addresses'], 'GAS_LIMIT': dep['GAS_LIMIT'],
        'END_TIME_utc': dep['inputs']['END_TIME_utc'], 'deploy_record': 'audits/gf/deploy.json',
        'deploy_record_commit': git_out('log', '-1', '--format=%h', '--', 'audits/gf/deploy.json'),
        'verified_block': dep['block'], 'source_commit': dep['commit'],
        'transactions': {k: tx[k] for k in tx if k not in per_agent},  # d4-2: every deploy tx not listed per agent
        'checked_by': 'script/ops/gf_live.py verify (checks == "ok" in the deploy record)'}
    d['the_binds'] = {n: {
        'agentId': aid, 'register_tx': runs_tx(f'GF {n} register'),
        'validationRequest_tx': tx[f'GF {n} validationRequest'], 'bind_tx': tx[f'GF {n} bind'],
        'openBook_tx': tx[f'GF {n} openBook']} for n, aid in ids_by_name.items()}
    listed = set(d['the_fund']['transactions']) | {k for n in ids_by_name for k in tx if k.startswith(f'GF {n} ')}
    if listed != set(tx) or not all(f'GF {n} {s}' in tx for n in ids_by_name for s in ('validationRequest', 'bind', 'openBook')):
        wt.refuse('the record does not list every deploy transaction')
    d['the_binds']['checked_by'] = (f'script/ops/fill_004.py at 296 block {block}: the fund\'s agentIds() = {fund_ids}, '
                                    'each book\'s trader equals exactly one curator key')
    d['drafted_in'] = git_out('log', '--diff-filter=A', '--format=%h', '--', 'audits/deviations/004.json').split()[-1:] or None
    if d['drafted_in']:
        d['drafted_in'] = d['drafted_in'][0]
    return d


def fleet_with(ids_by_name, dep):
    f = json.loads(FLEET.read_text())
    h = f['hedera']
    h['fund'], h['clock'], h['clockGasLimit'] = dep['addresses']['fund'], dep['addresses']['clock'], dep['GAS_LIMIT']
    h['clockPerTickGas'] = dep['clockBudget']['per_tick_gas']  # d4-4: the plan's measured gas per scheduled run
    for c in h['curators']:
        c['agentId'] = ids_by_name[c['name']]
    h['params']['minAskGapMinutes'] = MIN_ASK_GAP_MINUTES
    h['watch'] = {'floorsHbar': FLOORS_HBAR, 'budgetTicks': BUDGET_TICKS}
    return f


def main(check=False):
    wt.load_env()
    if REC.with_name('004.anchor.json').exists():
        wt.refuse('004 is anchored; publish a new record instead')
    if not PREV.with_name('003.anchor.json').exists():
        wt.refuse('003 is not anchored')
    if git_out('status', '--porcelain', '--', 'audits/gf/deploy.json'):
        wt.refuse('audits/gf/deploy.json has uncommitted changes (d4-5)')
    dep = json.loads(DEPLOY.read_text())
    if dep.get('checks') != 'ok':
        wt.refuse('the deploy record has not passed `gf_live.py verify`')
    ids_by_name, fund_ids, block = live(dep)
    d = build(dep, ids_by_name, fund_ids, block)
    f = fleet_with(ids_by_name, dep)
    if check:
        old = json.loads(REC.read_text())
        if json.loads(FLEET.read_text()) != f:
            wt.refuse('agents/fleet.json differs from the deploy record and the chain')
        d['utc_filled'] = old.get('utc_filled')
        d.update(hashes_now())  # f4-2: recomputed from the tree, never carried over
        d['the_binds']['checked_by'] = old['the_binds'].get('checked_by')  # names the fill's block
        # a later commit of deploy.json (verify-clock adds clockRun) does not change what the record states
        drc = old['the_fund'].get('deploy_record_commit')
        if subprocess.run(['git', 'merge-base', '--is-ancestor', drc, 'HEAD'], cwd=ROOT).returncode != 0:
            wt.refuse(f'deploy_record_commit {drc} is not an ancestor of HEAD')
        then = json.loads(git_out('show', f'{drc}:audits/gf/deploy.json'))
        strip = lambda x: {k: v for k, v in x.items() if k not in CLOCK_KEYS}  # noqa: E731
        if strip(then) != strip(dep):
            wt.refuse('audits/gf/deploy.json changed since the fill beyond the verify-clock fields')
        d['the_fund']['deploy_record_commit'] = drc
        if any(m in json.dumps(old, ensure_ascii=False) for m in ('<003', '⟨')):
            wt.refuse('the record still holds a placeholder (d4-3)')
        if d != old:
            wt.refuse(f'the filled record no longer matches its sources: {[k for k in set(d) | set(old) if d.get(k) != old.get(k)]}')
        for p, h in old['files_sha256_after'].items():
            if wt.sha256(ROOT / p) != h:
                wt.refuse(f'{p} changed after the fill')
        if not set(ADD) <= set(old['files_sha256_after']):
            wt.refuse('a Hedera harness file is not bound by the record')
        print('004 check: the filled record matches its sources')
        return
    d['utc_filled'] = wt.now_utc()
    REC.write_text(json.dumps(d, indent=1, ensure_ascii=False) + '\n')
    FLEET.write_text(json.dumps(f, indent=1, ensure_ascii=False) + '\n')
    r = subprocess.run([sys.executable, 'script/ops/deviation_hashes.py', '004', '--add', *ADD], cwd=ROOT,
                       capture_output=True, text=True)
    print(r.stdout.strip() or r.stderr.strip())
    if r.returncode != 0:
        sys.exit(1)


if __name__ == '__main__':
    main(check=sys.argv[1:] == ['--check'])
