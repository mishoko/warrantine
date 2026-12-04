#!/usr/bin/env python3
"""Deviation 003, live: deploys WarrantRegistry on Sepolia and binds each curator's agent to its vault, every
transaction recorded in audits/runs.json by script (agents/wt.py), never typed by hand.

  registry_live.py deploy plan      forge simulation of script/deploy/DeployRegistry.s.sol (its checks run); no send
  registry_live.py deploy send      the same, then the creation transaction from the DEPLOYER keystore with an
                                    explicit gas limit (live gas is above forge's schedule: F-014), then read-back checks
  registry_live.py stop <agent> <why...>    a planned stop: SIGTERM the exact process, log `stopped` with the reason
  registry_live.py start <agent>            start it as before (nohup, its .out appended), update output/agents/pids
  registry_live.py bind <name> register     IDENTITY.register from the curator key (the NFT owner, ruling s2)
  registry_live.py bind <name> plan         a fresh random salt (kept), then script/deploy/BindLive.s.sol simulates
                                            file + bind as the owner and prints the calldata; no send
  registry_live.py bind <name> send         validationRequest, then bind, from the curator key; read-back checks

State: output/registry-live/ (deploy.json, <name>.json). Keys reach cast only through keystores (wt.wallet); the
RPC URL only through the environment (wt.run). The curator key must not be sending for its live curator while a
`bind` step runs: stop the curator first (owner ruling s2), or the command refuses.
"""
import json, os, pathlib, re, secrets, signal, subprocess, sys, time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
import wt  # noqa: E402

STATE = ROOT / 'output' / 'registry-live'
IDENTITY = '0x8004A818BFB912233c491871b3d84c89A494BD9e'
VALIDATION = '0x8004Cb1BF31DAf7788923b405b754f57acEB4272'
DEPLOY_GAS = 22_000_000  # F-014: a ~19M live deploy
REF_TICKS = {'kestrel': 202_544, 'magpie': 202_423}  # each vault's tier REF_SQRT_PRICE tick (recovered from TIER_HASH)
TRANSFER = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'
EXPECT = {'EPOCH_FLOOR()(uint32)': None, 'G_REC()(uint256)': '1600000', 'G_VAL()(uint256)': '99000',
          'G_ID()(uint256)': '43000', 'G_POST()(uint256)': '40000', 'K()(uint256)': '40',
          'FACTORY()(address)': '0x2A8F5c8B455aacDCB4Aeddf41986f4A60B24a05d', 'IDENTITY()(address)': IDENTITY,
          'VALIDATION()(address)': VALIDATION,
          'BUNDLER_CODE_HASH()(bytes32)': '0xb3c5eb11aabd864c3e89226891eec4b0c3d7b816b32de89fd788c1e2d35d7d87'}
AGENTS = {'mirror': ['agents/mirror.py', 'run'], 'watchdog': ['agents/watchdog.py', 'run'],
          'kestrel': ['agents/curator.py', 'run', 'kestrel'], 'magpie': ['agents/curator.py', 'run', 'magpie']}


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


def receipt_or_refuse(h):
    r = wt.receipt('sepolia', h)
    if r is None:
        wt.refuse(f'{h}: no receipt (recorded as pending): check it before anything else')
    ok = int(r['status'], 16) == 1
    wt.record_update(h, status='ok' if ok else 'FAILED', block=int(r['blockNumber'], 16), gasUsed=int(r['gasUsed'], 16))
    if not ok:
        wt.refuse(f'{h} reverted on chain (recorded as FAILED)')
    return r


# ------------------------------------------------------------------ deploy

def deploy(mode):
    wt.load_env()
    me = wt.address('DEPLOYER')
    log = forge_script('script/deploy/DeployRegistry.s.sol:DeployRegistry', {}, me, 'deploy-plan.log')
    floor = int(re.search(r'EPOCH_FLOOR (\d+)', log).group(1))
    dry = json.loads((ROOT / 'broadcast' / 'DeployRegistry.s.sol' / '11155111' / 'dry-run' / 'run-latest.json').read_text())
    tx = [t for t in dry['transactions'] if t['transactionType'] == 'CREATE']
    if len(tx) != 1:
        wt.refuse(f'expected one CREATE in the plan, found {len(tx)}')
    code = tx[0]['transaction']['input']
    st = load('deploy')
    st.update(plan={'floor': floor, 'initcodeKeccak': wt.cast('sepolia', 'keccak', code), 'sender': me})
    save('deploy', st)
    print(f"plan: EPOCH_FLOOR {floor}, initcode keccak {st['plan']['initcodeKeccak']}")
    if mode == 'plan':
        return
    if st.get('address'):
        wt.refuse(f"already deployed at {st['address']} (output/registry-live/deploy.json)")
    nonce = int(wt.run(['cast', 'nonce', '--block', 'pending', me], chain='sepolia'))
    try:
        h = wt.run(['cast', 'send', '--async', *wt.wallet('DEPLOYER'), '--nonce', str(nonce), '--gas-limit',
                    str(DEPLOY_GAS), '--create', code], chain='sepolia').split()[-1]
    except RuntimeError as e:
        wt.record('sepolia', '003 WarrantRegistry deploy', f'unknown:{me.lower()}:nonce{nonce}', status='send-error',
                  signer='DEPLOYER', error=str(e)[:200])
        wt.refuse(f'cast send failed for DEPLOYER nonce {nonce} (recorded): check it before anything else')
    wt.record('sepolia', '003 WarrantRegistry deploy', h, status='pending', signer='DEPLOYER', function='create',
              gasLimit=DEPLOY_GAS)
    r = receipt_or_refuse(h)
    addr = wt.run(['cast', 'to-check-sum-address', r['contractAddress']]).strip()
    st.update(address=addr, tx=h, block=int(r['blockNumber'], 16), gasUsed=int(r['gasUsed'], 16))
    save('deploy', st)
    verify_deploy(addr, floor)


def verify_deploy(addr, floor):
    bad = []
    for sig, want in EXPECT.items():
        got = wt.call('sepolia', addr, sig)[0]
        want = str(floor) if sig.startswith('EPOCH_FLOOR') else want
        if str(got).lower() != str(want).lower():
            bad.append(f'{sig}: {got} != {want}')
    st = load('deploy')
    st['codehash'] = wt.cast('sepolia', 'codehash', addr)
    st['checks'] = 'ok' if not bad else bad
    save('deploy', st)
    if bad:
        wt.refuse('deployed registry fails its read-back checks: ' + '; '.join(bad))
    print(f"WarrantRegistry {addr} (tx {st['tx']}, block {st['block']}, gas {st['gasUsed']}); checks ok; "
          f"codehash {st['codehash']}")


# ------------------------------------------------------------------ planned stop and start

def pids():
    p = wt.OUT / 'pids'
    return dict(line.split() for line in p.read_text().splitlines() if line.strip()) if p.exists() else {}


def write_pids(d):
    (wt.OUT / 'pids').write_text(''.join(f'{k} {v}\n' for k, v in d.items()))


def running(agent):
    pid = pids().get(agent)
    if not pid:
        return None
    r = subprocess.run(['ps', '-o', 'command=', '-p', pid], capture_output=True, text=True)
    want = ' '.join(AGENTS[agent])
    return int(pid) if r.returncode == 0 and r.stdout.strip().endswith(want) else None


def stop(agent, why):
    pid = running(agent)
    if pid is None:
        wt.refuse(f'{agent} is not running (output/agents/pids)')
    os.kill(pid, signal.SIGTERM)
    for _ in range(30):
        if running(agent) is None:
            break
        time.sleep(1)
    if running(agent) is not None:
        wt.refuse(f'{agent} (pid {pid}) did not stop')
    wt.log(agent, kind='stopped', why=why, planned=True)
    d = pids()
    d.pop(agent, None)
    write_pids(d)
    print(f'{agent} stopped (pid {pid}): {why}')


def start(agent):
    if running(agent) is not None:
        wt.refuse(f'{agent} is already running')
    out = open(wt.OUT / f'{agent}.out', 'a')
    p = subprocess.Popen([sys.executable, *AGENTS[agent]], cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    time.sleep(8)
    if p.poll() is not None:
        wt.refuse(f'{agent} exited at start with code {p.returncode} (see output/agents/{agent}.out)')
    d = pids()
    d[agent] = str(p.pid)
    write_pids(d)
    print(f'{agent} started (pid {p.pid})')


# ------------------------------------------------------------------ bind

def refuse_if_curator_runs(name):
    if running(name) is not None:
        wt.refuse(f'{name} is running and sends from the same key: stop it first (owner ruling s2)')


def register(name):
    wt.load_env()
    refuse_if_curator_runs(name)
    st = load(name)
    if st.get('agentId') is not None:
        wt.refuse(f"{name} is already registered as agent {st['agentId']}")
    c = curator(name)
    me = wt.address(c['key'])
    r = wt.send('sepolia', c['key'], IDENTITY, 'register(string)', f'warrantine:sepolia:{name}',
                purpose=f'003 {name} register', extra={'agent': name})
    ids = [int(lg['topics'][3], 16) for lg in r['logs'] if lg['address'].lower() == IDENTITY.lower()
           and lg['topics'][0] == TRANSFER and int(lg['topics'][1], 16) == 0
           and int(lg['topics'][2], 16) == int(me, 16)]
    if len(ids) != 1:
        wt.refuse(f"could not read the new agent id from {r['tx']}'s logs")
    st.update(agentId=ids[0], registerTx=r['tx'], owner=me)
    save(name, st)
    owner = wt.call('sepolia', IDENTITY, 'ownerOf(uint256)(address)', str(ids[0]))[0]
    wallet = wt.call('sepolia', IDENTITY, 'getAgentWallet(uint256)(address)', str(ids[0]))[0]
    if owner.lower() != me.lower() or wallet.lower() != me.lower():
        wt.refuse(f'agent {ids[0]}: owner {owner}, wallet {wallet}, expected {me} for both')
    print(f"{name}: agent {ids[0]} (tx {r['tx']}); owner and wallet = {c['key']}")


def plan(name):
    wt.load_env()
    st, dep = load(name), load('deploy')
    if st.get('agentId') is None or not dep.get('address'):
        wt.refuse('register the agent and deploy the registry first')
    st.setdefault('salt', '0x' + secrets.token_hex(32))  # fresh, kept: re-planning never changes it
    c = curator(name)
    env = {'REGISTRY': dep['address'], 'AGENT_ID': str(st['agentId']), 'OWNER': st['owner'], 'VAULT': c['vault'],
           'HOOK': c['hook'], 'REF_TICK': str(REF_TICKS[name]), 'SALT': st['salt']}
    log = forge_script('script/deploy/BindLive.s.sol:BindLive', env, st['owner'], f'{name}-plan.log')
    lines = [x.strip() for x in log.splitlines()]

    def after(tag):
        return lines[lines.index(tag) + 1]
    m = re.search(r'PLAN_STATUS (\d+) (\d+)', log)
    st.update(policyHash=after('PLAN_POLICY_HASH'), requestHash=after('PLAN_REQUEST_HASH'),
              requestCalldata=after('PLAN_REQUEST_CALLDATA'), bindCalldata=after('PLAN_BIND_CALLDATA'),
              simulatedStatus=[int(m.group(1)), int(m.group(2))],
              maxBondBurn=re.search(r'PLAN_MAX_BOND_BURN (\d+)', log).group(1),
              minBond=re.search(r'PLAN_MIN_BOND (\d+)', log).group(1), registry=dep['address'])
    save(name, st)
    print(f"{name}: plan ok; requestHash {st['requestHash']}; simulated status {st['simulatedStatus']}")


def send(name):
    wt.load_env()
    refuse_if_curator_runs(name)
    st = load(name)
    if not st.get('bindCalldata'):
        wt.refuse('plan first')
    if load('deploy').get('address') != st.get('registry'):
        wt.refuse('the plan names another registry')
    c = curator(name)
    if not st.get('requestTx'):
        r = wt.send('sepolia', c['key'], VALIDATION, st['requestCalldata'], purpose=f'003 {name} validationRequest',
                    extra={'agent': name})
        wt.record_update(r['tx'], function='validationRequest')
        st['requestTx'] = r['tx']
        save(name, st)
    if not st.get('bindTx'):
        r = wt.send('sepolia', c['key'], st['registry'], st['bindCalldata'], purpose=f'003 {name} bind',
                    extra={'agent': name})
        wt.record_update(r['tx'], function='bind')
        st['bindTx'] = r['tx']
        save(name, st)
    reg, aid = st['registry'], str(st['agentId'])
    bound = wt.call('sepolia', reg, 'agentOf(address)(uint256)', c['vault'])[0]
    s = wt.call('sepolia', reg, 'status(uint256)(uint8,uint8,uint64)', aid)
    pol = wt.call('sepolia', reg, 'policy(uint256)(bytes32)', aid)[0]
    if int(wt.to_int(bound)) != st['agentId'] or pol.lower() != st['policyHash'].lower():
        wt.refuse(f'read-back: agentOf {bound}, policy {pol}')
    st['statusAfterBind'] = [wt.to_int(x) for x in s]
    save(name, st)
    print(f"{name}: bound agent {aid} to {c['vault']} (request {st['requestTx']}, bind {st['bindTx']}); "
          f"status {st['statusAfterBind']}")


if __name__ == '__main__':
    a = sys.argv[1:]
    if a[:1] == ['deploy'] and a[1:2] in (['plan'], ['send']):
        deploy(a[1])
    elif a[:1] == ['stop'] and len(a) >= 3 and a[1] in AGENTS:
        stop(a[1], ' '.join(a[2:]))
    elif a[:1] == ['start'] and len(a) == 2 and a[1] in AGENTS:
        start(a[1])
    elif a[:1] == ['bind'] and len(a) == 3 and a[1] in REF_TICKS:
        {'register': register, 'plan': plan, 'send': send}[a[2]](a[1])
    else:
        print(__doc__)
