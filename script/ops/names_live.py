#!/usr/bin/env python3
"""G2, live: warrantine.eth's agent UserRegistry, the WarrantResolver and the kestrel and magpie names on Sepolia
(spec §4.2), every transaction recorded in audits/runs.json by script (agents/wt.py), never typed by hand.

  names_live.py plan      forge simulation of script/deploy/DeployNames.s.sol from the warrantine.eth owner (DEPLOYER):
                          its checks run (seed blocks from the factory's Deployed logs, the factory verifies the
                          UserRegistry, each name's text("warrant") through the Universal Resolver equals status());
                          no send. Refuses on a dirty tree. Saves output/names-live/plan.json (never overwritten once
                          a step was sent).
  names_live.py send      sends the plan's transactions in order, each at its simulated nonce (the resolver's address
                          and the names' resolver depend on it), with a cost cap (CAP_WEI at twice the current gas
                          price, as the owner approved); a step already recorded is adopted, never re-sent. Then verify.
  names_live.py verify    at ONE pinned block: the resolver's code hash and every table entry equal the plan, the
                          factory verifies the UserRegistry, warrantine.eth -> the UserRegistry -> each name -> the
                          resolver, and each name's text("warrant") through the Universal Resolver equals the formatted
                          status() of the live registry in that block. Writes audits/g2/names.json.
"""
import json, math, pathlib, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
sys.path.insert(0, str(ROOT / 'script' / 'ops'))
import wt  # noqa: E402
import registry_live as rl  # noqa: E402  (clean_tree, forge_script, logged, prior: the same one-send-per-purpose rule)

STATE = ROOT / 'output' / 'names-live'
OUT = ROOT / 'audits' / 'g2' / 'names.json'
DRY = ROOT / 'broadcast' / 'DeployNames.s.sol' / '11155111' / 'dry-run' / 'run-latest.json'
CAP_WEI = 5 * 10**16  # 0.05 ETH, the owner's cap for this deploy (s7)

ETH_REGISTRY = '0xD4eBcbBdF463C9c45784603Db0dDD499BC44A8B4'
VFACTORY = '0xDa70306C98E97eCe36F997a21368e53298572991'
USER_REGISTRY_IMPL = '0x9BD8a88719068D09ecee662f36C0E3856708366a'
UR = '0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe'
REGISTRY = '0x9677AF793ebB16b2B285fEB4b8a95A1d74e9c1e1'
PARENT = 'warrantine'
LABELS = ('kestrel', 'magpie')
STATUS = ['UNBOUND', 'ACTIVE', 'LAPSED', 'STALE', 'QUARANTINED', 'VOID']
REASON = ['NONE', 'BREACHES', 'BOND_BURN', 'UNLATCHED_BREACHES', 'UNLATCHED_BOND_BURN', 'VOID_OWNER', 'VOID_WALLET',
          'STALE_REF', 'STALE_LAG', 'IDENTITY_UNKNOWN', 'BOND', 'RETIRED']


def c(*a, block=None):
    extra = ['--block', str(block)] if block is not None else []
    return wt.run(['cast', a[0], *extra, *a[1:]], chain='sepolia')


def node(label):
    return c('namehash', f'{label}.{PARENT}.eth')


def dns(label):
    parts = [label, PARENT, 'eth']
    return '0x' + ''.join(f'{len(p):02x}' + p.encode().hex() for p in parts) + '00'


def fmt_status(s, r, since):
    return f'{STATUS[s]}/{REASON[r]};since={since}'


def load_plan():
    p = STATE / 'plan.json'
    return json.loads(p.read_text()) if p.exists() else None


def steps_sent(plan):
    return [i for i in range(len(plan['txs'])) if rl.prior(purpose(plan, i)) is not None]


def purpose(plan, i):
    return f"G2 names {i + 1}/{len(plan['txs'])} {plan['txs'][i]['what']}"


def plan_cmd():
    old = load_plan()
    if old and steps_sent(old):
        wt.refuse('a step of the saved plan was sent: the plan is never re-made (run `send` to continue, or `verify`)')
    head = rl.clean_tree()
    me = wt.address('DEPLOYER')
    log = rl.forge_script('script/deploy/DeployNames.s.sol:DeployNames', {}, me, '../names-live-plan.log')
    dry = json.loads(DRY.read_text())
    txs = []
    for t in dry['transactions']:
        x = t['transaction']
        what = t.get('contractName') if t['transactionType'] == 'CREATE' else (t.get('function') or '').split('(')[0]
        if t['transactionType'] == 'CALL' and what == 'register':
            what = f"register {t['arguments'][0]}"
        txs.append({'type': t['transactionType'], 'what': what, 'to': x.get('to'), 'input': x['input'],
                    'nonce': int(x['nonce'], 16), 'gas': int(x['gas'], 16)})
    if [t['type'] for t in txs] != ['CALL', 'CREATE', 'CALL', 'CALL', 'CALL', 'CALL']:
        wt.refuse(f'unexpected plan shape: {[t["what"] for t in txs]}')
    if [t['nonce'] for t in txs] != list(range(txs[0]['nonce'], txs[0]['nonce'] + 6)):
        wt.refuse('the plan nonces are not consecutive')
    v = {k: rl.logged(log, k) for k in ('RESOLVER', 'USER_REGISTRY', 'RESOLVER_CODE_HASH', 'K_ID', 'M_ID', 'K_SEED',
                                         'M_SEED', 'EXPIRY')}
    plan = {'commit': head, 'sender': me, 'txs': txs, 'resolver': v['RESOLVER'], 'userRegistry': v['USER_REGISTRY'],
            'resolverCodeHash': v['RESOLVER_CODE_HASH'], 'expiry': int(v['EXPIRY']),
            'entries': [{'label': 'kestrel', 'chain': 11155111, 'contract': REGISTRY, 'agentId': int(v['K_ID']),
                         'seedBlock': int(v['K_SEED'])},
                        {'label': 'magpie', 'chain': 11155111, 'contract': REGISTRY, 'agentId': int(v['M_ID']),
                         'seedBlock': int(v['M_SEED'])}]}
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / 'plan.json').write_text(json.dumps(plan, indent=1) + '\n')
    tot = sum(t['gas'] for t in txs)
    print(f"plan at {head[:12]}: resolver {plan['resolver']}, UserRegistry {plan['userRegistry']}, "
          f"{len(txs)} txs, gas limit total {tot:,}")
    return plan


def send_cmd():
    wt.load_env()
    plan = load_plan() or wt.refuse('no plan: run `plan` first')
    me = plan['sender']
    if wt.address('DEPLOYER').lower() != me.lower():
        wt.refuse('the DEPLOYER key is not the plan sender')
    # the build sent is the build simulated
    d = subprocess.run(['git', 'diff', '--quiet', plan['commit'], '--', 'src', 'script/deploy/DeployNames.s.sol',
                        'foundry.toml', 'remappings.txt'], cwd=ROOT)
    if d.returncode != 0:
        wt.refuse(f"src/ or the deploy script changed since the plan commit {plan['commit'][:12]}: re-plan")
    price = int(c('gas-price'))
    cost = 2 * price * sum(t['gas'] for t in plan['txs'])
    print(f'cost bound {cost / 1e18:.8f} ETH (2 x gas price {price} wei x every gas limit); cap {CAP_WEI / 1e18} ETH')
    if cost > CAP_WEI:
        wt.refuse('the cost bound is above the owner-approved cap: the owner decides')
    for i, t in enumerate(plan['txs']):
        p = purpose(plan, i)
        rc = rl.prior(p)
        if rc is not None:
            print(f'{p}: adopted the recorded {rc["tx"]}')
            continue
        nonce = int(c('nonce', '--block', 'pending', me))
        if nonce != t['nonce']:
            wt.refuse(f'{p}: the pending nonce is {nonce}, the plan needs {t["nonce"]} (the addresses depend on it)')
        if t['type'] == 'CREATE':
            est = int(c('estimate', '--from', me, '--create', t['input']).split()[0])
            args = ['--create', t['input']]
        else:
            c('call', '--from', me, t['to'], t['input'])  # the dry run: a revert refuses
            est = int(c('estimate', '--from', me, t['to'], t['input']).split()[0])
            args = [t['to'], t['input']]
        lim = max(t['gas'], math.ceil(est * 1.25))
        try:
            h = wt.run(['cast', 'send', '--async', *wt.wallet('DEPLOYER'), '--nonce', str(nonce), '--gas-limit',
                        str(lim), *args], chain='sepolia').split()[-1]
        except RuntimeError as e:
            wt.record('sepolia', p, f'unknown:{me.lower()}:nonce{nonce}', status='send-error', signer='DEPLOYER',
                      error=str(e)[:200])
            wt.refuse(f'cast send failed for DEPLOYER nonce {nonce} (recorded): run `registry_live.py resolve` first')
        wt.record('sepolia', p, h, status='pending', signer='DEPLOYER', to=(t['to'] or '').lower() or None,
                  function=t['what'], gasLimit=lim, estimate=est, nonce=nonce, commit=plan['commit'])
        rc = wt.receipt('sepolia', h)
        if rc is None:
            wt.refuse(f'{h}: no receipt yet (recorded as pending): run `send` again to settle and adopt it')
        ok = int(rc['status'], 16) == 1
        wt.record_update(h, status='ok' if ok else 'FAILED', block=int(rc['blockNumber'], 16),
                         gasUsed=int(rc['gasUsed'], 16))
        if not ok:
            wt.refuse(f'{p}: {h} reverted (recorded as FAILED)')
        if t['type'] == 'CREATE' and rc['contractAddress'].lower() != plan['resolver'].lower():
            wt.refuse(f"the resolver landed at {rc['contractAddress']}, not the planned {plan['resolver']}")
        print(f'{p}: {h} ok (block {int(rc["blockNumber"], 16)})')
    return verify_cmd()


def verify_cmd():
    wt.load_env()
    plan = load_plan() or wt.refuse('no plan')
    b = int(c('block-number'))
    errs, names = [], []

    def want(cond, msg):
        if not cond:
            errs.append(msg)

    res, ureg = plan['resolver'], plan['userRegistry']
    code = c('codehash', res, block=b)
    want(code.lower() == plan['resolverCodeHash'].lower(), f'resolver code hash {code}')
    want(c('call', VFACTORY, 'verifyContract(address)(address)', ureg, block=b).lower() == USER_REGISTRY_IMPL.lower(),
         'the factory does not verify the UserRegistry')
    want(c('call', ETH_REGISTRY, 'getSubregistry(string)(address)', PARENT, block=b).lower() == ureg.lower(),
         'warrantine.eth subregistry')
    parent_exp = int(c('call', ETH_REGISTRY, 'getExpiry(uint256)(uint64)', str(int(c('keccak', PARENT), 16)),
                       block=b).split()[0])
    block_hash = c('block', str(b), '--field', 'hash')
    for e in plan['entries']:
        lab, n = e['label'], node(e['label'])
        want(c('call', ureg, 'getResolver(string)(address)', lab, block=b).lower() == res.lower(), f'{lab} resolver')
        got = c('call', res, 'entry(bytes32)(uint256,address,uint256,uint64)', n, block=b).split('\n')
        got = [x.split()[0] for x in got]
        want([int(got[0]), got[1].lower(), int(got[2]), int(got[3])]
             == [e['chain'], e['contract'].lower(), e['agentId'], e['seedBlock']], f'{lab} entry {got}')
        data = c('calldata', 'text(bytes32,string)', n, 'warrant')
        out = c('call', UR, 'resolve(bytes,bytes)(bytes,address)', dns(lab), data, block=b).split('\n')
        text = c('abi-decode', 'f()(string)', out[0].strip()).strip().strip('"')
        st = [x.split()[0] for x in c('call', REGISTRY, 'status(uint256)(uint8,uint8,uint64)', str(e['agentId']),
                                      block=b).split('\n')]
        expect = fmt_status(int(st[0]), int(st[1]), int(st[2]))
        want(text == expect, f'{lab}: UR text {text!r} != status {expect!r}')
        lh = str(int(c('keccak', lab), 16))
        exp_n = int(c('call', ureg, 'getExpiry(uint256)(uint64)', lh, block=b).split()[0])
        own_n = c('call', ureg, 'findOwner(string)(address)', lab, block=b)
        want(exp_n == parent_exp, f'{lab}: expiry {exp_n} != the parent expiry {parent_exp}')
        want(own_n.lower() == plan['sender'].lower(), f'{lab}: owner {own_n}')
        e = {**e, 'expiry': exp_n, 'owner': own_n}
        names.append({**e, 'name': f'{lab}.{PARENT}.eth', 'node': n, 'urResolver': out[1].strip(),
                      'warrantViaUR': text, 'statusFormatted': expect})
    txs = [r for r in json.loads(wt.RUNS.read_text()) if str(r.get('purpose', '')).startswith('G2 names ')
           and rl.open_entry(r)]
    rec = {'_doc': 'G2 live names (spec §4.2), written by script/ops/names_live.py verify; resolvers deployed after '
                   'pre-registration are listed here (added after pre-registration)',
           'addedAfterPreregistration': True, 'chain': 11155111, 'commit': plan['commit'], 'resolver': res,
           'resolverCodeHash': plan['resolverCodeHash'], 'userRegistry': ureg, 'parent': f'{PARENT}.eth',
           'parentExpiry': parent_exp, 'verifiedAtBlock': b, 'verifiedBlockHash': block_hash, 'verifiedUtc': wt.now_utc(), 'names': names,
           'txs': [{'purpose': r['purpose'], 'tx': r['tx'], 'block': r.get('block'), 'status': r.get('status')}
                   for r in txs], 'ok': not errs, 'errors': errs}
    if len(txs) != len(plan['txs']) or any(r.get('status') != 'ok' for r in txs):
        errs.append(f'{len(txs)} settled transactions recorded for {len(plan["txs"])} planned')
        rec['ok'], rec['errors'] = False, errs
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(rec, indent=1) + '\n')
    for x in names:
        print(f"{x['name']}: warrant via UR = {x['warrantViaUR']!r}; status() = {x['statusFormatted']!r} (block {b})")
    if errs:
        wt.refuse('verify: ' + '; '.join(errs))
    print(f'verify OK at block {b}: {OUT.relative_to(ROOT)}')


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    wt.load_env()
    {'plan': plan_cmd, 'send': send_cmd, 'verify': verify_cmd}.get(cmd, lambda: sys.exit(__doc__))()
