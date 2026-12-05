#!/usr/bin/env python3
"""A real ENS lookup of an agent's licence on Ethereum Sepolia (g4 D1(d)): `<label>.warrantine.eth`'s `warrant.*` text
records read through the ENS Universal Resolver at one recorded block, the way any ENS client reads them.
Read-only: it sends nothing. Every value is read from the chain or from audits/g2/names.json, never typed.

  lookup_evidence.py write [label]    read at the current block and write audits/g2/lookup-<label>.json (default
                                      kestrel); refuses on any problem below
  lookup_evidence.py check [label]    re-judge the written record offline (no RPC)
  lookup_evidence.py --selftest       offline tests of the judging logic, each refusal with a positive control

Refused when: (lk-1) the label is not in audits/g2/names.json; (lk-2) for any key, the Universal Resolver's resolver
for the name is not the WarrantResolver in names.json; (lk-3) a key in KEYS reads empty; (lk-4) the `warrant` text differs from
the registry's own status() at the same block, formatted as names_live.py formats it; (lk-5) the block is not an
integer or the block hash is missing; (lk-6) the record's Universal Resolver or chain is not names_live.UR on 11155111.
"""
import json, pathlib, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
sys.path.insert(0, str(ROOT / 'script' / 'ops'))

NAMES = ROOT / 'audits' / 'g2' / 'names.json'
UR = '0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe'  # names_live.UR; selftest checks they are equal
CHAIN_ID = 11155111
KEYS = ('warrant', 'warrant.breaches', 'warrant.bond', 'warrant.bondBurned', 'warrant.refAge', 'warrant.mode')


def out_path(label):
    return ROOT / 'audits' / 'g2' / f'lookup-{label}.json'


def problems(rec, names):
    errs = []
    entry = next((n for n in names.get('names', []) if n.get('label') == rec.get('label')), None)
    if entry is None:
        return [f"lk-1: {rec.get('label')} is not in audits/g2/names.json"]
    want = str(names.get('resolver', '')).lower()
    per = rec.get('urResolvers') or {}
    for k in KEYS:
        if str(per.get(k, '')).lower() != want:
            errs.append(f"lk-2: for {k} the Universal Resolver's resolver {per.get(k)} is not {names.get('resolver')}")
    for k in KEYS:
        if not rec.get('records', {}).get(k):
            errs.append(f'lk-3: {k} read empty')
    if rec.get('records', {}).get('warrant') != rec.get('statusFormatted'):
        errs.append(f"lk-4: warrant {rec.get('records', {}).get('warrant')!r} != status() {rec.get('statusFormatted')!r}")
    if not rec.get('blockHash') or not isinstance(rec.get('block'), int) or isinstance(rec.get('block'), bool):
        errs.append('lk-5: no block or block hash')
    if str(rec.get('universalResolver', '')).lower() != UR.lower() or rec.get('chain') != CHAIN_ID:
        errs.append(f"lk-6: Universal Resolver {rec.get('universalResolver')} on chain {rec.get('chain')}")
    return errs


def load(label='kestrel'):
    """The written record, re-judged offline. None if not written yet; exits on a problem."""
    p = out_path(label)
    if not p.exists():
        return None
    rec = json.loads(p.read_text())
    errs = problems(rec, json.loads(NAMES.read_text()))
    if errs:
        sys.exit(f'refused: {p.name}: ' + '; '.join(errs))
    return rec


def write(label):
    import wt, names_live as nl
    wt.load_env()
    names = json.loads(NAMES.read_text())
    if not any(n.get('label') == label for n in names.get('names', [])):
        wt.refuse(f'lk-1: {label} is not in audits/g2/names.json')
    entry = next(n for n in names['names'] if n['label'] == label)
    b = int(nl.c('block-number'))
    recs, ur_res = {}, {}
    for k in KEYS:
        data = nl.c('calldata', 'text(bytes32,string)', nl.node(label), k)
        out = nl.c('call', nl.UR, 'resolve(bytes,bytes)(bytes,address)', nl.dns(label), data, block=b).split('\n')
        recs[k] = nl.c('abi-decode', 'f()(string)', out[0].strip()).strip().strip('"')
        ur_res[k] = out[1].strip()
    st = [x.split()[0] for x in nl.c('call', entry['contract'], 'status(uint256)(uint8,uint8,uint64)',
                                     str(entry['agentId']), block=b).split('\n')]
    rec = {'_doc': 'written by script/ops/lookup_evidence.py write: text records read through the ENS Universal '
                   'Resolver (resolve(bytes,bytes)) at one block, with the registry status() at that block',
           'chain': 11155111, 'label': label, 'name': f'{label}.{nl.PARENT}.eth', 'agentId': entry['agentId'],
           'universalResolver': nl.UR, 'urResolvers': ur_res, 'block': b,
           'blockHash': nl.c('block', str(b), '--field', 'hash'), 'records': recs,
           'statusFormatted': nl.fmt_status(int(st[0]), int(st[1]), int(st[2])), 'utc': wt.now_utc()}
    errs = problems(rec, names)
    if errs:
        wt.refuse('; '.join(errs))
    out_path(label).write_text(json.dumps(rec, indent=1) + '\n')
    for k in KEYS:
        print(f'{rec["name"]} {k} = {recs[k]!r} (block {b})')


def selftest():
    import names_live
    assert names_live.UR == UR, 'UR differs from names_live.UR'
    names = {'resolver': '0xR', 'names': [{'label': 'kestrel'}]}
    good = {'label': 'kestrel', 'urResolvers': {k: '0xr' for k in KEYS}, 'block': 5, 'blockHash': '0xh',
            'records': {k: 'v' for k in KEYS}, 'statusFormatted': 'v', 'universalResolver': UR.lower(), 'chain': CHAIN_ID}
    assert problems(good, names) == [], problems(good, names)  # positive control
    for mut, code in ((dict(label='wren'), 'lk-1'),
                      (dict(urResolvers={**good['urResolvers'], 'warrant.mode': '0xS'}), 'lk-2'),
                      (dict(urResolvers={k: '0xr' for k in KEYS[:-1]}), 'lk-2'),
                      (dict(records={**good['records'], 'warrant.bond': ''}), 'lk-3'),
                      (dict(statusFormatted='w'), 'lk-4'), (dict(blockHash=''), 'lk-5'), (dict(block='5'), 'lk-5'),
                      (dict(universalResolver='0x1'), 'lk-6'), (dict(chain=1), 'lk-6')):
        errs = problems({**good, **mut}, names)
        assert errs and errs[0].startswith(code), (code, errs)
    print('lookup_evidence selftest OK')


if __name__ == '__main__':
    a = sys.argv[1:]
    if a[:1] == ['--selftest']:
        selftest()
    elif a[:1] == ['write']:
        write(a[1] if len(a) > 1 else 'kestrel')
    elif a[:1] == ['check']:
        r = load(a[1] if len(a) > 1 else 'kestrel')
        print('no record' if r is None else f"{r['name']} at block {r['block']}: {r['records']['warrant']} OK")
    else:
        print(__doc__)
