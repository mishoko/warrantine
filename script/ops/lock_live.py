#!/usr/bin/env python3
"""X2, live: the irreversible ENSv2 lock of warrantine.eth's agent UserRegistry on Sepolia (spec §2 THE LOCK steps
1-2, exactly `_lock` in test/fork/ens/Lock.t.sol, g4 D7 / owner ruling s12), every transaction recorded in
audits/runs.json by script (agents/wt.py), never typed by hand.

  lock_live.py plan      at ONE pinned block: the deployer's root roles on the UserRegistry (roles(0, deployer)), its
                         roles on the warrantine.eth token in ETH_REGISTRY, the assignee counts, the names' resolver and
                         subregistry; the two calls (constants, as `_lock`): revokeRootRoles on the UserRegistry (every
                         role and admin but REGISTRAR, RENEW and its admin included) and revokeRoles on the parent token
                         (SET_SUBREGISTRY, SET_RESOLVER and their admins); each simulated by eth_call and estimated at
                         the pinned block; prints calldata, gas and the expected post-state; writes output/s13/x2-plan.json.
                         Refuses when the deployer lacks a revoked role, holds a root role `_lock` does not expect, or
                         the predicted post-state is not LOCKED (another account holding an unemancipated role).
  lock_live.py send      refuses unless the plan is at most 10 blocks old, this script is unchanged since the plan and
                         every unsent step's pre-state still reads as planned; sends the steps in order with the
                         DEPLOYER keystore, once (a step recorded ok is adopted, never re-sent; any other record
                         refuses), records each hash, block and status in audits/runs.json. Then verify.
  lock_live.py verify    at ONE pinned block after the lock: checks 1-3 (isEmancipated, roles(0, deployer) == REGISTRAR,
                         check 3 per name, check 2 on the parent token and ETH_REGISTRY.isEmancipated()), check 0's own
                         links, each name's resolver/subregistry unchanged, each name's `warrant` text via the Universal
                         Resolver equal to status(); writes audits/x2/lock.json (every value read by script).
  lock_live.py selftest  offline: the role arithmetic and the refusal paths, each with a positive control.
"""
import hashlib, json, math, pathlib, sys, tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
sys.path.insert(0, str(ROOT / 'script' / 'ops'))
import wt  # noqa: E402

PLAN = ROOT / 'output' / 's13' / 'x2-plan.json'
OUT = ROOT / 'audits' / 'x2' / 'lock.json'
NAMES = ROOT / 'audits' / 'g2' / 'names.json'
CAP_WEI = 10**16  # 0.01 ETH bound on the two sends together (2 x gas price x gas limits)
MAX_BEHIND = 10

ETH_REGISTRY = '0xD4eBcbBdF463C9c45784603Db0dDD499BC44A8B4'
VFACTORY = '0xDa70306C98E97eCe36F997a21368e53298572991'
USER_REGISTRY_IMPL = '0x9BD8a88719068D09ecee662f36C0E3856708366a'
UR = '0xeEeEEEeE14D718C2B47D9923Deab1335E144EeEe'
REGISTRY = '0x9677AF793ebB16b2B285fEB4b8a95A1d74e9c1e1'
PARENT = 'warrantine'
LABELS = ('kestrel', 'magpie')

# ResolverBase.sol / LockCheck.sol
ROLE_REGISTRAR = 1 << 0
ROLE_SET_PARENT = 1 << 8
ROLE_UNREGISTER = 1 << 12
ROLE_RENEW = 1 << 16
ROLE_SET_SUBREGISTRY = 1 << 20
ROLE_SET_RESOLVER = 1 << 24
ROLE_CAN_TRANSFER_ADMIN = (1 << 28) << 128
ROLE_UPGRADE = 1 << 124


def with_admin(r):
    return r | (r << 128)


UNEMANCIPATED = (ROLE_CAN_TRANSFER_ADMIN | with_admin(ROLE_SET_SUBREGISTRY) | with_admin(ROLE_SET_RESOLVER)
                 | with_admin(ROLE_UNREGISTER) | with_admin(ROLE_UPGRADE))
PARENT_SIX = with_admin(ROLE_SET_SUBREGISTRY) | with_admin(ROLE_SET_RESOLVER) | with_admin(ROLE_UNREGISTER)
# what the deployer holds on the UserRegistry root since G2 (ResolverBase._ourRegistryRoles)
OUR_ROOT_ROLES = with_admin(ROLE_REGISTRAR | ROLE_SET_PARENT | ROLE_UNREGISTER | ROLE_RENEW | ROLE_SET_SUBREGISTRY
                            | ROLE_SET_RESOLVER | ROLE_UPGRADE)
# Lock.t.sol `_lock`, verbatim
REVOKE_ROOT = (with_admin(ROLE_SET_PARENT | ROLE_UNREGISTER | ROLE_RENEW | ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER
                          | ROLE_UPGRADE) | (ROLE_REGISTRAR << 128))
REVOKE_PARENT = with_admin(ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER)
KEPT_ROOT = ROLE_REGISTRAR
STEPS = ('revokeRootRoles UserRegistry', 'revokeRoles warrantine.eth')


def purpose(i):
    return f'X2 lock {i + 1}/2 {STEPS[i]}'


# ------------------------------------------------------------------ pure rules (selftested)

def nib(bitmap):
    """The nibble mask of a role bitmap (EAC keeps one 4-bit assignee count per role bit)."""
    m = 0
    for k in range(64):
        if bitmap >> (4 * k) & 1:
            m |= 0xF << (4 * k)
    return m


def root_post(pre, revoke):
    """The deployer's root roles after the revoke; refuses a revoke that is not `_lock`'s rule."""
    if revoke & with_admin(ROLE_RENEW) != with_admin(ROLE_RENEW):
        wt.refuse(f'the root revoke {hex(revoke)} keeps RENEW or its admin (g4 D7: both go)')
    if revoke & ROLE_REGISTRAR:
        wt.refuse('the root revoke drops ROLE_REGISTRAR (kept, so new agent names still spawn)')
    if revoke & ~pre:
        wt.refuse(f'the deployer does not hold root roles {hex(revoke & ~pre)} the lock revokes')
    if pre & ~OUR_ROOT_ROLES:
        wt.refuse(f'the deployer holds unexpected root roles {hex(pre & ~OUR_ROOT_ROLES)}')
    post = pre & ~revoke
    if post != KEPT_ROOT:
        wt.refuse(f'after the revoke the deployer would keep {hex(post)}, not exactly ROLE_REGISTRAR')
    return post


def parent_post(pre, revoke):
    if revoke != REVOKE_PARENT:
        wt.refuse(f'the parent revoke {hex(revoke)} is not SET_SUBREGISTRY, SET_RESOLVER and their admins')
    if revoke & ~pre:
        wt.refuse(f'the deployer does not hold parent-token roles {hex(revoke & ~pre)} the lock revokes '
                  '(EAC refuses a revoke whose admin one lacks)')
    post = pre & ~revoke
    if post & PARENT_SIX:
        wt.refuse(f'the deployer would keep parent-token roles {hex(post & PARENT_SIX)} of check 2')
    return post


def counts_post(pre_counts, revoke, bitmap):
    """Assignee counts of `bitmap` after the deployer gives up `revoke` (one assignee less per revoked role)."""
    return (pre_counts - (revoke & bitmap)) & nib(bitmap)


def fresh(plan_block, head):
    return plan_block <= head <= plan_block + MAX_BEHIND


def step_state(rows):
    """What send does with one step, from its open rows in runs.json: 'send', 'adopt' (one ok row) or a refusal."""
    rows = [r for r in rows if r.get('status') != 'FAILED' and not r.get('resolved')]
    if not rows:
        return 'send'
    if len(rows) == 1 and rows[0].get('status') == 'ok' and not str(rows[0].get('tx', '')).startswith('unknown:'):
        return 'adopt'
    wt.refuse(f'{len(rows)} open record(s) for this step ({[r.get("status") for r in rows]}): the operator settles it')


def rows_for(p, runs):
    return [r for r in runs if r.get('purpose') == p]


def check_send(plan, head, now_pre, script_sha, runs):
    """The send gate: the plan's steps still to send, or a refusal."""
    states = [step_state(rows_for(purpose(i), runs)) for i in range(2)]
    if states == ['adopt', 'adopt']:
        wt.refuse('both lock steps are already recorded ok: run `verify`')
    if states == ['send', 'adopt']:
        wt.refuse('step 2 is recorded but step 1 is not: the operator decides')
    if script_sha != plan['scriptSha256']:
        wt.refuse('script/ops/lock_live.py changed since the plan: re-plan')
    if not fresh(plan['block'], head):
        wt.refuse(f"the plan is from block {plan['block']}, the head is {head} (> {MAX_BEHIND} behind): re-plan")
    todo = [i for i in range(2) if states[i] == 'send']
    for i in todo:
        k = plan['calls'][i]['preKey']
        if str(now_pre[k]) != str(plan['pre'][k]):
            wt.refuse(f'step {i + 1}: {k} reads {now_pre[k]}, the plan read {plan["pre"][k]}: re-plan')
    return todo


# ------------------------------------------------------------------ chain reads

def c(*a, block=None):
    return wt.cast('sepolia', *a, block=block)


def word(to, sig, *args, block):
    return wt.call('sepolia', to, sig, *args, block=block)


def u(x):
    return int(str(x).split()[0], 0)


def keccak(s):
    return wt.run(['cast', 'keccak', s])


def ureg_addr():
    return json.loads(NAMES.read_text())['userRegistry']


def read_pre(me, b):
    ureg = ureg_addr()
    pid = str(int(keccak(PARENT), 16))
    pres = u(word(ETH_REGISTRY, 'getResource(uint256)(uint256)', pid, block=b)[0])
    p = {'rootRoles': hex(u(word(ureg, 'roles(uint256,address)(uint256)', '0', me, block=b)[0])),
         'parentResource': str(pres),
         'parentTokenRoles': hex(u(word(ETH_REGISTRY, 'roles(uint256,address)(uint256)', str(pres), me, block=b)[0])),
         'rootRoleCount': hex(u(word(ureg, 'roleCount(uint256)(uint256)', '0', block=b)[0])),
         'rootUnemancipatedCounts': hex(u(word(ureg, 'getAssigneeCount(uint256,uint256)(uint256,uint256)', '0',
                                              str(UNEMANCIPATED), block=b)[0])),
         'parentSixCounts': hex(u(word(ETH_REGISTRY, 'getAssigneeCount(uint256,uint256)(uint256,uint256)', pid,
                                       str(PARENT_SIX), block=b)[0])),
         'userRegistryEmancipated': word(ureg, 'isEmancipated()(bool)', block=b)[0],
         'ethRegistryEmancipated': word(ETH_REGISTRY, 'isEmancipated()(bool)', block=b)[0],
         'parentSubregistry': word(ETH_REGISTRY, 'getSubregistry(string)(address)', PARENT, block=b)[0],
         'parentOwner': word(ETH_REGISTRY, 'findOwner(string)(address)', PARENT, block=b)[0],
         'names': {}}
    for lab in LABELS:
        lh = str(int(keccak(lab), 16))
        p['names'][lab] = {
            'resolver': word(ureg, 'getResolver(string)(address)', lab, block=b)[0],
            'subregistry': word(ureg, 'getSubregistry(string)(address)', lab, block=b)[0],
            'unemancipatedCounts': hex(u(word(ureg, 'getAssigneeCount(uint256,uint256)(uint256,uint256)', lh,
                                              str(UNEMANCIPATED), block=b)[0]))}
    return p


def calls(me):
    ureg = ureg_addr()
    pid = str(int(keccak(PARENT), 16))
    return [{'step': 1, 'to': ureg, 'function': 'revokeRootRoles(uint256,address)', 'args': [hex(REVOKE_ROOT), me],
             'bitmap': hex(REVOKE_ROOT), 'preKey': 'rootRoles',
             'calldata': wt.run(['cast', 'calldata', 'revokeRootRoles(uint256,address)', str(REVOKE_ROOT), me])},
            {'step': 2, 'to': ETH_REGISTRY, 'function': 'revokeRoles(uint256,uint256,address)',
             'args': [pid, hex(REVOKE_PARENT), me], 'bitmap': hex(REVOKE_PARENT), 'preKey': 'parentTokenRoles',
             'calldata': wt.run(['cast', 'calldata', 'revokeRoles(uint256,uint256,address)', pid, str(REVOKE_PARENT),
                                 me])}]


def script_sha():
    return hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()


def runs():
    return json.loads(wt.RUNS.read_text()) if wt.RUNS.exists() else []


# ------------------------------------------------------------------ commands

def plan_cmd():
    rs = runs()
    if any(r.get('purpose', '').startswith('X2 lock ') for r in rs):
        wt.refuse('an X2 lock step is already recorded in audits/runs.json: run `send` to continue, or `verify`')
    me = wt.address('DEPLOYER')
    b = wt.block_number('sepolia')
    pre = read_pre(me, b)
    if pre['parentOwner'].lower() != me.lower():
        wt.refuse(f"warrantine.eth's owner is {pre['parentOwner']}, not the deployer")
    if pre['parentSubregistry'].lower() != ureg_addr().lower():
        wt.refuse('warrantine.eth does not point at the G2 UserRegistry')
    rpost = root_post(int(pre['rootRoles'], 16), REVOKE_ROOT)
    ppost = parent_post(int(pre['parentTokenRoles'], 16), REVOKE_PARENT)
    rc_post = int(pre['rootRoleCount'], 16) - REVOKE_ROOT
    un_post = counts_post(int(pre['rootUnemancipatedCounts'], 16), REVOKE_ROOT, UNEMANCIPATED)
    six_post = counts_post(int(pre['parentSixCounts'], 16), REVOKE_PARENT, PARENT_SIX)
    expect = {'rootRoles': hex(rpost), 'parentTokenRoles': hex(ppost), 'rootRoleCount': hex(rc_post),
              'rootUnemancipatedCounts': hex(un_post), 'userRegistryEmancipated': un_post == 0,
              'parentSixCounts': hex(six_post),
              'names': {lab: {'resolver': n['resolver'], 'subregistry': n['subregistry'], 'unemancipatedCounts': '0x0'}
                        for lab, n in pre['names'].items()}}
    errs = []
    if un_post:
        errs.append(f'root UNEMANCIPATED counts after the lock would be {hex(un_post)} (another account holds one)')
    if six_post:
        errs.append(f'parent-token check-2 counts after the lock would be {hex(six_post)}')
    if pre['ethRegistryEmancipated'] is not True:
        errs.append('ETH_REGISTRY.isEmancipated() is false (check 2 conjunct)')
    for lab, n in pre['names'].items():
        if int(n['unemancipatedCounts'], 16):
            errs.append(f'{lab}: token-level UNEMANCIPATED counts {n["unemancipatedCounts"]} (check 3; the lock '
                        'revokes root roles only)')
    cs = calls(me)
    for x in cs:
        try:
            ret = c('call', '--from', me, x['to'], x['calldata'], block=b)
        except RuntimeError as e:
            wt.refuse(f"step {x['step']} eth_call reverts at block {b}: {e}")
        x['ethCallReturn'] = ret
        x['gasEstimate'] = int(c('estimate', '--from', me, x['to'], x['calldata'], block=b).split()[0])
        x['gasLimit'] = max(x['gasEstimate'] * 3 // 2, x['gasEstimate'] + 30_000)
    nonce = int(c('nonce', me, block=b))
    plan = {'_doc': 'X2 lock plan (spec §2 steps 1-2, Lock.t.sol _lock, g4 D7), written by script/ops/lock_live.py plan',
            'chain': 11155111, 'block': b, 'blockHash': c('block', str(b), '--field', 'hash'), 'utc': wt.now_utc(),
            'sender': me, 'nonce': nonce, 'userRegistry': ureg_addr(), 'ethRegistry': ETH_REGISTRY,
            'commit': wt.run(['git', '-C', str(ROOT), 'rev-parse', 'HEAD']), 'scriptSha256': script_sha(),
            'simulation': 'each call eth_call + estimate at the pinned block; the two calls touch different '
                          'contracts and neither reads the other, so order does not change either simulation',
            'pre': pre, 'calls': cs, 'expectedPost': expect, 'ok': not errs, 'errors': errs}
    PLAN.parent.mkdir(parents=True, exist_ok=True)
    PLAN.write_text(json.dumps(plan, indent=1) + '\n')
    print(f'plan at block {b} (sender DEPLOYER {me}, nonce {nonce})')
    for x in cs:
        print(f"  step {x['step']}: {x['to']} {x['function']} bitmap {x['bitmap']}; eth_call -> {x['ethCallReturn']}; "
              f"estimate {x['gasEstimate']:,}, limit {x['gasLimit']:,}")
        print(f"    calldata {x['calldata']}")
    print(f"  pre : rootRoles {pre['rootRoles']}; parentTokenRoles {pre['parentTokenRoles']}; "
          f"userRegistry emancipated {pre['userRegistryEmancipated']}")
    print(f"  post: rootRoles {expect['rootRoles']}; parentTokenRoles {expect['parentTokenRoles']}; root UNEMANCIPATED "
          f"counts {expect['rootUnemancipatedCounts']} (isEmancipated {expect['userRegistryEmancipated']}); parent "
          f"six counts {expect['parentSixCounts']}; names' resolver/subregistry unchanged")
    print(f'  written {PLAN.relative_to(ROOT)}')
    if errs:
        wt.refuse('plan: ' + '; '.join(errs))
    return plan


def send_cmd():
    if not PLAN.exists():
        wt.refuse('no plan: run `plan` first')
    plan = json.loads(PLAN.read_text())
    if not plan.get('ok'):
        wt.refuse('the plan has errors: ' + '; '.join(plan.get('errors', [])))
    me = wt.address('DEPLOYER')
    if me.lower() != plan['sender'].lower():
        wt.refuse('the DEPLOYER keystore is not the plan sender')
    head = wt.block_number('sepolia')
    todo = check_send(plan, head, read_pre(me, head), script_sha(), runs())
    price = int(c('gas-price'))
    cost = 2 * price * sum(plan['calls'][i]['gasLimit'] for i in todo)
    print(f'cost bound {cost / 1e18:.8f} ETH (2 x gas price x gas limits); cap {CAP_WEI / 1e18} ETH')
    if cost > CAP_WEI:
        wt.refuse('the cost bound is above the cap: the owner decides')
    for i in range(2):
        x, p = plan['calls'][i], purpose(i)
        if i not in todo:
            r = rows_for(p, runs())[0]
            print(f'{p}: adopted the recorded {r["tx"]} (no new send)')
            continue
        try:
            c('call', '--from', me, x['to'], x['calldata'])  # the dry run at the head: a revert refuses
        except RuntimeError as e:
            wt.refuse(f'{p}: the dry run reverts now: {e}')
        nonce, latest = int(c('nonce', '--block', 'pending', me)), int(c('nonce', me))
        if nonce != latest:
            wt.refuse(f'{p}: the deployer has a transaction in flight (pending nonce {nonce}, latest {latest})')
        try:
            h = wt.run(['cast', 'send', '--async', *wt.wallet('DEPLOYER'), '--nonce', str(nonce), '--gas-limit',
                        str(x['gasLimit']), x['to'], x['calldata']], chain='sepolia').split()[-1]
        except RuntimeError as e:
            wt.record('sepolia', p, f'unknown:{me.lower()}:nonce{nonce}', status='send-error', signer='DEPLOYER',
                      error=str(e)[:200])
            wt.refuse(f'cast send failed for DEPLOYER nonce {nonce} (recorded): settle it before anything else')
        wt.record('sepolia', p, h, status='pending', signer='DEPLOYER', to=x['to'].lower(), function=x['function'],
                  bitmap=x['bitmap'], gasLimit=x['gasLimit'], estimate=x['gasEstimate'], nonce=nonce,
                  planBlock=plan['block'], commit=plan['commit'])
        rc = wt.receipt('sepolia', h)
        if rc is None:
            wt.refuse(f'{h}: no receipt yet (recorded as pending): settle it, then run `send` again')
        ok = int(rc['status'], 16) == 1
        wt.record_update(h, status='ok' if ok else 'FAILED', block=int(rc['blockNumber'], 16),
                         gasUsed=int(rc['gasUsed'], 16))
        if not ok:
            wt.refuse(f'{p}: {h} reverted (recorded as FAILED)')
        print(f'{p}: {h} ok (block {int(rc["blockNumber"], 16)})')
    return verify_cmd()


def verify_cmd():
    if not PLAN.exists():
        wt.refuse('no plan')
    plan = json.loads(PLAN.read_text())
    me = plan['sender']
    names = json.loads(NAMES.read_text())
    ureg = names['userRegistry']
    import names_live as nl  # dns(), fmt_status(): the G2 reading of `warrant`
    b = wt.block_number('sepolia')
    errs = []

    def want(cond, msg):
        if not cond:
            errs.append(msg)

    pid = str(int(keccak(PARENT), 16))
    post = read_pre(me, b)
    r = {'check1_userRegistryEmancipated': post['userRegistryEmancipated'],
         'rootRoles': post['rootRoles'], 'rootRoleCount': post['rootRoleCount'],
         'rootUnemancipatedCounts': post['rootUnemancipatedCounts'],
         'check2_parentSixCounts': post['parentSixCounts'], 'check2_ethRegistryEmancipated': post['ethRegistryEmancipated'],
         'parentTokenRoles': post['parentTokenRoles'], 'parentSubregistry': post['parentSubregistry'],
         'parentOwner': post['parentOwner'],
         'factoryVerifies': word(VFACTORY, 'verifyContract(address)(address)', ureg, block=b)[0],
         'parentExpiry': u(word(ETH_REGISTRY, 'getExpiry(uint256)(uint64)', pid, block=b)[0])}
    want(post['userRegistryEmancipated'] is True, 'check 1: UserRegistry.isEmancipated() is false')
    want(int(post['rootRoles'], 16) == ROLE_REGISTRAR, f"roles(0, deployer) = {post['rootRoles']}, not ROLE_REGISTRAR")
    want(int(post['parentSixCounts'], 16) == 0, f"check 2: parent six counts {post['parentSixCounts']}")
    want(post['ethRegistryEmancipated'] is True, 'check 2: ETH_REGISTRY.isEmancipated() is false')
    want(int(post['parentTokenRoles'], 16) & PARENT_SIX == 0, f"deployer parent-token roles {post['parentTokenRoles']}")
    want(post['parentSubregistry'].lower() == ureg.lower(), 'check 0: warrantine.eth subregistry moved')
    want(r['factoryVerifies'].lower() == USER_REGISTRY_IMPL.lower(), 'check 0: the factory does not verify the registry')
    out_names = []
    for e in names['names']:
        lab = e['label']
        n = post['names'][lab]
        was = plan['pre']['names'][lab]
        want(int(n['unemancipatedCounts'], 16) == 0, f"check 3: {lab} counts {n['unemancipatedCounts']}")
        want(n['resolver'].lower() == names['resolver'].lower() == was['resolver'].lower(), f'{lab}: resolver moved')
        want(n['subregistry'].lower() == was['subregistry'].lower(), f'{lab}: subregistry moved')
        lh = str(int(keccak(lab), 16))
        exp_a = u(word(ureg, 'getExpiry(uint256)(uint64)', lh, block=b)[0])
        data = wt.run(['cast', 'calldata', 'text(bytes32,string)', e['node'], 'warrant'])
        o = c('call', UR, 'resolve(bytes,bytes)(bytes,address)', nl.dns(lab), data, block=b).split('\n')
        text = wt.run(['cast', 'abi-decode', 'f()(string)', o[0].strip()]).strip().strip('"')
        st = [u(x) for x in word(REGISTRY, 'status(uint256)(uint8,uint8,uint64)', str(e['agentId']), block=b)]
        expect = nl.fmt_status(*st)
        want(text == expect, f'{lab}: warrant via UR {text!r} != status() {expect!r}')
        out_names.append({'label': lab, 'name': f'{lab}.{PARENT}.eth', 'node': e['node'], 'agentId': e['agentId'],
                          **n, 'expiry': exp_a, 'lockEnd': min(exp_a, r['parentExpiry']), 'urResolver': o[1].strip(),
                          'warrantViaUR': text, 'statusFormatted': expect})
    txs = []
    for i in range(2):
        rows = [x for x in rows_for(purpose(i), runs()) if x.get('status') != 'FAILED' and not x.get('resolved')]
        want(len(rows) == 1 and rows[0].get('status') == 'ok', f'{purpose(i)}: {len(rows)} settled ok record(s)')
        txs += [{'purpose': x['purpose'], 'tx': x['tx'], 'block': x.get('block'), 'status': x.get('status'),
                 'gasUsed': x.get('gasUsed')} for x in rows]
    rec = {'_doc': 'X2 ENSv2 lock (spec §2 THE LOCK checks 1-3; Lock.t.sol _lock; g4 D7), written by '
                   'script/ops/lock_live.py verify; every value read at verifiedAtBlock',
           'chain': 11155111, 'userRegistry': ureg, 'ethRegistry': ETH_REGISTRY, 'deployer': me,
           'revokedRoot': hex(REVOKE_ROOT), 'revokedParent': hex(REVOKE_PARENT), 'planBlock': plan['block'],
           'verifiedAtBlock': b, 'verifiedBlockHash': c('block', str(b), '--field', 'hash'), 'verifiedUtc': wt.now_utc(),
           'reads': r, 'names': out_names, 'txs': txs, 'ok': not errs, 'errors': errs}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(rec, indent=1) + '\n')
    for x in out_names:
        print(f"{x['name']}: warrant via UR = {x['warrantViaUR']!r}; lock end {x['lockEnd']} (block {b})")
    if errs:
        wt.refuse('verify: ' + '; '.join(errs))
    print(f'verify OK at block {b}: {OUT.relative_to(ROOT)}')


# ------------------------------------------------------------------ selftest

def selftest():
    fails = []

    def expect_refuse(f, why):
        try:
            f()
        except wt.Refused:
            return
        fails.append(f'not refused: {why}')

    def expect_ok(f, why):
        try:
            return f()
        except wt.Refused as e:
            fails.append(f'refused (positive control) {why}: {e}')

    # the revoked bitmap is _lock's, bit by bit (Lock.t.sol lines 141-145, ResolverBase constants)
    lock_root = sum(1 << k for k in (8, 12, 16, 20, 24, 124)) | sum(1 << (k + 128) for k in (0, 8, 12, 16, 20, 24, 124))
    if REVOKE_ROOT != lock_root:
        fails.append(f'REVOKE_ROOT {hex(REVOKE_ROOT)} != _lock {hex(lock_root)}')
    if REVOKE_PARENT != (1 << 20) | (1 << 24) | (1 << 148) | (1 << 152):
        fails.append('REVOKE_PARENT is not _lock\'s')
    if OUR_ROOT_ROLES & ~REVOKE_ROOT != ROLE_REGISTRAR:
        fails.append('_lock does not leave exactly ROLE_REGISTRAR')
    # PC: the live G2 roles lock to REGISTRAR
    expect_ok(lambda: root_post(OUR_ROOT_ROLES, REVOKE_ROOT) == ROLE_REGISTRAR or fails.append('post'), 'root post')
    # a bitmap that keeps RENEW (or only its admin) is refused
    expect_refuse(lambda: root_post(OUR_ROOT_ROLES, REVOKE_ROOT & ~ROLE_RENEW), 'keeps RENEW')
    expect_refuse(lambda: root_post(OUR_ROOT_ROLES, REVOKE_ROOT & ~(ROLE_RENEW << 128)), 'keeps RENEW admin')
    expect_refuse(lambda: root_post(OUR_ROOT_ROLES, REVOKE_ROOT | ROLE_REGISTRAR), 'drops REGISTRAR')
    expect_refuse(lambda: root_post(OUR_ROOT_ROLES & ~ROLE_UPGRADE, REVOKE_ROOT), 'revokes a role not held')
    expect_refuse(lambda: root_post(OUR_ROOT_ROLES | ROLE_CAN_TRANSFER_ADMIN, REVOKE_ROOT), 'an unexpected root role')
    # the parent token: the live pre-state (SUBREG, RESOLVER, their admins, CAN_TRANSFER_ADMIN) locks; a missing one refuses
    live_parent = REVOKE_PARENT | ROLE_CAN_TRANSFER_ADMIN
    expect_ok(lambda: parent_post(live_parent, REVOKE_PARENT) == ROLE_CAN_TRANSFER_ADMIN or fails.append('ppost'),
              'parent post')
    expect_refuse(lambda: parent_post(live_parent & ~(ROLE_SET_RESOLVER << 128), REVOKE_PARENT), 'parent not held')
    expect_refuse(lambda: parent_post(live_parent, with_admin(ROLE_SET_SUBREGISTRY)), 'parent revoke short')
    # assignee counts: sole holder -> 0; a second holder stays
    if counts_post(UNEMANCIPATED & OUR_ROOT_ROLES, REVOKE_ROOT, UNEMANCIPATED) != 0:
        fails.append('sole-holder counts do not reach 0')
    if counts_post((UNEMANCIPATED & OUR_ROOT_ROLES) + ROLE_SET_RESOLVER, REVOKE_ROOT, UNEMANCIPATED) != ROLE_SET_RESOLVER:
        fails.append('a second holder of SET_RESOLVER is not left counted')
    # freshness: PC at 0 and 10 behind; refused at 11 behind and when the head is before the plan
    if not (fresh(100, 100) and fresh(100, 110)) or fresh(100, 111) or fresh(100, 99):
        fails.append('fresh()')
    # the send gate, on a synthetic plan and runs
    plan = {'block': 100, 'scriptSha256': 'S', 'pre': {'rootRoles': hex(OUR_ROOT_ROLES), 'parentTokenRoles':
            hex(live_parent)}, 'calls': [{'preKey': 'rootRoles'}, {'preKey': 'parentTokenRoles'}]}
    pre = dict(plan['pre'])
    ok1 = {'purpose': purpose(0), 'tx': '0x' + '1' * 64, 'status': 'ok'}
    ok2 = {'purpose': purpose(1), 'tx': '0x' + '2' * 64, 'status': 'ok'}
    if expect_ok(lambda: check_send(plan, 105, pre, 'S', []), 'fresh plan, nothing recorded') != [0, 1]:
        fails.append('PC: both steps to send')
    expect_refuse(lambda: check_send(plan, 111, pre, 'S', []), 'stale plan')
    expect_refuse(lambda: check_send(plan, 105, {**pre, 'rootRoles': hex(ROLE_REGISTRAR)}, 'S', []), 'pre-state moved')
    expect_refuse(lambda: check_send(plan, 105, pre, 'T', []), 'script changed')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [ok1, ok2]), 'already recorded (both)')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [{**ok1, 'status': 'pending'}]), 'step 1 pending')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [ok1, {**ok1}]), 'step 1 recorded twice')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [{**ok1, 'tx': 'unknown:0x0:nonce1', 'status': 'send-error'}]),
                  'step 1 send error')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [ok2]), 'step 2 without step 1')
    # PC: step 1 recorded ok is adopted, step 2 still sent (its own pre-state checked; step 1's moved as expected)
    if expect_ok(lambda: check_send(plan, 105, {**pre, 'rootRoles': hex(ROLE_REGISTRAR)}, 'S', [ok1]),
                 'resume after step 1') != [1]:
        fails.append('PC: resume sends step 2 only')
    # PC: a FAILED or resolved record does not count
    if expect_ok(lambda: check_send(plan, 105, pre, 'S', [{**ok1, 'status': 'FAILED'}]), 'failed record') != [0, 1]:
        fails.append('PC: a FAILED record does not block')
    # the real runs.json path is not touched: the record writer on a temp file appends once and is read back
    real = wt.RUNS
    with tempfile.TemporaryDirectory() as d:
        wt.RUNS = pathlib.Path(d) / 'runs.json'
        try:
            wt.record('sepolia', purpose(0), ok1['tx'], status='ok')
            if [step_state(rows_for(purpose(i), runs())) for i in range(2)] != ['adopt', 'send']:
                fails.append('runs.json round trip')
        finally:
            wt.RUNS = real
    if fails:
        print('lock_live selftest FAILED:\n  ' + '\n  '.join(fails))
        sys.exit(1)
    print('lock_live selftest OK')


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd == 'selftest':
        selftest()
        sys.exit(0)
    wt.load_env()
    {'plan': plan_cmd, 'send': send_cmd, 'verify': verify_cmd}.get(cmd, lambda: sys.exit(__doc__))()
