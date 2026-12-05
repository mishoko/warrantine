#!/usr/bin/env python3
"""GH evidence on Hedera testnet (296): the FundClock's scheduled checkpoints and the capital they allocated by the
Claude allocator's weights (spec §8 GH: >= 1 allocation by the allocator's weights, >= 1 scheduled check fired live).
Read-only: it sends nothing. Every value in the record is read from the mirror node or the chain, never typed.

  gh_evidence.py write       derive and write audits/gf/gh.json (refuses on any mismatch below)
  gh_evidence.py --selftest  offline tests of the pure logic

What it derives, per scheduled run PAID by the clock with result SUCCESS (gf_live.clock_runs):
- the EVM result is looked up by the run's consensus timestamp (`/contracts/{clock}/results/{ts}`). Every scheduled run
  of the chain carries the schedule creator's transaction_id, and `/contracts/results/{transaction_id}` resolves to
  the creator's own transaction (the deploy's first tick), never to a later run (TRAPS, s11);
- its `Checked` and `Allocated` events from the fund;
- for each `Allocated`, the expected amount from the fund's state ONE block before the run: base = idleTusd +
  pendingDeposit (the deposit settles into idle earlier in the same checkpoint; a run that also settled an exit is
  refused rather than modelled), usd = min(base x weights[i] / 10_000, CAP - allocated). It must equal the event;
- the weights one block before the run must equal the last `WeightsSet` emitted by a recorded allocator transaction
  (audits/runs.json purpose 'allocator setWeights', status ok) mined before the run, so the split is the Claude
  allocator's.
"""
import json, pathlib, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
sys.path.insert(0, str(ROOT / 'script' / 'ops'))
import wt  # noqa: E402
import gf_live  # noqa: E402
import hfund  # noqa: E402

CHAIN = 'hedera-testnet'
OUT = ROOT / 'audits' / 'gf' / 'gh.json'
BPS = 10_000
SIG = {'Allocated': 'Allocated(uint256,uint256,uint256,uint256)',
       'Checked': 'Checked(uint256,bool,uint256,uint256,uint8)',
       'WeightsSet': 'WeightsSet(uint16[3])',
       'ExitSettled': 'ExitSettled(uint256,uint256[3],uint256,uint256)'}


def topic(sig):
    return subprocess.run(['cast', 'keccak', sig], capture_output=True, text=True, check=True).stdout.strip().lower()


def words(data):
    d = data[2:] if data.startswith('0x') else data
    return [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]


def decode(logs, fund, topics):
    """The fund's Allocated / Checked / ExitSettled / WeightsSet events in log order (other emitters ignored)."""
    out = []
    for l in logs:
        if (l.get('address') or '').lower() != fund.lower():
            continue
        t = [x.lower() for x in l.get('topics') or []]
        w = words(l.get('data') or '0x')
        if t and t[0] == topics['Allocated']:
            out.append({'event': 'Allocated', 'agentId': int(t[1], 16), 'usd': w[0], 'shares': w[1], 'navPerShare': w[2]})
        elif t and t[0] == topics['Checked']:
            out.append({'event': 'Checked', 'agentId': int(t[1], 16), 'fresh': bool(w[0]), 'navPerShare': w[1],
                        'peak': w[2], 'status': w[3]})
        elif t and t[0] == topics['ExitSettled']:
            out.append({'event': 'ExitSettled'})
        elif t and t[0] == topics['WeightsSet']:
            out.append({'event': 'WeightsSet', 'bps': w[:3]})
    return out


def expected_usd(base, bps, cap, allocated):
    """WarrantFund step 6 for one slot: usd = base x bps / BPS, capped at the cumulative CAP."""
    usd = base * bps // BPS
    return min(usd, max(cap - allocated, 0))


def check_allocations(allocs, ids, base, weights, cap, allocated):
    """[(agentId, got, want)] for every mismatch; an Allocated for an id outside the fund's slots is a mismatch."""
    bad = []
    for a in allocs:
        if a['agentId'] not in ids:
            bad.append((a['agentId'], a['usd'], None))
            continue
        i = ids.index(a['agentId'])
        want = expected_usd(base, weights[i], cap, allocated[i])
        if a['usd'] != want:
            bad.append((a['agentId'], a['usd'], want))
    return bad


def last_weights_before(sets, block):
    """The bps of the last recorded allocator WeightsSet mined strictly before `block`, with its tx; None if none."""
    prior = [s for s in sets if s['block'] < block]
    return max(prior, key=lambda s: (s['block'], s['logIndex'])) if prior else None


def u(x):
    return wt.to_int(x[0] if isinstance(x, list) else x)


def write():
    wt.load_env()
    dep = json.loads((ROOT / 'audits' / 'gf' / 'deploy.json').read_text())
    fund, clock = dep['addresses']['fund'], dep['addresses']['clock']
    topics = {k: topic(v) for k, v in SIG.items()}
    ids = [wt.to_int(i) for i in hfund._tuple(wt.call(CHAIN, fund, 'agentIds()(uint256[3])'))]
    cap = u(wt.call(CHAIN, fund, 'CAP()(uint256)'))

    # the Claude allocator's recorded setWeights transactions and the WeightsSet each emitted
    runs = json.loads((ROOT / 'audits' / 'runs.json').read_text())
    runs = runs if isinstance(runs, list) else runs.get('runs', [])
    sets = []
    for r in runs:
        if r.get('chain') == CHAIN and r.get('purpose') == 'allocator setWeights' and r.get('status') == 'ok':
            rc = json.loads(wt.cast(CHAIN, 'receipt', r['tx'], '--json'))
            if rc.get('status') not in ('0x1', 1, '1'):
                continue
            for i, ev in enumerate(decode(rc.get('logs') or [], fund, topics)):
                if ev['event'] == 'WeightsSet':
                    sets.append({'tx': r['tx'], 'block': int(rc['blockNumber'], 16), 'logIndex': i, 'bps': ev['bps'],
                                 'recordedUtc': r.get('utc')})

    code, c = gf_live.curl_json(f'{gf_live.MIRROR}/contracts/{clock}')
    if code != 200:
        wt.refuse(f'mirror /contracts/{clock}: HTTP {code}')
    cid = c['contract_id']
    # order=desc, following `links.next`: an asc listing without a lower timestamp bound returns an empty first page
    txs, url = [], f'{gf_live.MIRROR}/transactions?account.id={cid}&order=desc&limit=100'
    for _ in range(20):
        code, d = gf_live.curl_json(url)
        if code != 200 or d is None:
            wt.refuse(f'mirror /transactions: HTTP {code}')
        page = d.get('transactions') or []
        txs += page
        nxt = (d.get('links') or {}).get('next')
        if not page or not nxt:
            break
        url = gf_live.MIRROR.rsplit('/api/v1', 1)[0] + nxt
    else:
        wt.refuse('mirror /transactions: more than 20 pages')
    scheduled = sorted((t for t in gf_live.clock_runs(txs, cid) if t.get('result') == 'SUCCESS'),
                       key=lambda t: t['consensus_timestamp'])

    out_runs, probs = [], []
    for t in scheduled:
        ts = t['consensus_timestamp']
        code, r = gf_live.curl_json(f'{gf_live.MIRROR}/contracts/{cid}/results/{ts}')
        if code != 200 or not r or r.get('result') != 'SUCCESS':
            probs.append(f'run {ts}: no SUCCESS EVM result by timestamp (HTTP {code})')
            continue
        blk = int(r['block_number'])
        evs = decode(r.get('logs') or [], fund, topics)
        allocs = [e for e in evs if e['event'] == 'Allocated']
        row = {'consensus_timestamp': ts, 'utc': gf_live.dt.datetime.fromtimestamp(int(ts.split('.')[0]),
               gf_live.dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), 'transaction_id': t['transaction_id'],
               'hash': r['hash'], 'block': blk, 'charged_tx_fee_tinybar': t.get('charged_tx_fee'),
               'checked': [e for e in evs if e['event'] == 'Checked'], 'allocated': allocs}
        if allocs:
            if any(e['event'] == 'ExitSettled' for e in evs):
                probs.append(f'run {ts}: an exit settled in the same checkpoint (base not modelled)')
            pre = blk - 1
            w = [u(wt.call(CHAIN, fund, 'weights(uint256)(uint16)', str(i), block=pre)) for i in range(3)]
            idle = u(wt.call(CHAIN, fund, 'idleTusd()(uint256)', block=pre))
            dep_ = u(wt.call(CHAIN, fund, 'pendingDeposit()(uint256)', block=pre))
            mk = [gf_live_mark(fund, i, pre) for i in ids]
            base = idle + dep_
            bad = check_allocations(allocs, ids, base, w, cap, mk)
            if bad:
                probs.append(f'run {ts}: allocation mismatch (agentId, got, want) {bad}')
            ws = last_weights_before(sets, blk)
            if not ws or ws['bps'] != w:
                probs.append(f'run {ts}: weights {w} are not the last recorded allocator WeightsSet before block {blk}'
                             f' ({ws and ws["bps"]})')
            row['basis'] = {'block': pre, 'idleTusd': idle, 'pendingDeposit': dep_, 'base': base, 'weightsBps': w,
                            'cap': cap, 'allocatedBefore': mk, 'weightsFrom': ws and {k: ws[k] for k in
                                                                                     ('tx', 'block', 'bps')},
                            'expectedUsd': [expected_usd(base, w[i], cap, mk[i]) for i in range(3)]}
        out_runs.append(row)

    if not out_runs:
        probs.append('no scheduled run paid by the clock with SUCCESS')
    if not any(r['allocated'] for r in out_runs):
        probs.append('no Allocated event in any scheduled run')
    rec = {'fund': fund, 'clock': clock, 'clockContractId': cid, 'agentIds': ids, 'cap': cap,
           'allocatorWeightSets': sets, 'scheduledRuns': out_runs, 'problems': probs, 'utc': wt.now_utc(),
           'method': 'script/ops/gh_evidence.py write (mirror by consensus timestamp; state one block before each run)'}
    if probs:
        p = ROOT / 'output' / 'gh-evidence-failed.json'
        p.parent.mkdir(exist_ok=True)
        p.write_text(json.dumps(rec, indent=1) + '\n')
        wt.refuse('gh_evidence: ' + '; '.join(probs) + f' (written to {p.relative_to(ROOT)})')
    OUT.write_text(json.dumps(rec, indent=1) + '\n')
    n = sum(len(r['allocated']) for r in out_runs)
    first = next(r for r in out_runs if r['allocated'])
    print(f"{len(out_runs)} scheduled runs SUCCESS; {n} allocations; the first in {first['hash']} (block "
          f"{first['block']:,}, {first['utc']}) by weights {first['basis']['weightsBps']} from "
          f"{first['basis']['weightsFrom']['tx']}; written to {OUT.relative_to(ROOT)}")


def gf_live_mark(fund, agent_id, block):
    """WarrantFund.mark(id).allocated at `block` (hfund.MARK, field 2)."""
    return hfund.read_mark(hfund.Reader(block), fund, agent_id)['allocated']


def selftest():
    # the live split (s11): base 30 tUSD, 3334/3333/3333, CAP 10 tUSD, nothing allocated before
    assert [expected_usd(30_000_000, b, 10_000_000, 0) for b in (3334, 3333, 3333)] == [10_000_000, 9_999_000, 9_999_000]
    assert expected_usd(30_000_000, 3334, 10_000_000, 9_000_000) == 1_000_000, 'the cumulative cap binds'
    assert expected_usd(30_000_000, 3334, 10_000_000, 11_000_000) == 0, 'never negative'
    ids = [320, 321, 322]
    ok = [{'agentId': 320, 'usd': 10_000_000}, {'agentId': 321, 'usd': 9_999_000}]
    assert check_allocations(ok, ids, 30_000_000, [3334, 3333, 3333], 10_000_000, [0, 0, 0]) == []
    assert check_allocations([{'agentId': 321, 'usd': 10_002_000}], ids, 30_000_000, [3334, 3333, 3333],
                             10_000_000, [0, 0, 0]) == [(321, 10_002_000, 9_999_000)], 'positive control: a wrong split'
    assert check_allocations([{'agentId': 999, 'usd': 1}], ids, 1, [1, 1, 1], 1, [0, 0, 0]) == [(999, 1, None)]
    s = [{'block': 5, 'logIndex': 0, 'bps': [1, 2, 3]}, {'block': 9, 'logIndex': 0, 'bps': [4, 5, 6]}]
    assert last_weights_before(s, 9)['bps'] == [1, 2, 3], 'strictly before the run'
    assert last_weights_before(s, 10)['bps'] == [4, 5, 6] and last_weights_before(s, 5) is None
    fund = '0xF'
    tp = {'Allocated': '0xa', 'Checked': '0xc', 'ExitSettled': '0xe', 'WeightsSet': '0xw'}
    logs = [{'address': '0xf', 'topics': ['0xA', hex(320)], 'data': '0x' + '%064x' % 7 + '%064x' % 8 + '%064x' % 9},
            {'address': '0xOTHER', 'topics': ['0xa', hex(1)], 'data': '0x' + '0' * 192},
            {'address': '0xF', 'topics': ['0xc', hex(321)], 'data': '0x' + '%064x' % 1 + '%064x' % 2 + '%064x' % 3
             + '%064x' % 1}]
    ev = decode(logs, fund, tp)
    assert ev == [{'event': 'Allocated', 'agentId': 320, 'usd': 7, 'shares': 8, 'navPerShare': 9},
                  {'event': 'Checked', 'agentId': 321, 'fresh': True, 'navPerShare': 2, 'peak': 3, 'status': 1}], ev
    print('gh_evidence selftest ok')


if __name__ == '__main__':
    a = sys.argv[1:]
    if a == ['--selftest']:
        selftest()
    elif a == ['write']:
        write()
    else:
        sys.exit(__doc__)
