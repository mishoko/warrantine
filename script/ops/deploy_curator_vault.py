#!/usr/bin/env python3
"""Deploys one Sepolia curator's Touchstone vault on OUR reference pool, by the same path and tier as the first
curator's (script/spike/sepolia/WtTsDeploy.s.sol): the deployer (the mock tokens' minter) deploys
`CuratorBundler(OWNER = the curator's key, FACTORY)` and pays the seed into it; the curator's key then sends the
bundler's `deployAndPlace` (onlyOwner) with an explicit gas limit (the RPC caps eth_estimateGas at 50M; the deploy
uses ~83M). Every transaction is recorded in audits/runs.json by script (agents/wt.py), never typed by hand.

Usage: deploy_curator_vault.py <curator name> plan|deploy
  plan    forge simulation only (no broadcast): prints the predicted bundler, vault, hook, range and seed
  deploy  broadcast the deployer's three transactions, record them, then send deployAndPlace from the curator key,
          record it, and verify the provenance reads (vault <-> hook <-> bundler, OWNER, REF_POOL, TIER_HASH)

Writes output/deploy-<name>/ (forge logs, the calldata, the result JSON). Prints addresses and tx hashes only:
the deployer's key reaches forge through its environment (as in G0 f) and is never printed or put on argv.
"""
import json, os, pathlib, re, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
import wt  # noqa: E402

FACTORY = '0x2a8f5c8b455aacdcb4aeddf41986f4a60b24a05d'
REF_POOL = '0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12'
CODES = ROOT / 'output' / 'g0-sepolia' / 'codes'  # the G0 (f) creation codes; sha256 pinned in audits/g0/sepolia-fork/codes.json
CODE_SHA = json.loads((ROOT / 'audits' / 'g0' / 'sepolia-fork' / 'codes.json').read_text())['sha256_of_bytes']
DEPLOY_GAS = 120_000_000


def env_value(k):
    for line in (ROOT / '.env').read_text().splitlines():
        if line.startswith(k + '='):
            return line.split('=', 1)[1].strip().strip('"').strip("'")
    wt.refuse(f'{k} not in .env')
    return ''


def code(name):
    import hashlib
    h = (CODES / f'{name}.hex').read_text().strip()
    b = bytes.fromhex(h.removeprefix('0x'))
    if hashlib.sha256(b).hexdigest() != CODE_SHA[f'{name}.hex']['sha256']:
        wt.refuse(f'{name}.hex does not match its pinned sha256')
    return '0x' + h.removeprefix('0x')


def forge(curator_addr, out, broadcast):
    env = {k: v for k, v in os.environ.items() if not k.endswith('_PK')}
    env.update(REF_POOL=REF_POOL, FACTORY=FACTORY, CURATOR=curator_addr, VAULT_CODE=code('vault'),
               EXT_CODE=code('extension'), HOOK_CODE=code('hook'), BROADCAST_PK=env_value('DEPLOYER_PK'),
               ETH_RPC_URL=wt.rpc('sepolia'))
    cmd = ['forge', 'script', 'script/spike/sepolia/WtTsDeploy.s.sol:WtTsDeploy', '--rpc-url', 'sepolia']
    if broadcast:
        cmd += ['--broadcast', '--skip-simulation', '--slow']
    r = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True, timeout=3000)
    log = wt.redact(r.stdout + r.stderr)
    (out / ('forge-broadcast.log' if broadcast else 'forge-plan.log')).write_text(log)
    if r.returncode != 0:
        wt.refuse(f'forge script failed (see {out}): {log[-400:]}')
    return log


def parse(log):
    def one(label):
        m = re.search(rf'^\s*{re.escape(label)}\s+(\S+)\s*$', log, re.M)
        return m.group(1) if m else None
    cd = re.search(r'DEPLOY_CALLDATA_BEGIN\s+(0x[0-9a-fA-F]+)\s+.*?DEPLOY_CALLDATA_END', log, re.S)
    th = re.search(r'TIER_HASH \(predicted\)\s+(0x[0-9a-fA-F]{64})', log)
    return {'bundler': one('bundler (curator)'), 'bundlerOWNER': one('bundler OWNER'), 'vault': one('vault (predicted)'),
            'hook': one('hook (predicted)'), 'tierHash': th and th.group(1), 'referenceTick': one('reference tick'),
            'range': [one('range lo'), one('range hi')], 'seedA0': one('seed a0'), 'seedA1': one('seed a1'),
            'calldata': cd and cd.group(1)}


def main(name, mode):
    wt.load_env()
    fleet = json.loads((ROOT / 'agents' / 'fleet.json').read_text())
    c = next(x for x in fleet['sepolia']['curators'] if x['name'] == name)
    key = c['key']
    me = wt.address(key)
    out = ROOT / 'output' / f'deploy-{name}'
    out.mkdir(parents=True, exist_ok=True)
    if mode == 'plan':
        p = parse(forge(me, out, broadcast=False))
        print(json.dumps({k: v for k, v in p.items() if k != 'calldata'}, indent=1))
        return
    if c.get('vault'):
        wt.refuse(f'{name} already has a vault in fleet.json')
    res, started = out / 'result.json', out / 'started.json'
    if res.exists() or started.exists():
        wt.refuse(f'{out} holds an earlier deploy (result.json or started.json): inspect it before anything else')
    # 0. a full simulation first: every field the deploy needs must parse, or nothing is broadcast
    plan = parse(forge(me, out, broadcast=False))
    need = ('bundler', 'vault', 'hook', 'tierHash', 'calldata', 'bundlerOWNER', 'referenceTick', 'seedA0', 'seedA1')
    if any(plan.get(k) is None for k in need) or any(v is None for v in plan['range']):
        wt.refuse(f'the simulation did not yield every field: {[k for k, v in plan.items() if v is None]}')
    started.write_text(json.dumps({'utc': wt.now_utc(), 'curator': name}) + '\n')  # a rerun refuses from here on
    # 1. deployer: bundler + seed transfers (one broadcast; forge waits for each receipt with --slow)
    p = parse(forge(me, out, broadcast=True))
    bc = json.loads((ROOT / 'broadcast' / 'WtTsDeploy.s.sol' / '11155111' / 'run-latest.json').read_text())
    labels = ['CuratorBundler(owner=%s)' % key, 'seed transfer mUSDC', 'seed transfer mWETH']
    by_hash = {r['transactionHash'].lower(): r for r in bc['receipts']}
    # record EVERY broadcast transaction first, by hash, before any check can refuse
    for i, t in enumerate(bc['transactions']):
        rc = by_hash.get(t['hash'].lower())
        lab = labels[i] if i < len(labels) else f'unexpected deployer transaction {i}'
        if rc is None:
            wt.record('sepolia', f'M3 {name} {lab}', t['hash'], status='pending', signer='DEPLOYER')
        else:
            wt.record('sepolia', f'M3 {name} {lab}', t['hash'], status='ok' if int(rc['status'], 16) == 1 else 'FAILED',
                      signer='DEPLOYER', to=(t.get('contractAddress') or t['transaction'].get('to') or '').lower(),
                      block=int(rc['blockNumber'], 16), gasUsed=int(rc['gasUsed'], 16))
    if any(p.get(k) is None for k in need) or any(v is None for v in p['range']):
        wt.refuse('the broadcast run did not yield every field (its transactions are recorded)')
    if p['bundlerOWNER'].lower() != me.lower():
        wt.refuse('bundler OWNER is not the curator key')
    if len(bc['transactions']) != 3 or any(t['hash'].lower() not in by_hash for t in bc['transactions']):
        wt.refuse(f'expected 3 deployer transactions with receipts, got {len(bc["transactions"])} (all recorded)')
    txs = []
    for label, t in zip(labels, bc['transactions']):
        rc = by_hash[t['hash'].lower()]
        ok = int(rc['status'], 16) == 1
        txs.append({'label': label, 'tx': t['hash'], 'block': int(rc['blockNumber'], 16), 'gasUsed': int(rc['gasUsed'], 16),
                    'status': 'ok' if ok else 'FAILED', 'signer': 'DEPLOYER'})
        if not ok:
            wt.refuse(f'{label} failed on chain: {t["hash"]}')
    (out / 'deployAndPlace.calldata').write_text(p['calldata'])
    # 2. curator key: deployAndPlace, dry run first (the exact call, from the curator, at the explicit limit)
    data = p['calldata']
    try:
        wt.run(['cast', 'call', '--from', me, '--gas-limit', str(DEPLOY_GAS), p['bundler'], data], chain='sepolia')
    except RuntimeError as e:
        wt.refuse(f'deployAndPlace dry run reverts: {e}')
    nonce = int(wt.run(['cast', 'nonce', '--block', 'pending', me], chain='sepolia'))
    try:
        h = wt.run(['cast', 'send', '--async', *wt.wallet(key), '--nonce', str(nonce), '--gas-limit', str(DEPLOY_GAS),
                    p['bundler'], data], chain='sepolia').split()[-1]
    except RuntimeError as e:  # the broadcast may have happened: record the nonce, as wt.send does
        wt.record('sepolia', f'M3 {name} deployAndPlace', f'unknown:{me.lower()}:nonce{nonce}', status='send-error',
                  signer=key, to=p['bundler'].lower(), function='deployAndPlace', error=str(e)[:200])
        wt.refuse(f'cast send failed for {key} nonce {nonce} (recorded): check it before anything else')
    wt.record('sepolia', f'M3 {name} deployAndPlace', h, status='pending', signer=key, to=p['bundler'].lower(),
              function='deployAndPlace', gasLimit=DEPLOY_GAS)
    r = wt.receipt('sepolia', h, tries=60)
    if r is None:
        wt.refuse(f'{h}: no receipt (recorded as pending): check it before anything else')
    ok = int(r['status'], 16) == 1
    wt.record_update(h, status='ok' if ok else 'FAILED', block=int(r['blockNumber'], 16), gasUsed=int(r['gasUsed'], 16))
    txs.append({'label': 'deployAndPlace', 'tx': h, 'block': int(r['blockNumber'], 16), 'gasUsed': int(r['gasUsed'], 16),
                'gasLimit': DEPLOY_GAS, 'status': 'ok' if ok else 'FAILED', 'signer': key})
    if not ok:
        wt.refuse(f'deployAndPlace reverted on chain: {h}')
    # 3. provenance reads, from chain
    reads = {
        'vault.HOOK': wt.call('sepolia', p['vault'], 'HOOK()(address)')[0],
        'hook.VAULT': wt.call('sepolia', p['hook'], 'VAULT()(address)')[0],
        'hook.REF_POOL': wt.call('sepolia', p['hook'], 'REF_POOL()(address)')[0],
        'vault.curator': wt.call('sepolia', p['vault'], 'curator()(address)')[0],
        'bundler.vault': wt.call('sepolia', p['bundler'], 'vault()(address)')[0],
        'bundler.OWNER': wt.call('sepolia', p['bundler'], 'OWNER()(address)')[0],
        'bundler.FACTORY': wt.call('sepolia', p['bundler'], 'FACTORY()(address)')[0],
        'vault.TIER_HASH': wt.call('sepolia', p['vault'], 'TIER_HASH()(bytes32)')[0],
    }
    want = {'vault.HOOK': p['hook'], 'hook.VAULT': p['vault'], 'hook.REF_POOL': REF_POOL, 'vault.curator': p['bundler'],
            'bundler.vault': p['vault'], 'bundler.OWNER': me, 'bundler.FACTORY': FACTORY, 'vault.TIER_HASH': p['tierHash']}
    bad = {k: (reads[k], want[k]) for k in want if reads[k].strip().lower() != want[k].lower()}
    result = {'curator': name, 'key': key, 'bundler': p['bundler'], 'vault': p['vault'], 'hook': p['hook'],
              'tierHash': p['tierHash'], 'referenceTick': int(p['referenceTick']), 'initialRange': [int(x) for x in p['range']],
              'seed': {'a0': p['seedA0'], 'a1': p['seedA1']}, 'txs': txs, 'provenanceReads': reads,
              'provenanceOk': not bad, 'calldataSha256': wt.sha256(out / 'deployAndPlace.calldata')}
    res.write_text(json.dumps(result, indent=1) + '\n')
    print(json.dumps({k: v for k, v in result.items() if k != 'provenanceReads'}, indent=1))
    if bad:
        wt.refuse(f'provenance mismatch: {bad}')


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[2] not in ('plan', 'deploy'):
        print(__doc__)
        sys.exit(2)
    main(sys.argv[1], sys.argv[2])
