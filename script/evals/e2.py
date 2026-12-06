#!/usr/bin/env python3
"""E2, computed = true (pre-registered question: "At sampled blocks, does IWarrant.status (and the ENS records on
Sepolia) equal the independent model's status from raw storage, on both chains?"; pass rule: "100% over >= 200 samples
per chain").

  python3 script/evals/e2.py run [--out PATH] [--workers N]   the full run (after END_TIME); writes eval/results/E2.json
  python3 script/evals/e2.py dry [--out PATH]                  3 sampled blocks per chain; prints, writes only --out
  python3 script/evals/e2.py selftest                          offline: sampling, ENS decoding, a planted mismatch

The independent models (spec §9.2) are model/warrant.py (Sepolia) and model/hedera.py (Hedera), written from the spec
and the raw storage layouts, never from the Solidity; script/evals/model_states*.py drove them through every status on
local forks. E2 runs the same readers against the LIVE chains at historical blocks (eth_call / eth_getStorageAt at the
block tag; an archive read):
- Sepolia, per agent (kestrel 11586, magpie 11587) at each sampled block B: model.warrant.read_sepolia + sepolia_status
  (raw registry/vault/hook/Identity storage) vs WarrantRegistry.status(agentId) at B, the whole (status, reason, since)
  tuple, plus the model's own raw-vs-obs() consistency (refFresh, breachSeq) as model/warrant.py check requires; and
  from the names' registration block on, the ENS record: text(node, "warrant") through the Universal Resolver at B
  (exactly as script/ops/names_live.py verify reads it) must equal the model's status formatted "S/R;since=N".
- Hedera (296, Hashio), per agent (heron 320, plover 321, wren 322) at B: model.hedera.read_hedera + hedera_status vs
  HederaWarrant.status at B, compared with model.hedera.same (since only where the spec defines it), plus the constants
  check model_states_hedera.py applies (N_STALE == 2, the fund's END_TIME == the warrant's). No ENS on Hedera (ruling).
Window per chain: from the first bind block (audits/quarantine/sepolia.json bindBlock; audits/gf/deploy.json bind
txs) to the last block whose timestamp <= END_TIME (audits/gf/deploy.json inputs.END_TIME, 2026-12-06T10:00:00Z, the
run's end on both chains), found by binary search on block timestamps. The full run refuses until END_TIME is past
(Sepolia: the finalized block's timestamp; Hedera: the latest block's).
Sampling (deterministic, seed SEED): stratified, one uniformly drawn block per equal-width stratum. Sepolia: 200 strata
over [namesBlock, end] (status and ENS) and 40 over [bind, namesBlock) (status only; the names did not exist yet), so
>= 200 samples for status and for ENS. Hedera: 200 strata over [bind, end]. Plus EVENT blocks (bind and quarantine
latch blocks, each -1/0/+1), reported separately and also required to match. A sample counts once per block; it
matches when every agent matches. A read that fails after retries is an ERROR and fails the run (never skipped).
No transaction. RPC URLs are read from the environment / .env and never printed.
"""
import concurrent.futures as cf, json, os, pathlib, random, sys, time, urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'model'))
import warrant as msep  # noqa: E402  model/warrant.py
import hedera as mhed  # noqa: E402  model/hedera.py

QUESTION = ('At sampled blocks, does IWarrant.status (and the ENS records on Sepolia) equal the independent model\'s '
            'status from raw storage, on both chains?')
PASS_RULE = '100% over >= 200 samples per chain'
SEED = 20261206
HASHIO = 'https://testnet.hashio.io/api'
UR = '0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe'
N_MAIN, N_PRE = 200, 40
# Hashio refuses urllib's default User-Agent (403); the models' RPC uses urlopen, so a generic one is set process-wide
_OPENER = urllib.request.build_opener()
_OPENER.addheaders = [('User-Agent', 'eval-client/1.0')]
urllib.request.install_opener(_OPENER)
_DEP = json.loads((ROOT / 'audits/gf/deploy.json').read_text())
_Q = json.loads((ROOT / 'audits/quarantine/sepolia.json').read_text())
_NAMES = json.loads((ROOT / 'audits/g2/names.json').read_text())
_FLEET = json.loads((ROOT / 'agents/fleet.json').read_text())
END_TIME = int(_DEP['inputs']['END_TIME'])
SEP = {'registry': _Q['registry'],
       'agents': [{'name': a['agent'], 'agentId': a['agentId'], 'vault': a['vault'], 'hook': a['warrant']['hook'],
                   'bindBlock': a['warrant']['bindBlock'], 'qBlock': a['warrant']['qBlock']} for a in _Q['agents']],
       'names': {n['agentId']: {'label': n['label'], 'node': n['node']} for n in _NAMES['names']},
       'namesBlock': max(t['block'] for t in _NAMES['txs'])}
HED = {'warrant': _DEP['addresses']['warrant'], 'fund': _DEP['addresses']['fund'],
       'agents': [{'name': c['name'], 'agentId': c['agentId'], 'bindBlock': _DEP['txs'][f'GF {c["name"]} bind']['block']}
                  for c in _FLEET['hedera']['curators']]}


# ------------------------------------------------------------------ RPC (URL never printed)

def sepolia_url():
    u = os.environ.get('ETH_SEPOLIA_RPC_URL')
    if not u and (ROOT / '.env').exists():
        for line in (ROOT / '.env').read_text().splitlines():
            if line.startswith('ETH_SEPOLIA_RPC_URL='):
                u = line.split('=', 1)[1].strip().strip('"').strip("'")
    if not u:
        sys.exit('ETH_SEPOLIA_RPC_URL is not set')
    return u


def scrub(e, *urls):
    s = f'{type(e).__name__}: {e}'
    for u in urls:
        s = s.replace(u, '<rpc>')
    return s[:200]


def retry(fn, tries=5, wait=2.0):
    for i in range(tries):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            if i == tries - 1:
                raise
            time.sleep(wait * (i + 1))


def block_ts(url, n):
    return int(retry(lambda: msep.RPC(url)('eth_getBlockByNumber', [hex(n) if isinstance(n, int) else n, False]))['timestamp'], 16)


def block_num(url, tag):
    return int(retry(lambda: msep.RPC(url)('eth_getBlockByNumber', [tag, False]))['number'], 16)


def last_block_at(url, ts, lo, hi):
    """The last block in [lo, hi] whose timestamp <= ts (binary search)."""
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if block_ts(url, mid) <= ts:
            lo = mid
        else:
            hi = mid - 1
    return lo


# ------------------------------------------------------------------ sampling (pure)

def stratified(lo, hi, n, rng):
    """One block per equal-width stratum of [lo, hi] (inclusive), drawn uniformly; n strata (fewer if the range is short)."""
    span = hi - lo + 1
    n = min(n, span)
    out = []
    for i in range(n):
        a = lo + span * i // n
        b = lo + span * (i + 1) // n - 1
        out.append(rng.randint(a, b))
    return out


def plan(chain, start, end, names_block=None, events=()):
    rng = random.Random(f'{SEED}:{chain}')
    if chain == 'sepolia':
        pre = stratified(start, min(names_block, end + 1) - 1, N_PRE, rng) if names_block > start else []
        main = stratified(max(start, names_block), end, N_MAIN, rng)
        sampled = sorted(set(pre) | set(main))
    else:
        sampled = sorted(set(stratified(start, end, N_MAIN, rng)))
    ev = sorted({b + d for b in events for d in (-1, 0, 1) if start <= b + d <= end} - set(sampled))
    return sampled, ev


# ------------------------------------------------------------------ ENS through the Universal Resolver

def _enc_bytes(b):
    return f'{len(b):064x}' + b.hex() + '00' * ((-len(b)) % 32)


def dns(label):
    return b''.join(bytes([len(p)]) + p.encode() for p in (label, 'warrantine', 'eth')) + b'\x00'


def ur_calldata(label, node):
    inner = bytes.fromhex(msep.selector('text(bytes32,string)')[2:] + node[2:] + f'{64:064x}' + _enc_bytes(b'warrant'))
    d = dns(label)
    head = f'{64:064x}' + f'{64 + 32 + (len(d) + 31) // 32 * 32:064x}'
    return msep.selector('resolve(bytes,bytes)') + head + _enc_bytes(d) + _enc_bytes(inner)


def _dyn(hexdata, off_word):
    """The dynamic `bytes` whose offset is at word `off_word` of hexdata (no 0x)."""
    off = int(hexdata[off_word * 64:(off_word + 1) * 64], 16) * 2
    n = int(hexdata[off:off + 64], 16)
    return bytes.fromhex(hexdata[off + 64:off + 64 + 2 * n])


def ur_text(ret):
    """resolve() returns (bytes result, address resolver); result is text()'s ABI-encoded string."""
    h = ret[2:]
    inner = _dyn(h, 0).hex()
    return _dyn(inner, 0).decode(), '0x' + h[64 + 24:128]


def fmt(t):
    return f'{t[0]}/{t[1]};since={t[2]}'


# ------------------------------------------------------------------ one sample

def sample_sepolia(url, b, ens, read=None, chain=None, text=None):
    read = read or (lambda a: msep.read_sepolia(url, SEP['registry'], a['agentId'], a['vault'], a['hook'], b))
    chain = chain or (lambda a: msep.chain_status(url, SEP['registry'], a['agentId'], b))
    text = text or (lambda a: ur_text(msep.RPC(url)('eth_call', [{'to': UR, 'data': ur_calldata(
        SEP['names'][a['agentId']]['label'], SEP['names'][a['agentId']]['node'])}, hex(b)]))[0])
    rows = []
    for a in SEP['agents']:
        r = {'agent': a['name'], 'agentId': a['agentId']}
        try:
            s, extra = retry(lambda: read(a))
            model = msep.sepolia_status(s)
            ch = tuple(retry(lambda: chain(a)))
            fresh = s['block'] < s['ref_cached_at'] + 2 * s['grid']
            raw_ok = fresh == extra['obs_ref_fresh'] and s['breach_seq'] == extra['obs_breach_seq']
            r.update(model=list(model), chain=list(ch), rawConsistent=raw_ok)
            ok = tuple(model) == ch and raw_ok
            if ens:
                t = retry(lambda: text(a))
                r['ens'] = t
                ok = ok and t == fmt(model)
            r['match'] = ok
        except Exception as e:  # noqa: BLE001
            r.update(match=False, error=scrub(e, url))
        rows.append(r)
    return {'block': b, 'ens': ens, 'agents': rows, 'match': all(x['match'] for x in rows)}


def sample_hedera(url, b, read=None, chain=None):
    read = read or (lambda a: mhed.read_hedera(url, HED['warrant'], HED['fund'], a['agentId'], b))
    chain = chain or (lambda a: mhed.chain_status(url, HED['warrant'], a['agentId'], b))
    rows = []
    for a in HED['agents']:
        r = {'agent': a['name'], 'agentId': a['agentId']}
        try:
            s, extra = retry(lambda: read(a))
            model = mhed.hedera_status(s)
            ch = tuple(retry(lambda: chain(a)))
            const_ok = extra['n_stale_contract'] == 2 and extra['fund_end'] == s['end_time']
            r.update(model=list(model), chain=list(ch), constantsOk=const_ok, match=mhed.same(model, ch) and const_ok)
        except Exception as e:  # noqa: BLE001
            r.update(match=False, error=scrub(e, url))
        rows.append(r)
    return {'block': b, 'agents': rows, 'match': all(x['match'] for x in rows)}


# ------------------------------------------------------------------ the rule (pure)

def verdict(chain, sampled_rows, event_rows):
    n = len(sampled_rows)
    ok = sum(r['match'] for r in sampled_rows)
    errs = [r['block'] for r in sampled_rows + event_rows if any('error' in a for a in r['agents'])]
    out = {'samples': n, 'matches': ok, 'mismatchBlocks': [r['block'] for r in sampled_rows if not r['match']],
           'eventSamples': len(event_rows), 'eventMatches': sum(r['match'] for r in event_rows),
           'eventMismatchBlocks': [r['block'] for r in event_rows if not r['match']], 'errorBlocks': errs}
    if chain == 'sepolia':
        ens = [r for r in sampled_rows if r['ens']]
        out['ensSamples'] = len(ens)
        out['ensMatches'] = sum(r['match'] for r in ens)
    need = n >= 200 and (chain != 'sepolia' or out['ensSamples'] >= 200)
    out['pass'] = need and ok == n and out['eventMatches'] == len(event_rows) and not errs
    return out


def statuses_seen(rows):
    seen = {}
    for r in rows:
        for a in r['agents']:
            if 'chain' in a:
                k = f'{a["agent"]} {a["chain"][0]}/{a["chain"][1]}'
                seen[k] = seen.get(k, 0) + 1
    return seen


# ------------------------------------------------------------------ the run

def windows(surl, dry):
    sep_start = min(a['bindBlock'] for a in SEP['agents'])
    hed_start = min(a['bindBlock'] for a in HED['agents'])
    s_fin = block_num(surl, 'finalized')
    h_latest = block_num(HASHIO, 'latest')
    s_fin_ts, h_ts = block_ts(surl, s_fin), block_ts(HASHIO, h_latest)
    complete = {'sepolia': s_fin_ts >= END_TIME, 'hedera': h_ts >= END_TIME}
    if not dry and not all(complete.values()):
        sys.exit(f'END_TIME {END_TIME} not yet past on every chain (finalized/latest timestamps: sepolia {s_fin_ts}, '
                 f'hedera {h_ts}); the full run waits')
    s_end = last_block_at(surl, END_TIME, sep_start, s_fin) if complete['sepolia'] else s_fin
    h_end = last_block_at(HASHIO, END_TIME, hed_start, h_latest) if complete['hedera'] else h_latest
    return {'sepolia': {'start': sep_start, 'end': s_end, 'complete': complete['sepolia']},
            'hedera': {'start': hed_start, 'end': h_end, 'complete': complete['hedera']}}


def run(dry, out, workers):
    surl = sepolia_url()
    t0 = time.time()
    try:
        win = windows(surl, dry)
    except Exception as e:  # noqa: BLE001
        sys.exit(f'window read failed: {scrub(e, surl)}')
    w = win['sepolia']
    s_ev = [a['bindBlock'] for a in SEP['agents']] + [a['qBlock'] for a in SEP['agents'] if a['qBlock']] + [SEP['namesBlock'] + 1]
    s_samp, s_evb = plan('sepolia', w['start'], w['end'], SEP['namesBlock'], s_ev)
    h = win['hedera']
    h_samp, h_evb = plan('hedera', h['start'], h['end'], events=[a['bindBlock'] for a in HED['agents']])
    if dry:  # 3 per chain: the first, a middle and the last planned sample (covers pre-names / ENS on Sepolia)
        s_samp = [s_samp[0], s_samp[len(s_samp) // 2], s_samp[-1]]
        h_samp = [h_samp[0], h_samp[len(h_samp) // 2], h_samp[-1]]
        s_evb, h_evb = [], []
    timing = {}

    def go(chain, blocks):
        t = time.time()
        with cf.ThreadPoolExecutor(workers) as ex:
            if chain == 'sepolia':
                rows = list(ex.map(lambda b: sample_sepolia(surl, b, b >= SEP['namesBlock']), blocks))
            else:
                rows = list(ex.map(lambda b: sample_hedera(HASHIO, b), blocks))
        timing[chain] = timing.get(chain, 0) + time.time() - t
        return rows

    s_rows, s_erows = go('sepolia', s_samp), go('sepolia', s_evb)
    h_rows, h_erows = go('hedera', h_samp), go('hedera', h_evb)
    res = {'sepolia': verdict('sepolia', s_rows, s_erows), 'hedera': verdict('hedera', h_rows, h_erows)}
    for c, rows in (('sepolia', s_rows + s_erows), ('hedera', h_rows + h_erows)):
        res[c]['statusesSeen'] = statuses_seen(rows)
        res[c]['window'] = win[c]
        res[c]['secondsPerSample'] = round(timing[c] / max(1, len(rows)), 2)
    full_blocks = {'sepolia': len(plan('sepolia', w['start'], w['end'], SEP['namesBlock'], s_ev)[0]) + 3 * len(s_ev),
                   'hedera': len(plan('hedera', h['start'], h['end'])[0]) + 9}
    est = {c: round(full_blocks[c] * res[c]['secondsPerSample'] / 60, 1) for c in res}
    doc = {'question': QUESTION, 'passRule': PASS_RULE, 'mode': 'dry (3 samples per chain; not the result)' if dry else 'full',
           'seed': SEED, 'endTime': END_TIME, 'workers': workers,
           'sampling': (f'stratified, seed {SEED}: Sepolia {N_MAIN} strata over [namesBlock, end] (status + ENS) and '
                        f'{N_PRE} over [bind, namesBlock) (status only); Hedera {N_MAIN} strata over [bind, end]; plus '
                        f'event blocks (binds, quarantine latches, names) -1/0/+1'),
           'sepolia': res['sepolia'], 'hedera': res['hedera'],
           'pass': res['sepolia']['pass'] and res['hedera']['pass'],
           'rows': {'sepolia': s_rows, 'sepoliaEvents': s_erows, 'hedera': h_rows, 'hederaEvents': h_erows},
           'models': {'sepolia': 'model/warrant.py', 'hedera': 'model/hedera.py'},
           'computedUtc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'wallSeconds': round(time.time() - t0, 1),
           'method': ('script/evals/e2.py: the independent models (model/warrant.py, model/hedera.py) read raw storage '
                      'at each sampled block on the live chains and are compared with status() at the same block; on '
                      'Sepolia the ENS warrant text through the Universal Resolver at the same block')}
    if dry:
        doc['estimatedFullRunMinutes'] = est
        doc['estimatedFullRunBlocks'] = full_blocks
    if out:
        pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(out).write_text(json.dumps(doc, indent=1) + '\n')
    for c in ('sepolia', 'hedera'):
        r = res[c]
        print(f"{c}: window {r['window']['start']}..{r['window']['end']} (complete {r['window']['complete']}); "
              f"{r['matches']}/{r['samples']} samples match" + (f", ENS {r['ensMatches']}/{r['ensSamples']}" if c == 'sepolia' else '')
              + f"; events {r['eventMatches']}/{r['eventSamples']}; errors {len(r['errorBlocks'])}; "
              f"{r['secondsPerSample']} s/sample; seen {r['statusesSeen']}")
    if dry:
        print(f'estimated full run: {est} minutes ({full_blocks} blocks, {workers} workers per chain, run one chain after the other)')
    print('pass' if doc['pass'] else 'FAIL (dry: the >= 200 rule cannot hold on 3 samples)' if dry else 'FAIL')
    return doc


# ------------------------------------------------------------------ selftest (offline)

def selftest():
    # 1. sampling: deterministic, inside the window, one per stratum, >= 200 status and ENS samples
    a = plan('sepolia', 12_268_134, 12_290_000, 12_271_818, [12_268_134, 12_272_705])
    assert a == plan('sepolia', 12_268_134, 12_290_000, 12_271_818, [12_268_134, 12_272_705])
    s, ev = a
    assert len([b for b in s if b >= 12_271_818]) == N_MAIN and len(s) == N_MAIN + N_PRE, len(s)
    assert all(12_268_134 <= b <= 12_290_000 for b in s + ev) and not set(s) & set(ev)
    h, _ = plan('hedera', 43_952_872, 43_999_000)
    assert len(h) == N_MAIN and h == sorted(h)
    # 2. ENS: calldata layout and the decoder (a hand-built resolve() return of "ACTIVE/NONE;since=1")
    cd = ur_calldata('kestrel', '0x' + '7d' * 32)
    assert cd.startswith(msep.selector('resolve(bytes,bytes)')) and len(cd[10:]) % 64 == 0
    txt = b'ACTIVE/NONE;since=1'
    inner = f'{32:064x}' + _enc_bytes(txt)
    ret = '0x' + f'{64:064x}' + '00' * 12 + 'ee' * 20 + _enc_bytes(bytes.fromhex(inner))
    assert ur_text(ret) == ('ACTIVE/NONE;since=1', '0x' + 'ee' * 20), ur_text(ret)
    # 3. one sample with fake readers: a match, then a PLANTED mismatch in each comparison must fail
    base = msep._base(block=5010)
    extra = {'block': 5010, 'obs_ref_fresh': True, 'obs_breach_seq': base['breach_seq']}
    good = msep.sepolia_status(base)
    rd = lambda a: (dict(base), dict(extra))  # noqa: E731
    r = sample_sepolia('x', 5010, True, read=rd, chain=lambda a: good, text=lambda a: fmt(good))
    assert r['match'], r
    bad_chain = (good[0], 'BREACHES', good[2]) if good[1] != 'BREACHES' else (good[0], 'NONE', good[2])
    assert not sample_sepolia('x', 5010, True, read=rd, chain=lambda a: bad_chain, text=lambda a: fmt(good))['match']
    assert not sample_sepolia('x', 5010, True, read=rd, chain=lambda a: good, text=lambda a: 'QUARANTINED/BREACHES;since=1')['match']
    assert not sample_sepolia('x', 5010, True, read=lambda a: (dict(base), dict(extra, obs_ref_fresh=False)),
                              chain=lambda a: good, text=lambda a: fmt(good))['match']
    def boom(a):
        raise RuntimeError('read failed at http://secret.example/key')
    e = sample_sepolia('http://secret.example/key', 5010, False, read=boom, chain=lambda a: good)
    assert not e['match'] and 'secret' not in json.dumps(e), e
    hb = mhed._base()
    hgood = mhed.hedera_status(hb)
    hx = {'block': 1, 'n_stale_contract': 2, 'fund_end': hb['end_time']}
    assert sample_hedera('x', 1, read=lambda a: (dict(hb), dict(hx)), chain=lambda a: hgood)['match']
    assert not sample_hedera('x', 1, read=lambda a: (dict(hb), dict(hx)),
                             chain=lambda a: ('QUARANTINED', 'DRAWDOWN', 7))['match']
    assert not sample_hedera('x', 1, read=lambda a: (dict(hb), dict(hx, n_stale_contract=3)), chain=lambda a: hgood)['match']
    # 4. the rule: 200 matching samples pass; one planted mismatch, an error, or too few samples fail
    ok_row = {'block': 1, 'ens': True, 'agents': [{'match': True}], 'match': True}
    rows = [dict(ok_row, block=i) for i in range(200)]
    assert verdict('sepolia', rows, [])['pass'] and verdict('hedera', rows, [])['pass']
    planted = rows[:-1] + [dict(ok_row, block=199, match=False, agents=[{'match': False}])]
    assert not verdict('sepolia', planted, [])['pass'] and verdict('sepolia', planted, [])['mismatchBlocks'] == [199]
    assert not verdict('hedera', rows[:199], [])['pass']
    assert not verdict('hedera', rows, [dict(ok_row, match=False, agents=[{'match': False, 'error': 'x'}])])['pass']
    assert not verdict('sepolia', [dict(r, ens=i >= 10) for i, r in enumerate(rows)], [])['pass']  # < 200 ENS
    print('e2 selftest OK')


if __name__ == '__main__':
    a = sys.argv[1:]
    arg = lambda k, d=None: a[a.index(k) + 1] if k in a else d  # noqa: E731
    if a[:1] in (['selftest'], ['--selftest']):
        selftest()
    elif a[:1] in (['dry'], ['--dry']):
        run(True, arg('--out'), int(arg('--workers', 4)))
    elif a[:1] == ['run']:
        d = run(False, arg('--out', str(ROOT / 'eval' / 'results' / 'E2.json')), int(arg('--workers', 4)))
        sys.exit(0 if d['pass'] else 1)
    else:
        print(__doc__)
        sys.exit(2)
