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
                         Refuses when the deployer lacks a revoked role, holds a root role `_lock` does not expect, the
                         root role counts after the lock are not exactly one REGISTRAR holder (the deployer), or the
                         predicted post-state is not LOCKED (another account holding an unemancipated role). A step
                         already recorded settled ok is adopted (step 1: roles(0, deployer) must read exactly REGISTRAR)
                         and only the remaining step is planned; a pending or unsettled record refuses.
  lock_live.py send      refuses unless the plan is at most 10 blocks old, this script is unchanged since the plan, the
                         whole pre-state still reads as planned (a step adopted since the plan: its expected post-state)
                         and each call's calldata, recomputed from the constants, is the plan's; sends the steps in order with the
                         DEPLOYER keystore, once (a step recorded ok is adopted, never re-sent; any other record
                         refuses), records each hash, block and status in audits/runs.json. Then verify.
  lock_live.py verify    at ONE pinned block after the lock: checks 1-3 (isEmancipated, roles(0, deployer) == REGISTRAR,
                         root role counts == one REGISTRAR holder, check 3 per name, check 2 on the parent token and
                         ETH_REGISTRY.isEmancipated()), check 0's own
                         links, each name's resolver/subregistry unchanged, each name's `warrant` text via the Universal
                         Resolver equal to status(); writes audits/x2/lock.json (every value read by script).
  lock_live.py overrule  read-only, sends nothing: eth_calls from the deployer of setResolver and setSubregistry on each
                         agent name in the UserRegistry and on warrantine.eth in ETH_REGISTRY, at the current block
                         (each must revert with EACUnauthorizedAccountRoles; its selector is recorded) and at block
                         PRE_LOCK_BLOCK before the lock (the control: each must go through); writes
                         audits/x2/overrule.json. Exit 1 when any call disagrees with its expectation.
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
OVERRULE_OUT = ROOT / 'audits' / 'x2' / 'overrule.json'
PRE_LOCK_BLOCK = 12280700  # before the first lock transaction (block 12280711)
PROBE = '0x000000000000000000000000000000000000dEaD'  # the resolver / subregistry the attempt would point at
# EnhancedAccessControl's refusal: bytes4(keccak256("EACUnauthorizedAccountRoles(uint256,uint256,address)"))
EAC_SIG = 'EACUnauthorizedAccountRoles(uint256,uint256,address)'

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


def nib_sub(counts, revoke):
    """Per-role assignee counts after one holder of each `revoke` role gives it up (a 0 count stays 0)."""
    for k in range(64):
        if revoke >> (4 * k) & 1 and counts >> (4 * k) & 0xF:
            counts -= 1 << (4 * k)
    return counts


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


# the pre-state keys each step moves (an adopted step's keys are compared with the plan's expected post-state)
STEP_KEYS = (('rootRoles', 'rootRoleCount', 'rootUnemancipatedCounts', 'userRegistryEmancipated'),
             ('parentTokenRoles', 'parentSixCounts'))


def step_states(rs):
    """Both steps' states from runs.json; refuses a pending, send-error or duplicate record (the operator settles it),
    both steps already ok, or step 2 recorded without step 1."""
    states = [step_state(rows_for(purpose(i), rs)) for i in range(2)]
    if states == ['adopt', 'adopt']:
        wt.refuse('both lock steps are already recorded ok: run `verify`')
    if states == ['send', 'adopt']:
        wt.refuse('step 2 is recorded but step 1 is not: the operator decides')
    return states


def root_counts_errs(roles, counts):
    """m1: after the lock the UserRegistry's root role count word shows exactly one REGISTRAR holder (the deployer,
    whose own bitmap is exactly REGISTRAR) and zero holders of every other root role (RENEW, SET_PARENT, all admins)."""
    errs = []
    if roles != KEPT_ROOT:
        errs.append(f'roles(0, deployer) = {hex(roles)}, not exactly ROLE_REGISTRAR')
    if counts != KEPT_ROOT:
        errs.append(f'root role counts {hex(counts)}: not exactly one REGISTRAR holder and no holder of any other root '
                    'role')
    return errs


def plan_rules(pre, rs):
    """The plan's pure rules: (steps to send, expected post-state, errors), or a refusal. A step recorded settled ok is
    adopted (M1): for step 1 the deployer's root roles must already read exactly REGISTRAR; only the rest is planned."""
    states = step_states(rs)
    todo = [i for i in range(2) if states[i] == 'send']
    errs = []
    rr, rc = int(pre['rootRoles'], 16), int(pre['rootRoleCount'], 16)
    un = int(pre['rootUnemancipatedCounts'], 16)
    if 0 in todo:
        rpost = root_post(rr, REVOKE_ROOT)
        rc_post = nib_sub(rc, REVOKE_ROOT)
        un_post = counts_post(un, REVOKE_ROOT, UNEMANCIPATED)
    else:
        if rr != KEPT_ROOT:
            wt.refuse(f'step 1 is recorded ok but roles(0, deployer) reads {hex(rr)}, not exactly ROLE_REGISTRAR: '
                      'the operator decides')
        rpost, rc_post, un_post = rr, rc, un
    errs += root_counts_errs(rpost, rc_post)  # rpost is REGISTRAR on both paths: only the counts can fail here
    ppost = parent_post(int(pre['parentTokenRoles'], 16), REVOKE_PARENT)
    six_post = counts_post(int(pre['parentSixCounts'], 16), REVOKE_PARENT, PARENT_SIX)
    expect = {'rootRoles': hex(rpost), 'parentTokenRoles': hex(ppost), 'rootRoleCount': hex(rc_post),
              'rootUnemancipatedCounts': hex(un_post), 'userRegistryEmancipated': un_post == 0,
              'parentSixCounts': hex(six_post),
              'names': {lab: {'resolver': n['resolver'], 'subregistry': n['subregistry'], 'unemancipatedCounts': '0x0'}
                        for lab, n in pre['names'].items()}}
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
    return todo, expect, errs


def _same(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def check_send(plan, head, now_pre, script_sha, runs, now_calls):
    """The send gate: the plan's steps still to send, or a refusal. The whole pre-state must read as planned (m2),
    except a step adopted since the plan, whose keys must read the plan's expected post-state; every call to send
    must be the calldata the script's constants give now (m3)."""
    states = step_states(runs)
    if script_sha != plan['scriptSha256']:
        wt.refuse('script/ops/lock_live.py changed since the plan: re-plan')
    if not fresh(plan['block'], head):
        wt.refuse(f"the plan is from block {plan['block']}, the head is {head} (> {MAX_BEHIND} behind): re-plan")
    todo = [i for i in range(2) if states[i] == 'send']
    planned = plan['todo']
    if not set(todo) <= set(planned):
        wt.refuse(f'step(s) {[i + 1 for i in todo if i not in planned]} must be sent but the plan adopted them: re-plan')
    since = {k for i in planned if i not in todo for k in STEP_KEYS[i]}
    for k in sorted(set(plan['pre']) | set(now_pre)):
        want = plan['expectedPost'].get(k) if k in since else plan['pre'].get(k)
        if not _same(now_pre.get(k), want):
            wt.refuse(f"{k} reads {now_pre.get(k)}, the plan {'expects' if k in since else 'read'} {want}: re-plan")
    for i in todo:
        a, b = plan['calls'][i], now_calls[i]
        for f in ('to', 'function', 'calldata'):
            if str(a.get(f)).lower() != str(b.get(f)).lower():
                wt.refuse(f'step {i + 1}: the plan\'s {f} {a.get(f)} is not what the script computes now ({b.get(f)})')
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
    me = wt.address('DEPLOYER')
    b = wt.block_number('sepolia')
    pre = read_pre(me, b)
    if pre['parentOwner'].lower() != me.lower():
        wt.refuse(f"warrantine.eth's owner is {pre['parentOwner']}, not the deployer")
    if pre['parentSubregistry'].lower() != ureg_addr().lower():
        wt.refuse('warrantine.eth does not point at the G2 UserRegistry')
    todo, expect, errs = plan_rules(pre, rs)
    cs = calls(me)
    for i, x in enumerate(cs):
        if i not in todo:
            r = [y for y in rows_for(purpose(i), rs) if y.get('status') == 'ok' and not y.get('resolved')][0]
            x['adopted'] = r['tx']  # recorded ok: never simulated or sent again
            continue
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
            'pre': pre, 'todo': todo, 'calls': cs, 'expectedPost': expect, 'ok': not errs, 'errors': errs}
    PLAN.parent.mkdir(parents=True, exist_ok=True)
    PLAN.write_text(json.dumps(plan, indent=1) + '\n')
    print(f'plan at block {b} (sender DEPLOYER {me}, nonce {nonce})')
    for x in cs:
        if 'adopted' in x:
            print(f"  step {x['step']}: adopted (recorded ok {x['adopted']}); not simulated, not sent")
            continue
        print(f"  step {x['step']}: {x['to']} {x['function']} bitmap {x['bitmap']}; eth_call -> {x['ethCallReturn']}; "
              f"estimate {x['gasEstimate']:,}, limit {x['gasLimit']:,}")
        print(f"    calldata {x['calldata']}")
    print(f"  pre : rootRoles {pre['rootRoles']}; rootRoleCount {pre['rootRoleCount']}; parentTokenRoles "
          f"{pre['parentTokenRoles']}; parentSixCounts {pre['parentSixCounts']}; userRegistry emancipated "
          f"{pre['userRegistryEmancipated']}")
    print(f"  post: rootRoles {expect['rootRoles']}; rootRoleCount {expect['rootRoleCount']}; parentTokenRoles "
          f"{expect['parentTokenRoles']}; root UNEMANCIPATED "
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
    now_calls = calls(me)  # m3: recomputed from the script's constants, never taken from the plan file
    todo = check_send(plan, head, read_pre(me, head), script_sha(), runs(), now_calls)
    price = int(c('gas-price'))
    cost = 2 * price * sum(plan['calls'][i]['gasLimit'] for i in todo)
    print(f'cost bound {cost / 1e18:.8f} ETH (2 x gas price x gas limits); cap {CAP_WEI / 1e18} ETH')
    if cost > CAP_WEI:
        wt.refuse('the cost bound is above the cap: the owner decides')
    for i in range(2):
        x, p = {**plan['calls'][i], **now_calls[i]}, purpose(i)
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
    for e in root_counts_errs(int(post['rootRoles'], 16), int(post['rootRoleCount'], 16)):
        want(False, e)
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


# ------------------------------------------------------------------ overrule (read-only)

def classify(reply, eac_sel):
    """One JSON-RPC eth_call reply -> (reverted, selector, error name). reverted is None when the reply is neither a
    result nor a revert with data (a transport or node error), so it can never pass as either expectation."""
    if 'result' in reply and 'error' not in reply:
        return False, None, None
    err = reply.get('error') or {}
    data = err.get('data')
    if isinstance(data, dict):
        data = data.get('data')
    if not isinstance(data, str) or not data.startswith('0x') or len(data) < 10:
        return None, None, str(err.get('message', 'no revert data'))[:120]
    sel = data[:10].lower()
    return True, sel, ('EACUnauthorizedAccountRoles' if sel == eac_sel else 'unknown')


def judge(row, expect_revert, eac_sel):
    if expect_revert:
        return row['reverted'] is True and row['selector'] == eac_sel
    return row['reverted'] is False


def eth_call(frm, to, data, block):
    import urllib.request
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'eth_call',
                       'params': [{'from': frm, 'to': to, 'data': data}, hex(block)]}).encode()
    req = urllib.request.Request(wt.rpc('sepolia'), data=body, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except Exception as e:  # never echo the URL
        return {'error': {'message': wt.redact(f'{type(e).__name__}: {e}')}}


def overrule_cmd():
    lock = json.loads(OUT.read_text())
    me, ureg = lock['deployer'], lock['userRegistry']
    eac_sel = keccak(EAC_SIG)[:10].lower()
    targets = [(lab + '.warrantine.eth', 'UserRegistry', ureg, int(keccak(lab), 16)) for lab in LABELS]
    targets.append((PARENT + '.eth', 'ETH_REGISTRY', ETH_REGISTRY, int(keccak(PARENT), 16)))
    head = wt.block_number('sepolia')
    blk = {}
    for b in (head, PRE_LOCK_BLOCK):
        bj = json.loads(c('block', '--json', str(b)))
        blk[b] = {'hash': bj['hash'], 'utc': __import__('datetime').datetime.fromtimestamp(
            int(bj['timestamp'], 0), __import__('datetime').timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
    rows, errs = [], []
    for name, reg_name, reg, any_id in targets:
        for fn in ('setResolver', 'setSubregistry'):
            data = wt.run(['cast', 'calldata', f'{fn}(uint256,address)', str(any_id), PROBE])
            for b, when, expect_revert in ((head, 'now', True), (PRE_LOCK_BLOCK, 'before the lock', False)):
                rev, sel, err = classify(eth_call(me, reg, data, b), eac_sel)
                row = {'name': name, 'registry': reg_name, 'address': reg, 'function': f'{fn}(uint256,address)',
                       'anyId': str(any_id), 'block': b, 'when': when, 'expect': 'revert' if expect_revert else 'success',
                       'reverted': rev, 'selector': sel, 'error': err}
                row['ok'] = judge(row, expect_revert, eac_sel)
                if not row['ok']:
                    errs.append(f'{name} {fn} at {b} ({when}): reverted={rev} selector={sel} {err or ""}'.strip())
                rows.append(row)
    out = {'_doc': 'Can our deployer still repoint the names? eth_call only (nothing sent), written by '
                   'script/ops/lock_live.py overrule. After the lock each call must revert with '
                   'EACUnauthorizedAccountRoles; the same calls at a block before the lock are the control and must '
                   'go through.',
           'chain': 11155111, 'deployer': me, 'probe': PROBE, 'eacSelector': eac_sel, 'eacError': EAC_SIG,
           'currentBlock': head, 'currentBlockHash': blk[head]['hash'], 'currentUtc': blk[head]['utc'],
           'preLockBlock': PRE_LOCK_BLOCK, 'preLockBlockHash': blk[PRE_LOCK_BLOCK]['hash'],
           'preLockUtc': blk[PRE_LOCK_BLOCK]['utc'], 'lockTxs': [t['tx'] for t in lock['txs']],
           'calls': rows, 'ok': not errs, 'errors': errs}
    OVERRULE_OUT.write_text(json.dumps(out, indent=1) + '\n')
    n_now = sum(1 for r in rows if r['when'] == 'now' and r['ok'])
    n_pre = sum(1 for r in rows if r['when'] != 'now' and r['ok'])
    print(f'overrule at block {head}: {n_now}/{len(targets) * 2} reverted with {eac_sel}; at block {PRE_LOCK_BLOCK}: '
          f'{n_pre}/{len(targets) * 2} went through -> {OVERRULE_OUT.relative_to(ROOT)}')
    if errs:
        print('overrule FAILED:\n  ' + '\n  '.join(errs))
        sys.exit(1)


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
    # the send gate, on synthetic plans built by plan_rules and synthetic runs
    pre = {'rootRoles': hex(OUR_ROOT_ROLES), 'rootRoleCount': hex(OUR_ROOT_ROLES),
           'rootUnemancipatedCounts': hex(UNEMANCIPATED & OUR_ROOT_ROLES), 'userRegistryEmancipated': False,
           'parentResource': '7', 'parentTokenRoles': hex(live_parent), 'parentSixCounts': hex(REVOKE_PARENT),
           'ethRegistryEmancipated': True, 'parentSubregistry': '0xU', 'parentOwner': '0xD',
           'names': {'kestrel': {'resolver': '0xR', 'subregistry': '0x0', 'unemancipatedCounts': '0x0'}}}
    cs = [{'step': 1, 'to': '0xU', 'function': 'revokeRootRoles(uint256,address)', 'calldata': '0xaa'},
          {'step': 2, 'to': '0xE', 'function': 'revokeRoles(uint256,uint256,address)', 'calldata': '0xbb'}]
    ok1 = {'purpose': purpose(0), 'tx': '0x' + '1' * 64, 'status': 'ok'}
    ok2 = {'purpose': purpose(1), 'tx': '0x' + '2' * 64, 'status': 'ok'}

    def mk(p, rs, block):
        todo, expect, errs = plan_rules(p, rs)
        if errs:
            fails.append(f'plan errors on a clean pre-state: {errs}')
        return {'block': block, 'scriptSha256': 'S', 'pre': p, 'todo': todo, 'expectedPost': expect,
                'calls': [dict(x) for x in cs]}

    plan = mk(pre, [], 100)
    if plan['todo'] != [0, 1] or plan['expectedPost']['rootRoleCount'] != hex(ROLE_REGISTRAR):
        fails.append('PC: a fresh plan sends both steps and leaves one REGISTRAR holder')
    # the pre-state after step 1 alone landed (what the chain reads then)
    pre1 = {**pre, **{k: plan['expectedPost'][k] for k in STEP_KEYS[0]}}
    if expect_ok(lambda: check_send(plan, 105, pre, 'S', [], cs), 'fresh plan, nothing recorded') != [0, 1]:
        fails.append('PC: both steps to send')
    expect_refuse(lambda: check_send(plan, 111, pre, 'S', [], cs), 'stale plan')
    expect_refuse(lambda: check_send(plan, 105, {**pre, 'rootRoles': hex(ROLE_REGISTRAR)}, 'S', [], cs),
                  'pre-state moved')
    expect_refuse(lambda: check_send(plan, 105, pre, 'T', [], cs), 'script changed')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [ok1, ok2], cs), 'already recorded (both)')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [{**ok1, 'status': 'pending'}], cs), 'step 1 pending')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [ok1, {**ok1}], cs), 'step 1 recorded twice')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [{**ok1, 'tx': 'unknown:0x0:nonce1', 'status': 'send-error'}],
                                     cs), 'step 1 send error')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [ok2], cs), 'step 2 without step 1')
    # PC: step 1 recorded ok since a fresh plan is adopted, step 2 still sent (step 1's keys read its expected post)
    if expect_ok(lambda: check_send(plan, 105, pre1, 'S', [ok1], cs), 'resume after step 1') != [1]:
        fails.append('PC: resume sends step 2 only')
    # PC: a FAILED record (a receipt with status 0: settled) does not count
    if expect_ok(lambda: check_send(plan, 105, pre, 'S', [{**ok1, 'status': 'FAILED'}], cs), 'failed record') != [0, 1]:
        fails.append('PC: a FAILED record does not block')
    # M1: step 1 lands, the plan goes stale; re-plan adopts step 1 and plans step 2 only; send sends step 2 only
    expect_refuse(lambda: check_send(plan, 120, pre1, 'S', [ok1], cs), 'M1: the first plan is stale after step 1')
    plan1 = expect_ok(lambda: mk(pre1, [ok1], 120), 'M1: re-plan after step 1')
    if not plan1 or plan1['todo'] != [1]:
        fails.append('M1 PC: the re-plan plans step 2 only')
    else:
        if expect_ok(lambda: check_send(plan1, 125, pre1, 'S', [ok1], cs), 'M1: send after re-plan') != [1]:
            fails.append('M1 PC: send after the re-plan sends step 2 only')
        # the plan adopted step 1 but its record is now gone (resolved): step 1 is not re-sent on that plan
        expect_refuse(lambda: check_send(plan1, 125, pre1, 'S', [], cs), 'M1: a step the plan adopted must be sent')
    # M1: a retry of step 2 after its recorded FAILED re-plans too (PC), a pending step 1 refuses the plan
    if expect_ok(lambda: plan_rules(pre1, [ok1, {**ok2, 'status': 'FAILED'}])[0], 'M1: retry after FAILED') != [1]:
        fails.append('M1 PC: re-plan after a FAILED step 2')
    expect_refuse(lambda: plan_rules(pre1, [{**ok1, 'status': 'pending'}]), 'M1: plan with step 1 pending')
    expect_refuse(lambda: plan_rules(pre1, [{**ok1, 'tx': 'unknown:0x0:nonce1', 'status': 'send-error'}]),
                  'M1: plan with step 1 unsettled send error')
    expect_refuse(lambda: plan_rules(pre1, [ok1, ok2]), 'M1: plan with both steps ok')
    expect_refuse(lambda: plan_rules(pre, [ok1]), 'M1: step 1 recorded ok but the root roles still read pre-lock')
    # m1: the root role counts (plan: pre and post; verify: post) show one REGISTRAR holder, the deployer, and none else
    two_renew = {**pre, 'rootRoleCount': hex(OUR_ROOT_ROLES + ROLE_RENEW)}
    if not expect_ok(lambda: plan_rules(two_renew, [])[2], 'm1: a second RENEW holder'):
        fails.append('m1: a second root RENEW holder is not a plan error')
    other_parent = {**pre1, 'rootRoleCount': hex(ROLE_REGISTRAR | ROLE_SET_PARENT)}
    if not expect_ok(lambda: plan_rules(other_parent, [ok1])[2], 'm1: a SET_PARENT holder after step 1'):
        fails.append('m1: a root SET_PARENT holder after step 1 is not a plan error')
    if root_counts_errs(ROLE_REGISTRAR, ROLE_REGISTRAR):
        fails.append('m1 PC: verify refuses the clean post-state')
    if not root_counts_errs(ROLE_REGISTRAR, ROLE_REGISTRAR | (ROLE_RENEW << 128)):
        fails.append('m1: verify passes a RENEW admin holder')
    if not root_counts_errs(ROLE_REGISTRAR, ROLE_REGISTRAR * 2):
        fails.append('m1: verify passes two REGISTRAR holders')
    if not root_counts_errs(0, ROLE_REGISTRAR):
        fails.append('m1: verify passes a REGISTRAR held by another account')
    # m2: every pre-state value is compared (PC above: the unchanged pre-state sends)
    for k, v in (('parentSubregistry', '0xX'), ('parentOwner', '0xX'), ('rootRoleCount', hex(OUR_ROOT_ROLES * 2)),
                 ('parentSixCounts', '0x0'), ('ethRegistryEmancipated', False),
                 ('names', {'kestrel': {**pre['names']['kestrel'], 'resolver': '0xX'}})):
        expect_refuse(lambda: check_send(plan, 105, {**pre, k: v}, 'S', [], cs), f'm2: {k} moved')
    expect_refuse(lambda: check_send(plan, 105, {**pre1, 'rootRoleCount': hex(ROLE_REGISTRAR | ROLE_RENEW)}, 'S', [ok1],
                                     cs), 'm2: an adopted step 1 whose counts are not the expected post-state')
    expect_refuse(lambda: check_send(plan1, 125, {**pre1, 'parentSubregistry': '0xX'}, 'S', [ok1], cs),
                  'm2: the re-plan\'s pre-state moved')
    # m3: the calldata to send is the one the constants give now (PC above: equal calls send)
    bad = [dict(x) for x in cs]
    bad[1]['calldata'] = '0xbc'
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [], bad), 'm3: step 2 calldata differs')
    expect_refuse(lambda: check_send(plan, 105, pre, 'S', [], [{**cs[0], 'to': '0xX'}, cs[1]]), 'm3: step 1 target')
    if expect_ok(lambda: check_send(plan1, 125, pre1, 'S', [ok1], [{**cs[0], 'calldata': '0xff'}, cs[1]]),
                 'm3 PC: an adopted step is not compared') != [1]:
        fails.append('m3 PC: an adopted step\'s calldata is not sent')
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
    # overrule: a revert with the EAC selector passes "revert"; a success passes "success"; anything else fails both
    eac = '0x' + 'ab' * 4
    for reply, want_rev, want_ok in (
            ({'error': {'code': 3, 'message': 'execution reverted', 'data': eac + '00' * 96}}, True, True),
            ({'error': {'code': 3, 'message': 'execution reverted', 'data': {'data': eac + '00' * 96}}}, True, True),
            ({'result': '0x'}, False, True),
            ({'error': {'code': 3, 'message': 'execution reverted', 'data': '0x12345678'}}, True, False),
            ({'error': {'code': -32000, 'message': 'missing trie node'}}, True, False),
            ({'error': {'code': -32000, 'message': 'missing trie node'}}, False, False),
            ({'result': '0x'}, True, False)):
        rev, sel, err = classify(reply, eac)
        row = {'reverted': rev, 'selector': sel}
        if judge(row, want_rev, eac) != want_ok:
            fails.append(f'overrule judge: {reply} expect_revert={want_rev} gave {not want_ok}')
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
    {'plan': plan_cmd, 'send': send_cmd, 'verify': verify_cmd, 'overrule': overrule_cmd}.get(cmd, lambda: sys.exit(__doc__))()
