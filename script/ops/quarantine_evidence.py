#!/usr/bin/env python3
"""Quarantine evidence on Ethereum Sepolia (11155111): the two referee `quarantine` transactions (audits/runs.json,
purpose 'referee quarantine', status ok) and the ERC-8004 Validation response of 0 each one wrote (F-036).
Read-only: it sends nothing. Every value in the record is read from audits/runs.json, agents/fleet.json or the chain,
never typed.

  quarantine_evidence.py write       derive and write audits/quarantine/sepolia.json (refuses on any problem below)
  quarantine_evidence.py check       re-judge the written record offline (no RPC); prints one line per agent
  quarantine_evidence.py --selftest  offline tests of the pure logic, each refusal with a positive control

Per Sepolia curator in agents/fleet.json (its agentId and vault), from the LAST recorded ok 'referee quarantine' tx
for that agent:
- the receipt: status 1, `to` the WarrantRegistry, and in it, in this order, the registry's
  `Quarantined(agentId, vault, reason)`, the Validation registry's `ValidationResponse(validator, agentId,
  requestHash, response, responseURI, responseHash, tag)` and the registry's `Recorded(agentId, requestHash,
  responseHash)`. Refused (qe-1) if `RecordPending` appears, (qe-2) if any of the three is missing, (qe-3) if the
  response is not 0, (qe-4) if the tag is not `warrant:v1`, (qe-5) if the validator is not the WarrantRegistry,
  (qe-6) if the request hash differs between the events and `WarrantRegistry.warrant(id).requestHash`, (qe-7) if the
  responseHash differs between the events or from keccak256(abi.encode(agentId, vault, reason, qBlock)) (the
  registry's own formula), the vault differs from the fleet's, or qBlock is not the receipt's block;
- `getValidationStatus(requestHash)` at one recorded reading block: (qe-8) response 0, tag `warrant:v1`, validator
  the registry, agentId the agent, responseHash the one written, lastUpdate > 0;
- (qe-9) the RPC's chainId is 11155111 and the registry's VALIDATION() is the spec's ERC-8004 Validation registry.
Offline (`check`, `load()`) the record is also held to (qe-10): its agents are exactly agents/fleet.json's Sepolia
curators (name, agentId, vault), every status and warrant read is at `readingBlock`, and `warrant.qReason` equals the
Quarantined event's `reason`. The offline `check` trusts the recorded `expectedResponseHash` (recomputing it needs
`cast abi-encode`; `write` derives it from the registry's formula, and qe-7 holds the events to it).

For status.py: `load()` returns the record after re-judging it offline (refuses on a problem), so a status row can be
derived as `{a['agent']: a['status']['response'] == 0 for a in load()['agents']}` with the tx hash at a['tx'].
"""
import json, pathlib, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
sys.path.insert(0, str(ROOT / 'script' / 'ops'))
import wt  # noqa: E402
import gf_live  # noqa: E402  (the spec §3 ERC-8004 addresses)

CHAIN = 'sepolia'
CHAIN_ID = 11155111
OUT = ROOT / 'audits' / 'quarantine' / 'sepolia.json'
TAG = 'warrant:v1'                       # WarrantCore.TAG
RESPONSE_URI = 'warrantine:quarantine:v1'  # WarrantCore.RESPONSE_URI
SIG = {'Quarantined': 'Quarantined(uint256,address,uint8)',
       'Recorded': 'Recorded(uint256,bytes32,bytes32)',
       'RecordPending': 'RecordPending(uint256,bytes32)',
       'ValidationResponse': 'ValidationResponse(address,uint256,bytes32,uint8,string,bytes32,string)'}
STATUS_SIG = 'getValidationStatus(bytes32)(address,uint256,uint8,bytes32,string,uint256)'
WARRANT_WORDS = ('vault', 'bindBlock', 'synced', 'hook', 'qBlock', 'qReason', 'maxBreaches', 'owner', 'voidBlock',
                 'voidReason', 'wallet', 'maxBondBurn', 'minBond', 'acc', 'requestHash', 'policyHash')


def topic(sig):
    return subprocess.run(['cast', 'keccak', sig], capture_output=True, text=True, check=True).stdout.strip().lower()


def hx(x):
    return int(x, 16) if isinstance(x, str) else int(x)


def b32(x):
    return '0x' + ('%064x' % hx(x))


def addr(word):
    return '0x' + ('%064x' % hx(word))[-40:]


def words(data):
    d = data[2:] if data.startswith('0x') else data
    return [d[i:i + 64] for i in range(0, len(d), 64)]


def abi_string(data, off):
    """The ABI string at byte offset `off` of `data` (hex, no selector)."""
    d = data[2:] if data.startswith('0x') else data
    o = off * 2
    n = int(d[o:o + 64], 16)
    return bytes.fromhex(d[o + 64:o + 64 + 2 * n]).decode()


def decode(logs, registry, validation, topics):
    """The registry's Quarantined / Recorded / RecordPending and the Validation registry's ValidationResponse, in log
    order, each with the receipt's own logIndex; other emitters and topics are ignored."""
    out = []
    for l in logs:
        a = (l.get('address') or '').lower()
        t = [x.lower() for x in l.get('topics') or []]
        if not t:
            continue
        data = l.get('data') or '0x'
        w = words(data)
        li = l.get('logIndex')
        li = hx(li) if li is not None else None
        if a == registry.lower() and t[0] == topics['Quarantined']:
            out.append({'event': 'Quarantined', 'logIndex': li, 'agentId': hx(t[1]), 'vault': addr(t[2]),
                        'reason': int(w[0], 16)})
        elif a == registry.lower() and t[0] == topics['Recorded']:
            out.append({'event': 'Recorded', 'logIndex': li, 'agentId': hx(t[1]), 'requestHash': '0x' + w[0],
                        'responseHash': '0x' + w[1]})
        elif a == registry.lower() and t[0] == topics['RecordPending']:
            out.append({'event': 'RecordPending', 'logIndex': li, 'agentId': hx(t[1]), 'requestHash': '0x' + w[0]})
        elif a == validation.lower() and t[0] == topics['ValidationResponse']:
            out.append({'event': 'ValidationResponse', 'logIndex': li, 'emitter': a, 'validator': addr(t[1]),
                        'agentId': hx(t[2]), 'requestHash': b32(t[3]), 'response': int(w[0], 16),
                        'responseURI': abi_string(data, int(w[1], 16)), 'responseHash': '0x' + w[2],
                        'tag': abi_string(data, int(w[3], 16))})
    return out


def tx_problems(name, agent_id, vault, registry, evs, receipt_block, warrant_rh, want_resp_hash):
    """Every reason the tx is not proven to have quarantined `agent_id` and written a terminal 0 (pure)."""
    p = []
    by = {}
    for e in evs:
        if e.get('agentId') == agent_id:
            by.setdefault(e['event'], []).append(e)
    if 'RecordPending' in by:
        p.append(f'{name}: RecordPending emitted instead of Recorded (qe-1)')
    for k in ('Quarantined', 'ValidationResponse', 'Recorded'):
        if len(by.get(k, [])) != 1:
            p.append(f'{name}: {len(by.get(k, []))} {k} event(s) for agent {agent_id}, want 1 (qe-2)')
    if p:
        return p
    q, v, r = by['Quarantined'][0], by['ValidationResponse'][0], by['Recorded'][0]
    if not q['logIndex'] < v['logIndex'] < r['logIndex']:
        p.append(f'{name}: event order {q["logIndex"]}, {v["logIndex"]}, {r["logIndex"]} is not '
                 'Quarantined < ValidationResponse < Recorded (qe-2)')
    if v['response'] != 0:
        p.append(f'{name}: ValidationResponse response {v["response"]}, want 0 (qe-3)')
    if v['tag'] != TAG or v['responseURI'] != RESPONSE_URI:
        p.append(f'{name}: tag {v["tag"]!r} / responseURI {v["responseURI"]!r}, want {TAG!r} / {RESPONSE_URI!r} (qe-4)')
    if v['validator'].lower() != registry.lower():
        p.append(f'{name}: validator {v["validator"]} is not the WarrantRegistry {registry} (qe-5)')
    if not (v['requestHash'] == r['requestHash'] == warrant_rh.lower()):
        p.append(f'{name}: requestHash differs: response {v["requestHash"]}, Recorded {r["requestHash"]}, '
                 f'warrant {warrant_rh} (qe-6)')
    if not (v['responseHash'] == r['responseHash'] == want_resp_hash.lower()):
        p.append(f'{name}: responseHash differs: response {v["responseHash"]}, Recorded {r["responseHash"]}, '
                 f'registry formula {want_resp_hash} (qe-7)')
    if q['vault'].lower() != vault.lower():
        p.append(f'{name}: Quarantined vault {q["vault"]} is not the fleet vault {vault} (qe-7)')
    return p


def status_problems(name, agent_id, registry, st, written_resp_hash):
    """getValidationStatus at the reading block (pure; qe-8)."""
    p = []
    if st['response'] != 0:
        p.append(f'{name}: getValidationStatus response {st["response"]}, want 0 (qe-8)')
    if st['tag'] != TAG:
        p.append(f'{name}: getValidationStatus tag {st["tag"]!r}, want {TAG!r} (qe-8)')
    if st['validator'].lower() != registry.lower():
        p.append(f'{name}: getValidationStatus validator {st["validator"]} is not the registry (qe-8)')
    if st['agentId'] != agent_id:
        p.append(f'{name}: getValidationStatus agentId {st["agentId"]}, want {agent_id} (qe-8)')
    if st['responseHash'].lower() != written_resp_hash.lower():
        p.append(f'{name}: getValidationStatus responseHash {st["responseHash"]} is not the one written (qe-8)')
    if not st['lastUpdate'] > 0:
        p.append(f'{name}: getValidationStatus lastUpdate 0 (qe-8)')
    return p


def chain_problems(chain_id, validation):
    p = []
    if chain_id != CHAIN_ID:
        p.append(f'RPC chainId {chain_id}, want {CHAIN_ID} (qe-9)')
    if validation.lower() != gf_live.VALIDATION.lower():
        p.append(f'registry VALIDATION() {validation} is not the ERC-8004 Validation registry {gf_live.VALIDATION} (qe-9)')
    return p


def fleet_curators():
    return json.loads((ROOT / 'agents' / 'fleet.json').read_text())['sepolia']['curators']


def record_problems(rec, curators=None):
    """Re-judge a written record offline (the `check` mode and `load`); `curators` defaults to agents/fleet.json's."""
    p = chain_problems(rec['chainId'], rec['validation'])
    curators = fleet_curators() if curators is None else curators
    want = sorted((c['name'], c['agentId'], c['vault'].lower()) for c in curators)
    have = sorted((a['agent'], a['agentId'], a['vault'].lower()) for a in rec['agents'])
    if have != want:
        p.append(f'agents {have} are not the fleet curators {want} (qe-10)')
    for a in rec['agents']:
        for k in ('status', 'warrant'):
            if a[k].get('block') != rec.get('readingBlock'):
                p.append(f'{a["agent"]}: {k} read at block {a[k].get("block")}, not readingBlock '
                         f'{rec.get("readingBlock")} (qe-10)')
        qs = [e for e in a['events'] if e['event'] == 'Quarantined' and e.get('agentId') == a['agentId']]
        if 'qReason' in a['warrant'] and len(qs) == 1 and a['warrant']['qReason'] != qs[0]['reason']:
            p.append(f'{a["agent"]}: warrant qReason {a["warrant"]["qReason"]} is not the Quarantined reason '
                     f'{qs[0]["reason"]} (qe-10)')
        evs = a['events']
        p += tx_problems(a['agent'], a['agentId'], a['vault'], rec['registry'], evs, a['block'],
                         a['warrant']['requestHash'], a['expectedResponseHash'])
        p += status_problems(a['agent'], a['agentId'], rec['registry'], a['status'], a['expectedResponseHash'])
        if a['warrant']['qBlock'] != a['block']:
            p.append(f'{a["agent"]}: warrant qBlock {a["warrant"]["qBlock"]} is not the tx block {a["block"]} (qe-7)')
    if not rec['agents']:
        p.append('no agent in the record')
    return p


def load():
    rec = json.loads(OUT.read_text())
    p = record_problems(rec)
    if p:
        wt.refuse('quarantine evidence: ' + '; '.join(p))
    return rec


# ------------------------------------------------------------------ live

def read_warrant(reg, agent_id, block):
    raw = wt.cast(CHAIN, 'call', reg, 'warrant(uint256)', str(agent_id), block=block)
    w = words(raw)
    if len(w) != len(WARRANT_WORDS):
        wt.refuse(f'warrant({agent_id}): {len(w)} words, want {len(WARRANT_WORDS)}')
    out = {}
    for k, x in zip(WARRANT_WORDS, w):
        out[k] = addr(x) if k in ('vault', 'hook', 'owner', 'wallet') else ('0x' + x if k in (
            'requestHash', 'policyHash') else int(x, 16))
    return out


def response_hash(agent_id, vault, reason, qblock):
    enc = wt.run(['cast', 'abi-encode', 'f(uint256,address,uint8,uint64)', str(agent_id), vault, str(reason),
                  str(qblock)])
    return wt.run(['cast', 'keccak', enc]).lower()


def write():
    wt.load_env()
    fleet = json.loads((ROOT / 'agents' / 'fleet.json').read_text())['sepolia']
    reg = fleet['registry']
    topics = {k: topic(v) for k, v in SIG.items()}
    chain_id = int(wt.cast(CHAIN, 'chain-id'))
    read_block = wt.block_number(CHAIN)
    validation = wt.call(CHAIN, reg, 'VALIDATION()(address)', block=read_block)[0]
    probs = chain_problems(chain_id, validation)

    runs = json.loads((ROOT / 'audits' / 'runs.json').read_text())
    runs = runs if isinstance(runs, list) else runs.get('runs', [])
    agents = []
    for c in fleet['curators']:
        name, aid, vault = c['name'], c['agentId'], c['vault']
        recs = [r for r in runs if r.get('chain') == CHAIN and r.get('purpose') == 'referee quarantine'
                and r.get('status') == 'ok' and r.get('agent') == name and (r.get('to') or '').lower() == reg.lower()]
        if not recs:
            probs.append(f'{name}: no ok referee quarantine in audits/runs.json')
            continue
        src = recs[-1]
        rc = json.loads(wt.cast(CHAIN, 'receipt', src['tx'], '--json'))
        blk = hx(rc['blockNumber'])
        if hx(rc.get('status', '0x0')) != 1 or (rc.get('to') or '').lower() != reg.lower():
            probs.append(f'{name}: receipt status {rc.get("status")} / to {rc.get("to")} (qe-2)')
        evs = decode(rc.get('logs') or [], reg, validation, topics)
        w = read_warrant(reg, aid, read_block)
        q = next((e for e in evs if e['event'] == 'Quarantined' and e['agentId'] == aid), None)
        want = response_hash(aid, vault, q['reason'], blk) if q else '0x' + '0' * 64
        probs += tx_problems(name, aid, vault, reg, evs, blk, w['requestHash'], want)
        s = wt.call(CHAIN, validation, STATUS_SIG, w['requestHash'], block=read_block)
        st = {'validator': s[0], 'agentId': wt.to_int(s[1]), 'response': wt.to_int(s[2]), 'responseHash': s[3].lower(),
              'tag': s[4], 'lastUpdate': wt.to_int(s[5]), 'block': read_block}
        probs += status_problems(name, aid, reg, st, want)
        if w['qBlock'] != blk:
            probs.append(f'{name}: warrant qBlock {w["qBlock"]} is not the tx block {blk} (qe-7)')
        agents.append({'agent': name, 'agentId': aid, 'vault': vault, 'tx': src['tx'], 'block': blk,
                       'recordedUtc': src.get('utc'), 'source': 'audits/runs.json referee quarantine (status ok)',
                       'events': evs, 'expectedResponseHash': want,
                       'warrant': {**w, 'block': read_block}, 'status': st})

    rec = {'chain': CHAIN, 'chainId': chain_id, 'registry': reg, 'validation': validation, 'readingBlock': read_block,
           'tag': TAG, 'agents': agents, 'problems': probs, 'utc': wt.now_utc(),
           'method': 'python3 script/ops/quarantine_evidence.py write (receipts by tx hash from audits/runs.json; '
                     'warrant() and getValidationStatus() at readingBlock)'}
    if not probs:
        probs += record_problems(rec)
    if probs:
        rec['problems'] = probs
        p = ROOT / 'output' / 'quarantine-evidence-failed.json'
        p.parent.mkdir(exist_ok=True)
        p.write_text(json.dumps(rec, indent=1) + '\n')
        wt.refuse('quarantine_evidence: ' + '; '.join(probs) + f' (written to {p.relative_to(ROOT)})')
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(rec, indent=1) + '\n')
    for a in agents:
        v = next(e for e in a['events'] if e['event'] == 'ValidationResponse')
        print(f"{a['agent']} {a['agentId']}: tx {a['tx']} block {a['block']:,}; events "
              f"{[e['event'] + '@' + str(e['logIndex']) for e in a['events']]}; response {v['response']} tag "
              f"{v['tag']!r} validator {v['validator']}; getValidationStatus@{read_block:,} response "
              f"{a['status']['response']} lastUpdate {a['status']['lastUpdate']}")
    print(f'written to {OUT.relative_to(ROOT)}')


def check():
    rec = load()
    for a in rec['agents']:
        print(f"{a['agent']} {a['agentId']}: QUARANTINED in {a['tx']} (block {a['block']:,}); ERC-8004 response "
              f"{a['status']['response']} tag {a['status']['tag']!r} at block {a['status']['block']:,}")
    print('quarantine evidence check ok')


# ------------------------------------------------------------------ selftest

def selftest():
    import copy
    REG, VAL, VAULT = '0x' + 'aa' * 20, '0x' + 'bb' * 20, '0x' + 'cc' * 20
    RH, RESP = '0x' + '11' * 32, '0x' + '22' * 32
    tp = {k: '0x' + ('%02x' % i) * 32 for i, k in enumerate(SIG, 1)}

    def enc_str(s):
        b = s.encode().hex()
        return '%064x' % len(s) + b + '0' * ((64 - len(b) % 64) % 64)

    def vr_data(resp=0, uri=RESPONSE_URI, rhash=RESP, tag=TAG):
        s1 = enc_str(uri)
        return '0x' + '%064x' % resp + '%064x' % 128 + rhash[2:] + '%064x' % (128 + len(s1) // 2) + s1 + enc_str(tag)

    def logs(resp=0, tag=TAG, validator=REG, pending=False, drop=None, aid=7, uri=RESPONSE_URI, dup=False):
        L = [{'address': REG, 'logIndex': '0x10', 'topics': [tp['Quarantined'], hex(aid), b32(VAULT)],
              'data': '0x' + '%064x' % 3},
             {'address': VAL, 'logIndex': '0x11', 'topics': [tp['ValidationResponse'], b32(validator), hex(aid), RH],
              'data': vr_data(resp, uri=uri, tag=tag)},
             {'address': '0x' + 'dd' * 20, 'logIndex': '0x12', 'topics': [tp['Recorded'], hex(aid)], 'data': '0x'},
             ({'address': REG, 'logIndex': '0x13', 'topics': [tp['RecordPending'], hex(aid)], 'data': '0x' + RH[2:]}
              if pending else
              {'address': REG, 'logIndex': '0x13', 'topics': [tp['Recorded'], hex(aid)], 'data': '0x' + RH[2:] + RESP[2:]})]
        if dup:  # a second ValidationResponse for the same agent in the same receipt
            L.insert(2, dict(L[1], logIndex='0x12'))
        return [l for l in L if l['topics'][0] != (tp[drop] if drop else None)]

    def probs(**k):
        return tx_problems('x', 7, VAULT, REG, decode(logs(**k), REG, VAL, tp), 100, RH, RESP)

    ev = decode(logs(), REG, VAL, tp)
    assert [e['event'] for e in ev] == ['Quarantined', 'ValidationResponse', 'Recorded'], 'another emitter ignored'
    v = ev[1]
    assert (v['validator'], v['agentId'], v['requestHash'], v['response'], v['responseURI'], v['responseHash'],
            v['tag'], v['logIndex']) == (REG, 7, RH, 0, RESPONSE_URI, RESP, TAG, 17), v
    assert ev[0] == {'event': 'Quarantined', 'logIndex': 16, 'agentId': 7, 'vault': VAULT, 'reason': 3}
    assert probs() == [], 'control: a clean quarantine'
    assert any('qe-1' in x for x in probs(pending=True)), 'RecordPending refused'
    for k in ('Quarantined', 'ValidationResponse', 'Recorded'):
        assert any('qe-2' in x and k in x for x in probs(drop=k)), f'missing {k} refused'
    assert any('qe-2' in x for x in tx_problems('x', 8, VAULT, REG, ev, 100, RH, RESP)), 'events for another agent'
    assert any('qe-3' in x for x in probs(resp=100)), 'a non-zero response refused'
    assert any('qe-4' in x for x in probs(tag='warrant:v2')), 'a foreign tag refused'
    # tools r1-m2: the responseURI half of qe-4 and the duplicate-event half of qe-2, each with its control
    assert any('qe-4' in x and 'responseURI' in x for x in probs(uri='warrantine:quarantine:v2')), 'a foreign URI'
    assert probs(uri=RESPONSE_URI) == [], 'PC: the WarrantCore responseURI'
    assert any('qe-2' in x and '2 ValidationResponse' in x for x in probs(dup=True)), 'two ValidationResponse refused'
    assert probs(dup=False) == [], 'PC: one ValidationResponse'
    assert any('qe-5' in x for x in probs(validator='0x' + 'ee' * 20)), 'a foreign validator refused'
    assert any('qe-6' in x for x in tx_problems('x', 7, VAULT, REG, ev, 100, '0x' + '33' * 32, RESP)), 'qe-6'
    assert any('qe-7' in x for x in tx_problems('x', 7, VAULT, REG, ev, 100, RH, '0x' + '44' * 32)), 'qe-7 hash'
    assert any('qe-7' in x for x in tx_problems('x', 7, '0x' + 'ff' * 20, REG, ev, 100, RH, RESP)), 'qe-7 vault'
    swapped = copy.deepcopy(ev)
    swapped[0]['logIndex'] = 99
    assert any('order' in x for x in tx_problems('x', 7, VAULT, REG, swapped, 100, RH, RESP)), 'qe-2 order'
    st = {'validator': REG, 'agentId': 7, 'response': 0, 'responseHash': RESP, 'tag': TAG, 'lastUpdate': 5}
    assert status_problems('x', 7, REG, st, RESP) == [], 'control: status'
    for k, bad in (('response', 100), ('tag', ''), ('validator', VAL), ('agentId', 8), ('responseHash', RH),
                   ('lastUpdate', 0)):
        assert any('qe-8' in x for x in status_problems('x', 7, REG, {**st, k: bad}, RESP)), f'qe-8 {k}'
    assert chain_problems(CHAIN_ID, gf_live.VALIDATION) == [], 'control: chain'
    assert any('qe-9' in x for x in chain_problems(1, gf_live.VALIDATION)), 'qe-9 chainId'
    assert any('qe-9' in x for x in chain_problems(CHAIN_ID, VAL)), 'qe-9 validation address'
    fl = [{'name': 'x', 'agentId': 7, 'vault': VAULT.upper().replace('0X', '0x')}]
    rec = {'chainId': CHAIN_ID, 'validation': gf_live.VALIDATION, 'registry': REG, 'readingBlock': 200,
           'agents': [{'agent': 'x', 'agentId': 7, 'vault': VAULT, 'block': 100, 'events': ev,
                       'status': {**st, 'block': 200}, 'expectedResponseHash': RESP,
                       'warrant': {'requestHash': RH, 'qBlock': 100, 'qReason': 3, 'block': 200}}]}
    assert record_problems(rec, fl) == [], 'control: record'
    bad = copy.deepcopy(rec)
    bad['agents'][0]['warrant']['qBlock'] = 99
    assert any('qBlock' in x for x in record_problems(bad, fl)), 'qe-7 qBlock'
    assert any('no agent in the record' in x for x in record_problems({**rec, 'agents': []}, fl))
    # tools r1-m3 (qe-10): the fleet's agents, one reading block, the warrant's qReason; each with its control
    two = fl + [{'name': 'y', 'agentId': 8, 'vault': VAULT}]
    assert any('qe-10' in x and 'fleet curators' in x for x in record_problems(rec, two)), 'qe-10 an agent dropped'
    assert any('qe-10' in x for x in record_problems(rec, [dict(fl[0], agentId=9)])), 'qe-10 a foreign agentId'
    assert any('qe-10' in x for x in record_problems(rec, [dict(fl[0], name='z')])), 'qe-10 a foreign name'
    for k in ('status', 'warrant'):
        bad = copy.deepcopy(rec)
        bad['agents'][0][k]['block'] = 199
        assert any('qe-10' in x and 'readingBlock' in x for x in record_problems(bad, fl)), f'qe-10 {k} block'
    bad = copy.deepcopy(rec)
    bad['agents'][0]['warrant']['qReason'] = 2
    assert any('qe-10' in x and 'qReason' in x for x in record_problems(bad, fl)), 'qe-10 qReason'
    assert record_problems(copy.deepcopy(rec), fl) == [], 'PC: qe-10 (same agents, block and reason)'
    print('quarantine_evidence selftest ok')


if __name__ == '__main__':
    a = sys.argv[1:]
    if a == ['--selftest']:
        selftest()
    elif a == ['write']:
        write()
    elif a == ['check']:
        check()
    else:
        sys.exit(__doc__)
