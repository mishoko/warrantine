#!/usr/bin/env python3
"""E1, mirror fidelity, post hoc over the reference pool's whole history (pre-registered question: "Does every
reference-pool swap match its logged mainnet tick, with no foreign swapper?"; pass rule: "100% within the threshold;
0 foreign").

  python3 script/evals/e1.py run [--to BLOCK] [--rpc URL] [--runs PATH] [--out PATH] [--fresh]
  python3 script/evals/e1.py selftest

What it reads, all from chain except the published record of our own transactions:
- every Swap event of the reference pool from the pool's initialisation block (so "no swap before the
  pre-registration anchor" is checked too) to --to (default: the head minus 2), in 10-block chunks (the RPC's
  eth_getLogs limit);
- each swap transaction's sender (`from`), from chain;
- `audits/runs.json`: the mirror's own record of each swap (purpose "mirror swap"), with its mainnet block and
  logged target tick;
- mainnet: the ETH/USDC v4 pool's slot0 through StateView AT each logged mainnet block, inverted to the Sepolia
  orientation exactly as the mirror does, so the logged target is re-derived from mainnet, not trusted.

A swap passes when ALL hold:
  recorded   its transaction is a recorded mirror swap (status ok) in audits/runs.json;
  ours       the pool's `sender` is our mirror RefDriver and the transaction is from our relayer;
  target     the target re-derived from mainnet at the logged block is within 1 tick of the logged target (deviation
             001 replaced a truncating tick conversion by an exact port, which can move a boundary tick by one);
  fidelity   the tick the swap left the pool at (from its own Swap event) is within the threshold (< 2 ticks) of the
             re-derived target.
A swap failing `recorded` or `ours` is FOREIGN. The run passes when every swap passes, no swap precedes the
pre-registration anchor block, and every recorded mirror swap in the window has its Swap event (none missing).

Output: eval/results/E1.json (the summary and every swap row). The log scan is cached in output/e1/ so a rerun reads
only new blocks (--fresh rescans everything). Prints no secret: RPC URLs are read from .env and never printed.
"""
import json, os, pathlib, sys, time, urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
import wt  # noqa: E402  (the mirror's own tick math: sqrt_at / tick_at, and .env loading)

REF_POOL = '0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12'
POOL_INIT_BLOCK = 12265249
DRIVER = '0x5C79950039a5Ee6551dd430078F8735504Dc83C3'
RELAYER = '0x8c53DdcD411E7a6FF2A8cc061329AAbc4EbfdC81'
STATE_VIEW = '0x7ffe42c4a5deea5b0fec41c94c136cf115597227'
MAINNET_POOL_ID = '0x21c67e77068de97969ba93d4aab21826d33ca12bb9f565d8496e8fda8a82ca27'
T_SWAP = '0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67'  # v3 Swap(address,address,int256,int256,uint160,uint128,int24)
THRESHOLD = 2
TARGET_TOL = 1
CHUNK = 10
Q192 = 2 ** 192


# ------------------------------------------------------------------ the rule (pure; the selftest drives it)

def evaluate(swaps, records, senders, mainnet_ticks, anchor_block, window):
    """swaps: [{tx, block, logIndex, sender, tick}] from the pool's Swap events; records: runs.json entries;
    senders: {tx: from}; mainnet_ticks: {mainnetBlock: target tick re-derived from mainnet}; window: (from, to)."""
    mirror = {r['tx'].lower(): r for r in records
              if r.get('purpose') == 'mirror swap' and r.get('status') == 'ok' and r.get('chain', 'sepolia') == 'sepolia'}
    rows, foreign = [], []
    per_tx = {}
    for s in swaps:
        per_tx[s['tx'].lower()] = per_tx.get(s['tx'].lower(), 0) + 1
    for s in sorted(swaps, key=lambda x: (x['block'], x['logIndex'])):
        tx = s['tx'].lower()
        rec = mirror.get(tx)
        row = {'tx': tx, 'block': s['block'], 'tickAfter': s['tick'], 'poolSender': s['sender'].lower(),
               'from': (senders.get(tx) or '').lower()}
        row['recorded'] = rec is not None
        row['ours'] = row['poolSender'] == DRIVER.lower() and row['from'] == RELAYER.lower() and per_tx[tx] == 1
        row['beforeAnchor'] = s['block'] <= anchor_block
        if rec is not None:
            row['mainnetBlock'] = rec.get('mainnetBlock')
            row['loggedTarget'] = rec.get('targetTick')
            mt = mainnet_ticks.get(rec.get('mainnetBlock'))
            row['mainnetTarget'] = mt
            row['target'] = mt is not None and rec.get('targetTick') is not None and abs(mt - rec['targetTick']) <= TARGET_TOL
            row['fidelity'] = mt is not None and abs(s['tick'] - mt) < THRESHOLD
            row['recordBlockMatches'] = rec.get('block') == s['block']
        else:
            row['target'] = row['fidelity'] = row['recordBlockMatches'] = False
        row['foreign'] = not (row['recorded'] and row['ours'])
        row['pass'] = (not row['foreign'] and row['target'] and row['fidelity'] and row['recordBlockMatches']
                       and not row['beforeAnchor'])
        if row['foreign']:
            foreign.append(tx)
        rows.append(row)
    seen = {r['tx'] for r in rows}
    missing = sorted(t for t, r in mirror.items()
                     if window[0] <= (r.get('block') or -1) <= window[1] and t not in seen)
    before = [r['tx'] for r in rows if r['beforeAnchor']]
    n = len(rows)
    within = sum(1 for r in rows if r['pass'])
    return {
        'question': 'Does every reference-pool swap match its logged mainnet tick, with no foreign swapper?',
        'passRule': '100% within the threshold; 0 foreign',
        'window': {'fromBlock': window[0], 'toBlock': window[1], 'preregistrationAnchorBlock': anchor_block},
        'swaps': n, 'withinThreshold': within, 'foreign': len(foreign), 'foreignTxs': foreign,
        'swapsBeforeAnchor': before, 'recordedButMissingOnChain': missing,
        'pass': n == within and not foreign and not missing and not before,
        'rows': rows,
    }


# ------------------------------------------------------------------ chain reads

def rpc_call(url, method, params):
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode()
    for i in range(6):
        try:
            req = urllib.request.Request(url, body, {'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read())
            if 'error' in d:
                raise RuntimeError(str(d['error'])[:200])
            return d['result']
        except Exception as e:  # rate limits and timeouts: back off; the URL is never printed
            if i == 5:
                raise RuntimeError(f'{method} failed after retries: {str(e)[:200]}')
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f'{method} failed')


def s256(word):
    v = int(word, 16)
    return v - (1 << 256) if v >= (1 << 255) else v


def parse_swap(l):
    d = l['data'][2:]
    w = [d[i:i + 64] for i in range(0, len(d), 64)]
    return {'tx': l['transactionHash'].lower(), 'block': int(l['blockNumber'], 16), 'logIndex': int(l['logIndex'], 16),
            'sender': '0x' + l['topics'][1][-40:], 'sqrt': str(int(w[2], 16)), 'tick': s256(w[4])}


def scan(url, frm, to, cache_path, fresh):
    cache = {'pool': REF_POOL.lower(), 'scannedTo': frm - 1, 'swaps': []}
    if cache_path and cache_path.exists() and not fresh:
        c = json.loads(cache_path.read_text())
        if c.get('pool') == cache['pool'] and c.get('from') == frm:
            cache = c
    cache['from'] = frm
    b = cache['scannedTo'] + 1
    while b <= to:
        e = min(to, b + CHUNK - 1)
        logs = rpc_call(url, 'eth_getLogs', [{'address': REF_POOL, 'topics': [T_SWAP], 'fromBlock': hex(b), 'toBlock': hex(e)}])
        cache['swaps'] += [parse_swap(l) for l in logs if not l.get('removed')]
        cache['scannedTo'] = e
        b = e + 1
        if cache_path and (e - frm) // CHUNK % 50 == 0:
            cache_path.write_text(json.dumps(cache))
    if cache_path:
        cache_path.write_text(json.dumps(cache))
    return [s for s in cache['swaps'] if s['block'] <= to]


def mainnet_target_tick(url, block):
    """The mirror's target at `block`: StateView.getSlot0 on mainnet, sqrt inverted (floor(2^192 / s)), tick_at."""
    data = '0xc815641c' + MAINNET_POOL_ID[2:]  # getSlot0(bytes32)
    out = rpc_call(url, 'eth_call', [{'to': STATE_VIEW, 'data': data}, hex(block)])
    sqrt_main = int(out[2:66], 16)
    return wt.tick_at(Q192 // sqrt_main)


# ------------------------------------------------------------------ run

def run(args):
    wt.load_env()
    sep = args.get('--rpc') or os.environ.get('ETH_SEPOLIA_RPC_URL')
    main_url = os.environ.get('MAINNET_RPC_URL')
    if not sep or not main_url:
        wt.refuse('ETH_SEPOLIA_RPC_URL and MAINNET_RPC_URL are needed')
    runs = json.loads(pathlib.Path(args.get('--runs') or ROOT / 'audits' / 'runs.json').read_text())
    anchor = json.loads((ROOT / 'audits' / 'preregistration.anchor.json').read_text())['block']
    head = int(rpc_call(sep, 'eth_blockNumber', []), 16)
    to = int(args['--to']) if args.get('--to') else head - 2
    local = args.get('--rpc') is not None
    cache = None if local else ROOT / 'output' / 'e1' / 'scan.json'
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
    frm = int(args.get('--from') or POOL_INIT_BLOCK)
    swaps = scan(sep, frm, to, cache, '--fresh' in args)
    senders = {}
    for s in swaps:
        if s['tx'] not in senders:
            senders[s['tx']] = rpc_call(sep, 'eth_getTransactionByHash', [s['tx']])['from']
    mirror_recs = {r['tx'].lower(): r for r in runs if r.get('purpose') == 'mirror swap'}
    mt = {}
    for s in swaps:
        r = mirror_recs.get(s['tx'])
        if r and r.get('mainnetBlock') is not None and r['mainnetBlock'] not in mt:
            mt[r['mainnetBlock']] = mainnet_target_tick(main_url, r['mainnetBlock'])
    res = evaluate(swaps, runs, senders, mt, anchor, (frm, to))
    res['computedUtc'] = wt.now_utc()
    res['method'] = 'script/evals/e1.py (Swap events from chain; senders from chain; targets re-derived from mainnet StateView at each logged block)'
    out = pathlib.Path(args.get('--out') or ROOT / 'eval' / 'results' / 'E1.json')
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=1) + '\n')
    print(json.dumps({k: v for k, v in res.items() if k != 'rows'}, indent=1))
    return res


# ------------------------------------------------------------------ selftest: the attack and its positive control

def selftest():
    anchor, win = 100, (50, 200)
    good = {'tx': '0xaa', 'block': 120, 'logIndex': 0, 'sender': DRIVER, 'tick': 202359}
    rec = {'chain': 'sepolia', 'purpose': 'mirror swap', 'status': 'ok', 'tx': '0xaa', 'block': 120,
           'mainnetBlock': 7, 'targetTick': 202359}
    senders = {'0xaa': RELAYER}
    mt = {7: 202359}
    # positive control: a recorded swap from our driver and relayer, at its mainnet target, passes
    r = evaluate([good], [rec], senders, mt, anchor, win)
    assert r['pass'] and r['swaps'] == 1 and r['foreign'] == 0, r
    # attack 1: an unrecorded swap (someone else's, through any contract) on the pool is caught as foreign
    alien = {'tx': '0xbb', 'block': 130, 'logIndex': 0, 'sender': '0x' + '11' * 20, 'tick': 202000}
    r = evaluate([good, alien], [rec], {**senders, '0xbb': '0x' + '22' * 20}, mt, anchor, win)
    assert not r['pass'] and r['foreign'] == 1 and r['foreignTxs'] == ['0xbb'], r
    # attack 2: a swap through OUR driver that the record does not list (an unrecorded relayer swap) is foreign too
    sneaky = {'tx': '0xcc', 'block': 140, 'logIndex': 0, 'sender': DRIVER, 'tick': 202359}
    r = evaluate([good, sneaky], [rec], {**senders, '0xcc': RELAYER}, mt, anchor, win)
    assert not r['pass'] and r['foreignTxs'] == ['0xcc'], r
    # attack 3: a recorded tx hash replayed onto someone else's swap (sender not ours) is foreign
    r = evaluate([{**good, 'sender': '0x' + '33' * 20}], [rec], senders, mt, anchor, win)
    assert not r['pass'] and r['foreign'] == 1, r
    # attack 4: a recorded mirror swap whose logged target is not the mainnet price fails `target`
    r = evaluate([good], [rec], senders, {7: 202300}, anchor, win)
    assert not r['pass'] and r['foreign'] == 0 and r['withinThreshold'] == 0, r
    # attack 5: a recorded swap that left the pool 2 ticks off the target fails `fidelity` (threshold 2 is exclusive)
    r = evaluate([{**good, 'tick': 202361}], [rec], senders, mt, anchor, win)
    assert not r['pass'], r
    r = evaluate([{**good, 'tick': 202360}], [rec], senders, mt, anchor, win)  # PC: 1 tick of rounding passes
    assert r['pass'], r
    # attack 6: a recorded swap with no Swap event on chain (a record that claims a swap that did not happen)
    r = evaluate([], [rec], senders, mt, anchor, win)
    assert not r['pass'] and r['recordedButMissingOnChain'] == ['0xaa'], r
    # attack 7: a swap at or before the pre-registration anchor block fails
    r = evaluate([{**good, 'block': 100}], [{**rec, 'block': 100}], senders, mt, anchor, win)
    assert not r['pass'] and r['swapsBeforeAnchor'] == ['0xaa'], r
    # attack 8: two swaps in one recorded transaction (a second, unlogged move riding on a recorded tx) fail `ours`
    r = evaluate([good, {**good, 'logIndex': 1, 'tick': 202000}], [rec], senders, mt, anchor, win)
    assert not r['pass'] and r['foreign'] == 2, r
    # a failed (status FAILED) record does not make a swap recorded
    r = evaluate([good], [{**rec, 'status': 'FAILED'}], senders, mt, anchor, win)
    assert not r['pass'] and r['foreign'] == 1, r
    print('e1 selftest OK')


if __name__ == '__main__':
    a = sys.argv[1:]
    if a[:1] == ['selftest']:
        selftest()
    elif a[:1] == ['run']:
        opts, i = {}, 1
        while i < len(a):
            if a[i] in ('--to', '--rpc', '--runs', '--out', '--from'):
                opts[a[i]] = a[i + 1]
                i += 2
            else:
                opts[a[i]] = True
                i += 1
        res = run(opts)
        sys.exit(0 if res['pass'] else 1)
    else:
        print(__doc__)
