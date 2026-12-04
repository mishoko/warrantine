#!/usr/bin/env python3
"""Deviation 003, live: deploys WarrantRegistry on Sepolia and binds each curator's agent to its vault, every
transaction recorded in audits/runs.json by script (agents/wt.py), never typed by hand.

  registry_live.py deploy plan      forge simulation of script/deploy/DeployRegistry.s.sol (its checks run); no send.
                                    Refuses on a dirty tree or a mutation leftover. After a deploy it only compares.
  registry_live.py deploy send      the plan, script/ops/gas_caps.py, a live estimate, then the creation transaction
                                    from the DEPLOYER keystore (limit max(22M, 1.25 x estimate), at most 30M; F-014),
                                    then `deploy verify`
  registry_live.py deploy verify    the live code hash equals the simulation's, every immutable and constant equals
                                    its expected value (literals, or values the plan computed without the registry)
  registry_live.py stop <agent> <why...>    a planned stop at a quiet point: no child process (a send or an ask) in a
                                    3 s window, then SIGSTOP, checked again, SIGTERM; then its signer's pending
                                    entries are settled, and any entry left pending refuses
  registry_live.py start <agent>    starts it (its .out appended), waits for its own start entry and a heartbeat from
                                    the new pid, and refuses unless it is bound to the newest anchored record
  registry_live.py bind <name> register      IDENTITY.register from the curator key (the NFT owner, ruling s2)
  registry_live.py bind <name> plan [--new-salt] [--accept STATUS]
                                    a random salt (kept; --new-salt only before any request is recorded), then
                                    script/deploy/BindLive.s.sol simulates file + bind as the owner and prints the
                                    calldata; the simulated status must be ACTIVE or STALE unless --accept names it
  registry_live.py bind <name> send [--accept STATUS]   validationRequest, then bind, from the curator key; `verify`
  registry_live.py bind <name> verify [--accept STATUS] the stored warrant against the pre-registered terms (literals)
  registry_live.py --selftest

Each send is done once: before sending, audits/runs.json is searched for an entry of the same purpose; a landed one is
adopted, a pending one is settled from its receipt, a send error stops for the operator (g1-evidence r2 e-M1).
State: output/registry-live/ (deploy.json, <name>.json). Keys reach cast only through keystores (wt.wallet); the RPC
URL only through the environment (wt.run). A curator key is never used while its curator runs: the command refuses.
"""
import json, math, os, pathlib, re, secrets, signal, subprocess, sys, tempfile, time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
import wt  # noqa: E402

STATE = ROOT / 'output' / 'registry-live'
IDENTITY = '0x8004A818BFB912233c491871b3d84c89A494BD9e'
VALIDATION = '0x8004Cb1BF31DAf7788923b405b754f57acEB4272'
FACTORY = '0x2A8F5c8B455aacDCB4Aeddf41986f4A60B24a05d'
REF_POOL = '0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12'
BUNDLER_CODE_HASH = '0xb3c5eb11aabd864c3e89226891eec4b0c3d7b816b32de89fd788c1e2d35d7d87'
DEPLOY_GAS_MIN, DEPLOY_GAS_MAX = 22_000_000, 30_000_000  # F-014: a ~19M live deploy
REF_TICKS = {'kestrel': 202_544, 'magpie': 202_423}  # each vault's tier REF_SQRT_PRICE tick (recovered from TIER_HASH)
TRANSFER = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'
SEED = 10 ** 24 - 10 ** 15  # Touchstone S_SEED - DEAD, in shares
# audits/preregistration.json warrant_parameters.sepolia, as literals (spec §3.6)
TERMS = {'maxBreaches': 2, 'maxBondBurn': SEED * 5 // 100, 'minBond': SEED // 2}
STATUS = ['UNBOUND', 'ACTIVE', 'LAPSED', 'STALE', 'QUARANTINED', 'VOID']
WARRANT_SIG = ('warrant(uint256)(address,uint64,uint32,address,uint64,uint8,uint8,address,uint64,uint8,address,'
               'uint128,uint128,uint128,bytes32,bytes32)')
AGENTS = {'mirror': ['agents/mirror.py', 'run'], 'watchdog': ['agents/watchdog.py', 'run'],
          'kestrel': ['agents/curator.py', 'run', 'kestrel'], 'magpie': ['agents/curator.py', 'run', 'magpie']}
SIGNERS = {'mirror': 'RELAYER', 'kestrel': 'SEP_CURATOR1', 'magpie': 'SEP_CURATOR2', 'watchdog': None}
QUIET_S, QUIET_STEP = 3.0, 0.05


def fleet():
    return json.loads((ROOT / 'agents' / 'fleet.json').read_text())['sepolia']


def curator(name):
    return next(c for c in fleet()['curators'] if c['name'] == name)


def load(n):
    p = STATE / f'{n}.json'
    return json.loads(p.read_text()) if p.exists() else {}


def save(n, d):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / f'{n}.json').write_text(json.dumps(d, indent=1) + '\n')


def same(a, b):
    return str(a).lower() == str(b).lower()


def forge_script(target, env_extra, sender, log_name):
    env = {k: v for k, v in os.environ.items() if not k.endswith('_PK')}
    env.update(env_extra)
    r = subprocess.run(['forge', 'script', target, '--rpc-url', 'sepolia', '--sender', sender], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=3000)
    log = wt.redact(r.stdout + r.stderr)
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / log_name).write_text(log)
    if r.returncode != 0:
        wt.refuse(f'forge script failed (see {STATE / log_name}): {log[-600:]}')
    return log


def logged(log, tag):
    """The value console2.log printed on the line after a bare `tag` line, or after `tag ` on the same line."""
    lines = [x.strip() for x in log.splitlines()]
    if tag in lines:
        return lines[lines.index(tag) + 1]
    m = re.search(rf'^\s*{re.escape(tag)} (\S+)\s*$', log, re.M)
    if not m:
        wt.refuse(f'the forge log has no {tag}')
    return m.group(1)


# ------------------------------------------------------------------ one send per purpose (e-M1)

def prior(purpose, tries=10):
    """The receipt of this purpose's earlier send, if one landed; None if there is none or it reverted. A send error
    or a still-pending entry refuses: the operator settles it first (script/ops/reconcile_pending.py)."""
    rows = [r for r in json.loads(wt.RUNS.read_text()) if r.get('purpose') == purpose and r.get('status') != 'FAILED']
    if not rows:
        return None
    if len(rows) > 1:
        wt.refuse(f'{len(rows)} entries for "{purpose}" in audits/runs.json: the operator decides')
    r = rows[0]
    if str(r.get('tx', '')).startswith('unknown:'):
        wt.refuse(f'"{purpose}" has a send error recorded ({r["tx"]}): find what landed at that nonce first')
    rc = wt.receipt('sepolia', r['tx'], tries=tries)
    if rc is None:
        wt.refuse(f'"{purpose}" ({r["tx"]}) has no receipt yet: wait, then run again')
    ok = int(rc['status'], 16) == 1
    if r.get('status') == 'pending':
        wt.record_update(r['tx'], status='ok' if ok else 'FAILED', block=int(rc['blockNumber'], 16),
                         gasUsed=int(rc['gasUsed'], 16), settledBy='script/ops/registry_live.py')
    if not ok:
        return None
    rc['tx'] = r['tx']
    return rc


def once(purpose, send):
    rc = prior(purpose)
    if rc is not None:
        print(f'"{purpose}": adopted the recorded {rc["tx"]} (no new send)')
        return rc
    return send()


# ------------------------------------------------------------------ deploy (e-M2, e-m1, e-m5)

def clean_tree():
    r = subprocess.run(['git', 'status', '--porcelain', '--', 'src', 'script/deploy', 'foundry.toml', 'lib'], cwd=ROOT,
                       capture_output=True, text=True)
    left = list((ROOT / 'src').rglob('*.mutorig'))
    if r.returncode != 0 or r.stdout.strip() or left:
        wt.refuse('the deploy builds only a clean, committed tree with no mutation leftover: '
                  + (r.stdout.strip()[:300] or ', '.join(map(str, left))))
    return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True, text=True).stdout.strip()


def deploy_plan():
    me = wt.address('DEPLOYER')
    head = clean_tree()
    log = forge_script('script/deploy/DeployRegistry.s.sol:DeployRegistry', {}, me, 'deploy-plan.log')
    dry = json.loads((ROOT / 'broadcast' / 'DeployRegistry.s.sol' / '11155111' / 'dry-run' / 'run-latest.json').read_text())
    tx = [t for t in dry['transactions'] if t['transactionType'] == 'CREATE']
    if len(tx) != 1:
        wt.refuse(f'expected one CREATE in the plan, found {len(tx)}')
    code = tx[0]['transaction']['input']
    plan = {'commit': head, 'sender': me, 'initcodeKeccak': wt.run(['cast', 'keccak', code]),
            'simCodehash': logged(log, 'SIM_CODEHASH'), 'floor': int(logged(log, 'EPOCH_FLOOR')),
            'manager': logged(log, 'EXPECT_MANAGER'), 'vaultCodeHash': logged(log, 'EXPECT_VAULT_CODE_HASH'),
            'tierMasked': logged(log, 'EXPECT_TIER_MASKED'), 'epoch': int(logged(log, 'EXPECT_EPOCH')),
            'grid': int(logged(log, 'EXPECT_GRID'))}
    return plan, code


def deploy(mode):
    wt.load_env()
    st = load('deploy')
    if mode == 'verify':
        return verify_deploy()
    plan, code = deploy_plan()
    if st.get('address'):  # never overwrite the record of what was deployed: compare only
        same_build = plan['simCodehash'] == st['plan']['simCodehash']
        print(f"already deployed at {st['address']}; this tree's build {'equals' if same_build else 'DIFFERS FROM'} "
              f"the deployed plan ({plan['simCodehash']} vs {st['plan']['simCodehash']})")
        if mode == 'send':
            wt.refuse('already deployed (output/registry-live/deploy.json)')
        return
    st['plan'] = plan
    save('deploy', st)
    print(f"plan at {plan['commit'][:12]}: EPOCH_FLOOR {plan['floor']}, simulated code hash {plan['simCodehash']}")
    if mode == 'plan':
        return
    g = subprocess.run([sys.executable, 'script/ops/gas_caps.py'], cwd=ROOT, capture_output=True, text=True)
    if g.returncode != 0:
        wt.refuse('gas_caps.py: a cap is below 4x its live cost: ' + wt.redact(g.stdout + g.stderr)[-400:])
    me = plan['sender']

    def send():
        est = int(wt.run(['cast', 'estimate', '--from', me, '--create', code], chain='sepolia').split()[0])
        lim = max(DEPLOY_GAS_MIN, math.ceil(est * 1.25))
        if lim > DEPLOY_GAS_MAX:
            wt.refuse(f'the live deploy estimate {est} needs a limit above {DEPLOY_GAS_MAX}: the owner decides')
        print(f'live estimate {est}; gas limit {lim}')
        nonce = int(wt.run(['cast', 'nonce', '--block', 'pending', me], chain='sepolia'))
        try:
            h = wt.run(['cast', 'send', '--async', *wt.wallet('DEPLOYER'), '--nonce', str(nonce), '--gas-limit',
                        str(lim), '--create', code], chain='sepolia').split()[-1]
        except RuntimeError as e:
            wt.record('sepolia', '003 WarrantRegistry deploy', f'unknown:{me.lower()}:nonce{nonce}',
                      status='send-error', signer='DEPLOYER', error=str(e)[:200])
            wt.refuse(f'cast send failed for DEPLOYER nonce {nonce} (recorded): check it before anything else')
        wt.record('sepolia', '003 WarrantRegistry deploy', h, status='pending', signer='DEPLOYER', function='create',
                  gasLimit=lim, estimate=est, commit=plan['commit'])
        rc = wt.receipt('sepolia', h)
        if rc is None:
            wt.refuse(f'{h}: no receipt yet (recorded as pending): run `deploy send` again to settle and adopt it')
        ok = int(rc['status'], 16) == 1
        wt.record_update(h, status='ok' if ok else 'FAILED', block=int(rc['blockNumber'], 16),
                         gasUsed=int(rc['gasUsed'], 16))
        if not ok:
            wt.refuse(f'{h} reverted on chain (recorded as FAILED)')
        rc['tx'] = h
        return rc

    rc = once('003 WarrantRegistry deploy', send)
    addr = wt.run(['cast', 'to-check-sum-address', rc['contractAddress']])
    st.update(address=addr, tx=rc['tx'], block=int(rc['blockNumber'], 16), gasUsed=int(rc['gasUsed'], 16))
    save('deploy', st)
    verify_deploy()


def expected_getters(plan):
    return {'FACTORY()(address)': FACTORY, 'IDENTITY()(address)': IDENTITY, 'VALIDATION()(address)': VALIDATION,
            'BUNDLER_CODE_HASH()(bytes32)': BUNDLER_CODE_HASH, 'REF_POOL()(address)': REF_POOL,
            'FEE()(uint24)': '500', 'SPACING()(int24)': '10', 'K()(uint256)': '40', 'G_ID()(uint256)': '43000',
            'G_VAL()(uint256)': '99000', 'G_REC()(uint256)': '1600000', 'G_POST()(uint256)': '40000',
            'SEED_BOND()(uint256)': str(SEED), 'MAX_BOND_BURN()(uint256)': str(SEED * 5 // 100),
            'POLICY_TYPEHASH()(bytes32)': wt.run(['cast', 'keccak', 'warrantine-v1/sepolia-policy']),
            'EPOCH_FLOOR()(uint32)': str(plan['floor']), 'MANAGER()(address)': plan['manager'],
            'VAULT_CODE_HASH()(bytes32)': plan['vaultCodeHash'], 'EXPECTED_TIER_MASKED()(bytes32)': plan['tierMasked'],
            'EPOCH()(uint256)': str(plan['epoch']), 'GRID()(uint256)': str(plan['grid'])}


def verify_deploy():
    wt.load_env()
    st = load('deploy')
    if not st.get('address'):
        wt.refuse('nothing deployed yet')
    addr, plan, bad = st['address'], st['plan'], []
    for sig, want in expected_getters(plan).items():
        got = wt.call('sepolia', addr, sig)[0]
        if 'int' in sig.split(')(')[1]:
            got = wt.to_int(got)
        if not same(got, want):
            bad.append(f'{sig}: {got} != {want}')
    code = wt.cast('sepolia', 'codehash', addr)
    if not same(code, plan['simCodehash']):
        bad.append(f'code hash {code} != the simulation {plan["simCodehash"]}')
    st.update(codehash=code, checks='ok' if not bad else bad, verifiedUtc=wt.now_utc())
    save('deploy', st)
    if bad:
        wt.refuse('the deployed registry fails its read-back: ' + '; '.join(bad))
    print(f"WarrantRegistry {addr} (tx {st['tx']}, block {st['block']}, gas {st['gasUsed']}): the code hash equals "
          f"the simulation of {plan['commit'][:12]}, and {len(expected_getters(plan))} getters equal their expected values")


# ------------------------------------------------------------------ planned stop and start (e-M3, e-m2, e-m3)

def procs(agent):
    """Every process (but this one) whose argv holds the agent's command as consecutive words, however it was
    started and whatever follows (fail closed: e-m2)."""
    want = AGENTS[agent]
    r = subprocess.run(['ps', '-axo', 'pid=,args='], capture_output=True, text=True)
    out = []
    for line in r.stdout.splitlines():
        pid, _, args = line.strip().partition(' ')
        a = ['agents/' + x.rsplit('/agents/', 1)[-1] if x.endswith('.py') and '/agents/' in x else x
             for x in args.split()]
        if int(pid) != os.getpid() and any(a[i:i + len(want)] == want for i in range(len(a))):
            out.append(int(pid))
    return out


def pids():
    p = wt.OUT / 'pids'
    return dict(line.split() for line in p.read_text().splitlines() if line.strip()) if p.exists() else {}


def write_pids(d):
    (wt.OUT / 'pids').write_text(''.join(f'{k} {v}\n' for k, v in d.items()))


def last_stopped_ts(agent):
    p = wt.OUT / f'{agent}.jsonl'
    ts = 0
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get('kind') == 'stopped':
                ts = int(time.mktime(time.strptime(e['utc'], '%Y-%m-%dT%H:%M:%SZ')) - time.timezone)
    return ts


def is_running(agent):
    """A process, or a heartbeat newer than the agent's last `stopped` entry (a restart this tool did not see)."""
    if procs(agent):
        return True
    a = wt.OUT / f'{agent}.alive'
    try:
        beat = int(json.loads(a.read_text()).get('ts', 0)) if a.exists() else 0
    except ValueError:
        return True  # unreadable: fail closed
    return beat > last_stopped_ts(agent)


def children(pid):
    return subprocess.run(['pgrep', '-P', str(pid)], capture_output=True, text=True).stdout.split()


def quiet(pid, secs=QUIET_S, step=QUIET_STEP):
    t = time.time() + secs
    while time.time() < t:
        if children(pid):
            return False
        time.sleep(step)
    return True


def halt(pid, timeout=900):
    """SIGTERM only at a quiet point: no child (every send and every ask runs as a cast or claude child) seen in a
    dense window, then SIGSTOP, children checked again (a stopped process starts none), then SIGTERM and SIGCONT."""
    end = time.time() + timeout
    while time.time() < end:
        if not quiet(pid):
            time.sleep(0.5)
            continue
        os.kill(pid, signal.SIGSTOP)
        if children(pid):
            os.kill(pid, signal.SIGCONT)
            continue
        os.kill(pid, signal.SIGTERM)
        os.kill(pid, signal.SIGCONT)
        for _ in range(60):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            if subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip() \
                    .startswith('Z'):
                return  # exited; its parent has not reaped it yet
            time.sleep(0.5)
        wt.refuse(f'pid {pid} did not exit after SIGTERM')
    wt.refuse(f'pid {pid} had no quiet point in {timeout} s')


def settle_signer(key):
    """Settle the signer's pending entries from their receipts; refuse while any stays pending or a send error
    stands unresolved (a stopped agent's last send must be accounted for)."""
    if not key:
        return
    left = []
    for r in json.loads(wt.RUNS.read_text()):
        if r.get('signer') != key:
            continue
        if str(r.get('tx', '')).startswith('unknown:') and not r.get('resolved'):
            left.append(r['tx'])
        elif r.get('status') == 'pending':
            rc = wt.receipt(r.get('chain', 'sepolia'), r['tx'], tries=10)
            if rc is None:
                left.append(r['tx'])
                continue
            ok = int(rc['status'], 16) == 1
            wt.record_update(r['tx'], status='ok' if ok else 'FAILED', block=int(rc['blockNumber'], 16),
                             gasUsed=int(rc['gasUsed'], 16), settledBy='script/ops/registry_live.py stop')
    if left:
        wt.refuse(f'{key}: entries still unsettled after the stop: {left}')


def stop(agent, why):
    found = procs(agent)
    if len(found) != 1:
        wt.refuse(f'{agent}: {len(found)} matching processes {found}; expected exactly one')
    pid, listed = found[0], pids().get(agent)
    if listed and int(listed) != pid:
        wt.refuse(f'{agent}: the pids file names {listed}, the running process is {pid}')
    halt(pid)
    wt.log(agent, kind='stopped', why=why, planned=True, pid=pid)
    d = pids()
    d.pop(agent, None)
    write_pids(d)
    settle_signer(SIGNERS.get(agent))
    for line in (wt.OUT / f'{agent}.jsonl').read_text().splitlines()[-3:]:
        json.loads(line)  # the log's tail parses (nothing was cut mid-write)
    print(f'{agent} stopped at a quiet point (pid {pid}): {why}')


def start(agent, wait_s=240):
    if is_running(agent):
        wt.refuse(f'{agent} is already running (a process, or a heartbeat newer than its last stop)')
    t0 = wt.now_utc()
    out = open(wt.OUT / f'{agent}.out', 'a')
    p = subprocess.Popen([sys.executable, *AGENTS[agent]], cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    end, entry, beat = time.time() + wait_s, None, False
    while time.time() < end and not (entry and beat):
        if p.poll() is not None:
            wt.refuse(f'{agent} exited at start with code {p.returncode} (see output/agents/{agent}.out)')
        log = wt.OUT / f'{agent}.jsonl'
        for line in (log.read_text().splitlines()[-20:] if log.exists() else []):
            e = json.loads(line)
            if e.get('kind') == 'start' and e.get('utc', '') >= t0:
                entry = e
        a = wt.OUT / f'{agent}.alive'
        try:
            beat = a.exists() and json.loads(a.read_text()).get('pid') == p.pid
        except ValueError:
            beat = False
        time.sleep(2)
    if not (entry and beat):
        wt.refuse(f'{agent} (pid {p.pid}) wrote no start entry and heartbeat in {wait_s} s: check it')
    d = pids()
    d[agent] = str(p.pid)
    write_pids(d)
    newest = wt.bound_hashes()[1][-1]
    if entry.get('boundTo') != newest:
        wt.refuse(f'{agent} started bound to {entry.get("boundTo")}, not the newest record {newest}')
    print(f'{agent} started (pid {p.pid}), bound to {entry.get("boundTo")}')


# ------------------------------------------------------------------ bind (e-M1, e-M2, e-m4, e-m5)

def refuse_if_curator_runs(name):
    if is_running(name):
        wt.refuse(f'{name} is running (or beat after its last stop) and sends from the same key: stop it first '
                  '(owner ruling s2)')


def register(name):
    wt.load_env()
    refuse_if_curator_runs(name)
    st = load(name)
    if st.get('agentId') is not None:
        return verify_agent(name)
    c = curator(name)
    me = wt.address(c['key'])
    rc = once(f'003 {name} register', lambda: wt.send('sepolia', c['key'], IDENTITY, 'register(string)',
                                                      f'warrantine:sepolia:{name}', purpose=f'003 {name} register',
                                                      extra={'agent': name}))
    ids = [int(lg['topics'][3], 16) for lg in rc['logs'] if same(lg['address'], IDENTITY)
           and lg['topics'][0] == TRANSFER and int(lg['topics'][1], 16) == 0 and int(lg['topics'][2], 16) == int(me, 16)]
    if len(ids) != 1:
        wt.refuse(f"could not read the new agent id from {rc['tx']}'s logs")
    st.update(agentId=ids[0], registerTx=rc['tx'], owner=me)
    save(name, st)
    verify_agent(name)


def verify_agent(name):
    wt.load_env()
    st, c = load(name), curator(name)
    me = wt.address(c['key'])
    owner = wt.call('sepolia', IDENTITY, 'ownerOf(uint256)(address)', str(st['agentId']))[0]
    wallet = wt.call('sepolia', IDENTITY, 'getAgentWallet(uint256)(address)', str(st['agentId']))[0]
    if not (same(owner, me) and same(wallet, me) and same(st['owner'], me)):
        wt.refuse(f"agent {st['agentId']}: owner {owner}, wallet {wallet}, expected {me} for both")
    print(f"{name}: agent {st['agentId']} (tx {st['registerTx']}); owner and wallet = {c['key']}")


def status_ok(code, accept):
    return STATUS[code] in ('ACTIVE', 'STALE') or STATUS[code] == accept


def plan(name, new_salt=False, accept=None):
    wt.load_env()
    st, dep = load(name), load('deploy')
    if st.get('agentId') is None or dep.get('checks') != 'ok':
        wt.refuse('register the agent, and deploy and verify the registry, first')
    if st.get('bindTx'):
        wt.refuse(f'{name} is bound already ({st["bindTx"]})')
    if new_salt:
        if st.get('requestTx') or prior(f'003 {name} validationRequest') is not None:
            wt.refuse('a request with the kept salt is recorded: the salt cannot change now')
        st['salt'] = '0x' + secrets.token_hex(32)
    st.setdefault('salt', '0x' + secrets.token_hex(32))  # fresh once, then kept
    save(name, st)
    c = curator(name)
    env = {'REGISTRY': dep['address'], 'AGENT_ID': str(st['agentId']), 'OWNER': st['owner'], 'VAULT': c['vault'],
           'HOOK': c['hook'], 'REF_TICK': str(REF_TICKS[name]), 'SALT': st['salt']}
    log = forge_script('script/deploy/BindLive.s.sol:BindLive', env, st['owner'], f'{name}-plan.log')
    m = re.search(r'PLAN_STATUS (\d+) (\d+)', log)
    if not m:
        wt.refuse('the plan log has no PLAN_STATUS')
    new = {'policyHash': logged(log, 'PLAN_POLICY_HASH'), 'requestHash': logged(log, 'PLAN_REQUEST_HASH'),
           'requestCalldata': logged(log, 'PLAN_REQUEST_CALLDATA'), 'bindCalldata': logged(log, 'PLAN_BIND_CALLDATA'),
           'maxBondBurn': int(logged(log, 'PLAN_MAX_BOND_BURN')), 'minBond': int(logged(log, 'PLAN_MIN_BOND')),
           'simulatedStatus': [int(m.group(1)), int(m.group(2))], 'registry': dep['address']}
    if new['maxBondBurn'] != TERMS['maxBondBurn'] or new['minBond'] != TERMS['minBond']:
        wt.refuse(f"the plan's terms differ from the pre-registered ones: {new['maxBondBurn']}, {new['minBond']}")
    if st.get('requestHash') and st.get('requestTx') and not same(st['requestHash'], new['requestHash']):
        wt.refuse('the recorded request was filed with another request hash')
    s = new['simulatedStatus'][0]
    if not status_ok(s, accept):
        wt.refuse(f'the simulated status is {STATUS[s]} (reason {new["simulatedStatus"][1]}): the runbook binds into '
                  f'ACTIVE or STALE only; the owner decides (--accept {STATUS[s]})')
    st.update(new)
    save(name, st)
    print(f"{name}: plan ok; requestHash {st['requestHash']}; simulated status {STATUS[s]} (reason "
          f"{new['simulatedStatus'][1]})")


def send(name, accept=None):
    wt.load_env()
    refuse_if_curator_runs(name)
    st, dep = load(name), load('deploy')
    if not st.get('bindCalldata'):
        wt.refuse('plan first')
    if dep.get('address') != st.get('registry') or dep.get('checks') != 'ok':
        wt.refuse('the plan names another registry, or the registry is not verified')
    if not status_ok(st['simulatedStatus'][0], accept):
        wt.refuse('the plan simulated a status the runbook does not bind into: the owner decides (--accept)')
    c = curator(name)
    for step, to, data, field in (('validationRequest', VALIDATION, st['requestCalldata'], 'requestTx'),
                                  ('bind', st['registry'], st['bindCalldata'], 'bindTx')):
        if st.get(field):
            continue
        purpose = f'003 {name} {step}'

        def go(to=to, data=data, purpose=purpose, step=step):
            r = wt.send('sepolia', c['key'], to, data, purpose=purpose, extra={'agent': name})
            wt.record_update(r['tx'], function=step)
            return r
        rc = once(purpose, go)
        st[field] = rc['tx']
        if step == 'bind':
            st['bindBlock'] = int(rc['blockNumber'], 16)
        save(name, st)
    verify_bind(name, accept)


def verify_bind(name, accept=None):
    wt.load_env()
    st, c, dep = load(name), curator(name), load('deploy')
    reg, aid, me = st['registry'], str(st['agentId']), wt.address(c['key'])
    w = wt.call('sepolia', reg, WARRANT_SIG, aid)
    names = ['vault', 'bindBlock', 'synced', 'hook', 'qBlock', 'qReason', 'maxBreaches', 'owner', 'voidBlock',
             'voidReason', 'wallet', 'maxBondBurn', 'minBond', 'acc', 'requestHash', 'policyHash']
    want = {0: c['vault'], 1: st['bindBlock'], 2: dep['plan']['floor'], 3: c['hook'], 4: 0, 5: 0,
            6: TERMS['maxBreaches'], 7: me, 8: 0, 9: 0, 10: me, 11: TERMS['maxBondBurn'], 12: TERMS['minBond'],
            14: st['requestHash'], 15: st['policyHash']}
    if accept == 'QUARANTINED':
        want.pop(4)
        want.pop(5)  # an accepted quarantine may be latched by the time this reads
    bad = []
    for i, v in want.items():
        got = wt.to_int(w[i]) if isinstance(v, int) else w[i]
        if not same(got, v):
            bad.append(f'{names[i]}: {got} != {v}')
    if wt.to_int(wt.call('sepolia', reg, 'agentOf(address)(uint256)', c['vault'])[0]) != st['agentId']:
        bad.append('agentOf(vault) is not this agent')
    s = [wt.to_int(x) for x in wt.call('sepolia', reg, 'status(uint256)(uint8,uint8,uint64)', aid)]
    if not status_ok(s[0], accept):
        bad.append(f'status {STATUS[s[0]]} (reason {s[1]})')
    st.update(statusAfterBind=s, bindChecks='ok' if not bad else bad, verifiedUtc=wt.now_utc())
    save(name, st)
    if bad:
        wt.refuse(f'{name}: the stored warrant fails its read-back: ' + '; '.join(bad))
    print(f"{name}: agent {aid} bound to {c['vault']} under the pre-registered terms (request {st['requestTx']}, "
          f"bind {st['bindTx']}); status {STATUS[s[0]]} (reason {s[1]})")


# ------------------------------------------------------------------ selftest

def selftest():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='registry-live-'))
    real = (wt.RUNS, wt.OUT, wt.receipt, wt.send, dict(AGENTS))
    try:
        wt.RUNS, wt.OUT = tmp / 'runs.json', tmp / 'agents'
        wt.OUT.mkdir()
        wt.RUNS.write_text('[]')
        # e-M1: a send that records pending, then fails on the receipt wait; the re-run sends nothing
        sends = []

        def fake_send(*a, purpose, **k):
            sends.append(purpose)
            wt.record('sepolia', purpose, '0xaa', status='pending')
            wt.refuse('no receipt (recorded as pending)')
        wt.send = fake_send
        wt.receipt = lambda chain, tx, tries=0, wait=0: None
        for _ in range(2):
            try:
                once('003 x register', lambda: wt.send('sepolia', 'K', 'to', 'sig', purpose='003 x register'))
            except wt.Refused:
                pass
        assert sends == ['003 x register'], sends
        # it landed: adopted, still no new send; a reverted one allows a new send; a send error refuses
        wt.receipt = lambda chain, tx, tries=0, wait=0: {'status': '0x1', 'blockNumber': '0x5', 'gasUsed': '0x1'}
        rc = once('003 x register', lambda: sends.append('again'))
        assert sends == ['003 x register'] and rc['tx'] == '0xaa', (sends, rc)
        assert json.loads(wt.RUNS.read_text())[0]['status'] == 'ok'
        wt.record('sepolia', '003 y bind', '0xbb', status='pending')
        wt.receipt = lambda chain, tx, tries=0, wait=0: {'status': '0x0', 'blockNumber': '0x6', 'gasUsed': '0x1'}
        assert once('003 y bind', lambda: 'sent') == 'sent'
        wt.record('sepolia', '003 z bind', 'unknown:0x1:nonce3', status='send-error')
        try:
            once('003 z bind', lambda: sends.append('z'))
            raise AssertionError('a send error must refuse')
        except wt.Refused:
            pass
        assert 'z' not in sends
        # e-m2: a curator process is found by its argv (here with a trailing flag and no pids-file line)
        AGENTS['zz'] = ['agents/curator.py', 'run', 'zz']
        mark = tmp / 'child-done'
        code = ('import subprocess, time, pathlib\n'
                'subprocess.run(["sleep", "3"])\n'
                f'pathlib.Path("{mark}").write_text("1")\n'
                'time.sleep(120)\n')
        p = subprocess.Popen([sys.executable, '-c', code, str(ROOT / 'agents/curator.py'), 'run', 'zz', '--force'])
        time.sleep(0.5)
        assert procs('zz') == [p.pid] and is_running('zz'), procs('zz')
        # e-M3: the stop waits for the child (the dummy's "send") to finish before it signals
        t = time.time()
        stop('zz', 'selftest')
        assert mark.exists() and time.time() - t >= 2, 'stopped while a child ran'
        assert p.wait(timeout=10) != 0 and not procs('zz')
        assert json.loads((wt.OUT / 'zz.jsonl').read_text().splitlines()[-1])['kind'] == 'stopped'
        (wt.OUT / 'zz.alive').write_text(json.dumps({'ts': int(time.time()) - 5}))
        assert not is_running('zz'), 'a heartbeat older than the stop'
        (wt.OUT / 'zz.alive').write_text(json.dumps({'ts': int(time.time()) + 5}))
        assert is_running('zz'), 'a heartbeat after the stop (a restart this tool did not see)'
        # e-m4: only ACTIVE or STALE bind unless the owner names the status
        assert status_ok(1, None) and status_ok(3, None) and not status_ok(4, None) and status_ok(4, 'QUARANTINED')
        assert logged('x\nSIM_CODEHASH\n  0xab\n', 'SIM_CODEHASH') == '0xab'
        assert logged('  EPOCH_FLOOR 102210\n', 'EPOCH_FLOOR') == '102210'
    finally:
        wt.RUNS, wt.OUT, wt.receipt, wt.send = real[:4]
        AGENTS.clear()
        AGENTS.update(real[4])
    print('registry_live selftest OK')


if __name__ == '__main__':
    a = sys.argv[1:]
    acc = a[a.index('--accept') + 1] if '--accept' in a else None
    if a == ['--selftest']:
        selftest()
    elif a[:1] == ['deploy'] and len(a) == 2 and a[1] in ('plan', 'send', 'verify'):
        deploy(a[1])
    elif a[:1] == ['stop'] and len(a) >= 3 and a[1] in AGENTS:
        wt.load_env()
        stop(a[1], ' '.join(a[2:]))
    elif a[:1] == ['start'] and len(a) == 2 and a[1] in AGENTS:
        wt.load_env()
        start(a[1])
    elif a[:1] == ['bind'] and len(a) >= 3 and a[1] in REF_TICKS and a[2] in ('register', 'plan', 'send', 'verify'):
        n, step = a[1], a[2]
        if step == 'register':
            register(n)
        elif step == 'plan':
            plan(n, '--new-salt' in a, acc)
        elif step == 'send':
            send(n, acc)
        else:
            verify_bind(n, acc)
    else:
        print(__doc__)
