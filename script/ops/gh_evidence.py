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
- a run counts as a check only if the fund emitted >= 1 `Checked` in it (`FundClock.tick` catches a failed
  checkpoint, so a clock-paid SUCCESS alone does not prove a check ran: `checkpointRan`);
- for each `Allocated`, the expected amount from the fund's state ONE block before the run: base = idleTusd +
  pendingDeposit (the deposit settles into idle earlier in the same checkpoint), usd = min(base x weights[i] /
  10_000, CAP - allocated). It must equal the event. Refused rather than modelled (ghe-4): a run that also settled an
  exit, latched or voided a book, or found a latched/voided book still holding shares (step 5 recalls those into idle
  before step 6), and any fund transaction earlier in the same block (block N-1 is then not the pre-run state);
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
       'ExitSettled': 'ExitSettled(uint256,uint256[3],uint256,uint256)',
       'Latched': 'Latched(uint256,uint8)',
       'Voided': 'Voided(uint256,uint8,bool,int256,uint256)'}


def topic(sig):
    return subprocess.run(['cast', 'keccak', sig], capture_output=True, text=True, check=True).stdout.strip().lower()


def words(data):
    d = data[2:] if data.startswith('0x') else data
    return [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]


def decode(logs, fund, topics):
    """The fund's Allocated / Checked / ExitSettled / Latched / Voided / WeightsSet events in log order (other emitters
    ignored); each carries the receipt's own `logIndex` when the log has one."""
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
        elif t and t[0] in (topics.get('Latched'), topics.get('Voided')):
            out.append({'event': 'Latched' if t[0] == topics.get('Latched') else 'Voided', 'agentId': int(t[1], 16)})
        elif t and t[0] == topics['WeightsSet']:
            li = l.get('logIndex')
            out.append({'event': 'WeightsSet', 'bps': w[:3],
                        'logIndex': int(li, 16) if isinstance(li, str) and li.startswith('0x') else li})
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


def run_problems(ts, evs, ids, base, w, cap, allocated, ws, recall_ids, earlier_fund_txs):
    """Every reason a run's allocation is not proven to be the allocator's split (pure; ghe-4, ghe-5). `ws` is the last
    recorded allocator WeightsSet before the run (or None), `recall_ids` the books latched/voided and still holding
    shares one block before, `earlier_fund_txs` the fund transactions earlier in the run's block."""
    allocs = [e for e in evs if e['event'] == 'Allocated']
    if not allocs:
        return []
    p = []
    if any(e['event'] == 'ExitSettled' for e in evs):
        p.append(f'run {ts}: an exit settled in the same checkpoint (base not modelled)')
    if any(e['event'] in ('Latched', 'Voided') for e in evs) or recall_ids:
        p.append(f'run {ts}: a book was latched, voided or recalled before step 6 (base not modelled)')
    if earlier_fund_txs:
        p.append(f'run {ts}: {earlier_fund_txs} fund transaction(s) earlier in the same block (pre-run state unknown)')
    bad = check_allocations(allocs, ids, base, w, cap, allocated)
    if bad:
        p.append(f'run {ts}: allocation mismatch (agentId, got, want) {bad}')
    if not ws or ws['bps'] != w:
        p.append(f'run {ts}: weights {w} are not the last recorded allocator WeightsSet before the run '
                 f'({ws and ws["bps"]})')
    return p


def global_problems(out_runs):
    p = []
    if not any(r.get('checkpointRan') for r in out_runs):
        p.append('no scheduled run paid by the clock in which the checkpoint ran')
    if not any(r.get('allocated') for r in out_runs):
        p.append('no Allocated event in any scheduled run')
    return p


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
            for ev in decode(rc.get('logs') or [], fund, topics):
                if ev['event'] == 'WeightsSet':
                    sets.append({'tx': r['tx'], 'block': int(rc['blockNumber'], 16), 'logIndex': ev['logIndex'],
                                 'bps': ev['bps'], 'recordedUtc': r.get('utc')})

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
        row['checkpointRan'] = bool(row['checked'])
        if allocs:
            pre = blk - 1
            w = [u(wt.call(CHAIN, fund, 'weights(uint256)(uint16)', str(i), block=pre)) for i in range(3)]
            idle = u(wt.call(CHAIN, fund, 'idleTusd()(uint256)', block=pre))
            dep_ = u(wt.call(CHAIN, fund, 'pendingDeposit()(uint256)', block=pre))
            mk = [gf_live_mark(fund, i, pre) for i in ids]
            base = idle + dep_
            books = {i: hfund.read_book(hfund.Reader(pre), fund, i) for i in ids}
            recall = [i for i, b in books.items() if (b['qBlock'] or b['voidAt']) and b['shares']]
            code, fr = gf_live.curl_json(f'{gf_live.MIRROR}/contracts/{fund}/results?block.number={blk}&limit=100')
            if code != 200 or fr is None:
                wt.refuse(f'mirror /contracts/{fund}/results?block.number={blk}: HTTP {code}')
            earlier = sum(1 for x in fr.get('results') or [] if x.get('timestamp', '') < ts)
            ws = last_weights_before(sets, blk)
            probs += run_problems(ts, evs, ids, base, w, cap, mk, ws, recall, earlier)
            row['basis'] = {'block': pre, 'idleTusd': idle, 'pendingDeposit': dep_, 'base': base, 'weightsBps': w,
                            'cap': cap, 'allocatedBefore': mk, 'weightsFrom': ws and {k: ws[k] for k in
                                                                                     ('tx', 'block', 'bps')},
                            'expectedUsd': [expected_usd(base, w[i], cap, mk[i]) for i in range(3)]}
        out_runs.append(row)

    probs += global_problems(out_runs)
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
    print(f"{len(out_runs)} scheduled runs SUCCESS ({sum(r['checkpointRan'] for r in out_runs)} with a check); {n} allocations; the first in {first['hash']} (block "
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
    # ghe-5: every refusal path fails on its input and passes on its control
    A = [{'event': 'Allocated', 'agentId': 320, 'usd': 10_000_000}]
    W = {'bps': [3334, 3333, 3333]}
    args = lambda evs=A, ws=W, rec=(), early=0, base=30_000_000: run_problems(  # noqa: E731
        't', evs, ids, base, [3334, 3333, 3333], 10_000_000, [0, 0, 0], ws, list(rec), early)
    assert args() == [], 'control: a clean run'
    assert args(evs=[]) == [], 'a run without allocation is judged only as a check'
    assert 'exit settled' in ' '.join(args(evs=A + [{'event': 'ExitSettled'}]))
    assert 'latched, voided or recalled' in ' '.join(args(evs=A + [{'event': 'Latched', 'agentId': 321}]))
    assert 'latched, voided or recalled' in ' '.join(args(rec=[322]))
    assert 'earlier in the same block' in ' '.join(args(early=1))
    assert 'allocation mismatch' in ' '.join(args(base=3_000_000))
    assert 'not the last recorded allocator WeightsSet' in ' '.join(args(ws=None))
    assert 'not the last recorded allocator WeightsSet' in ' '.join(args(ws={'bps': [5000, 5000, 0]}))
    assert global_problems([{'checkpointRan': True, 'allocated': A}]) == []
    assert len(global_problems([])) == 2
    assert global_problems([{'checkpointRan': False, 'allocated': A}]) == [
        'no scheduled run paid by the clock in which the checkpoint ran'], 'ghe-1: a clock run alone is not a check'
    assert global_problems([{'checkpointRan': True, 'allocated': []}]) == ['no Allocated event in any scheduled run']
    tw = {'WeightsSet': '0xw', 'Allocated': '0xa', 'Checked': '0xc', 'ExitSettled': '0xe'}
    ev = decode([{'address': '0xF', 'topics': ['0xw'], 'logIndex': '0x5', 'data': '0x' + '%064x' % 1 + '%064x' % 2
                  + '%064x' % 3}], fund, tw)
    assert ev == [{'event': 'WeightsSet', 'bps': [1, 2, 3], 'logIndex': 5}], 'ghe-6: the receipt logIndex'
    print('gh_evidence selftest ok')


if __name__ == '__main__':
    a = sys.argv[1:]
    if a == ['--selftest']:
        selftest()
    elif a == ['write']:
        write()
    else:
        sys.exit(__doc__)
