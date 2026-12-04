"""Shared plumbing for Warrantine's off-chain agents: environment, chain reads through `cast`, guarded sends
from encrypted keystores, the transaction record (`audits/runs.json`), JSONL logs and liveness files.

Rules kept here so every agent obeys them:
- secrets are never printed: RPC URLs are redacted from every message, keys live in keystores under
  `output/keys/` (made by `script/ops/keystores.sh`) and reach `cast` only as `--keystore <path> --password-file <path>`;
- every send is preceded by an `eth_call` dry run of the exact call (a revert sends nothing), carries an explicit gas
  limit (1.5 x the node's estimate, never below the chain's floor), is recorded as `pending` BEFORE the receipt wait
  (a landed transaction is never lost to a timeout), and is then updated from its receipt;
- the record is written by script, never by hand.
"""
import json, os, subprocess, time, datetime as dt, pathlib, fcntl

ROOT = pathlib.Path(__file__).resolve().parents[1]
OUT = ROOT / 'output' / 'agents'
KEYS = ROOT / 'output' / 'keys'
RUNS = ROOT / 'audits' / 'runs.json'
RPC_ENV = {'sepolia': 'ETH_SEPOLIA_RPC_URL', 'mainnet': 'MAINNET_RPC_URL', 'hedera-testnet': None}
HASHIO = 'https://testnet.hashio.io/api'
GAS_FLOOR = {'sepolia': 400_000, 'hedera-testnet': 400_000}
GAS_MARGIN = (3, 2)


class Refused(SystemExit):
    pass


def refuse(why):
    raise Refused(f'refused: {why}')


def load_env():
    """Reads `.env` into os.environ (existing values win). Never prints a value."""
    p = ROOT / '.env'
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        if k.strip().endswith('_PK') or '_PK_' in k:
            continue  # keys never enter the environment: they live in keystores, and subprocesses inherit os.environ
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def rpc(chain):
    if chain == 'hedera-testnet':
        return HASHIO
    v = os.environ.get(RPC_ENV[chain])
    if not v:
        refuse(f'{RPC_ENV[chain]} is not set')
    return v


def redact(text):
    for k in ('ETH_SEPOLIA_RPC_URL', 'MAINNET_RPC_URL'):
        if os.environ.get(k):
            text = text.replace(os.environ[k], f'${k}')
    return text


def run(args, check=True, chain=None):
    """Runs a command. With `chain`, cast reads its RPC URL from ETH_RPC_URL in the child's environment, so the URL
    (which carries a provider key) never appears in the process list."""
    env = {**os.environ, 'ETH_RPC_URL': rpc(chain)} if chain else None
    r = subprocess.run(args, capture_output=True, text=True, env=env)
    if check and r.returncode != 0:
        raise RuntimeError(redact(f'cast {args[1]} failed: {(r.stderr or r.stdout).strip()[-400:]}'))
    return r.stdout.strip()


def cast(chain, *a, block=None):
    """`cast <sub> [--block B] <rest>` against `chain` (options before positionals)."""
    extra = ['--block', str(block)] if block is not None else []
    return run(['cast', a[0], *extra, *a[1:]], chain=chain)


def call(chain, to, sig, *args, block=None):
    """A view call; returns cast's --json list of decoded outputs."""
    out = cast(chain, 'call', '--json', to, sig, *args, block=block)
    return json.loads(out) if out else []


def block_number(chain):
    return int(cast(chain, 'block-number'))


# ------------------------------------------------------------------ keys

def wallet(name):
    ks, pw = KEYS / name, KEYS / '.password'
    if not ks.is_file() or not pw.is_file():
        refuse(f'no keystore for {name} (run script/ops/keystores.sh)')
    return ['--keystore', str(ks), '--password-file', str(pw)]


_ADDR = {}


def address(name):
    """The keystore's own address (the signer), checked against .env's `<name>_ADDRESS` when that is present."""
    if name not in _ADDR:
        a = run(['cast', 'wallet', 'address', *wallet(name)])
        e = os.environ.get(f'{name}_ADDRESS')
        if e and e.lower() != a.lower():
            refuse(f'the {name} keystore address differs from .env')
        _ADDR[name] = a
    return _ADDR[name]


# ------------------------------------------------------------------ the record

def _locked_update(fn):
    RUNS.parent.mkdir(parents=True, exist_ok=True)
    with open(str(RUNS) + '.lock', 'w') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        runs = json.loads(RUNS.read_text()) if RUNS.exists() else []
        fn(runs)
        tmp = RUNS.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(runs, indent=1) + '\n')
        os.replace(tmp, RUNS)  # atomic: a reader never sees a truncated record


def now_utc():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def record(chain, purpose, tx, **extra):
    _locked_update(lambda runs: runs.append({'utc': now_utc(), 'chain': chain, 'purpose': purpose, 'tx': tx, **extra}))


def record_update(tx, **fields):
    def f(runs):
        for r in runs:
            if r.get('tx') == tx:
                r.update(fields)
    _locked_update(f)


# ------------------------------------------------------------------ sends

def receipt(chain, tx, tries=40, wait=4):
    for _ in range(tries):
        try:
            r = subprocess.run(['cast', 'receipt', '--async', '--json', tx], capture_output=True, text=True, timeout=30,
                               env={**os.environ, 'ETH_RPC_URL': rpc(chain)})
        except subprocess.TimeoutExpired:
            r = None
        if r is not None and r.returncode == 0 and r.stdout.strip().startswith('{'):
            return json.loads(r.stdout)
        time.sleep(wait)
    return None


def send(chain, key, to, sig, *args, purpose, dry=False, gas_floor=None, extra=None):
    """Dry run, then (unless dry) send, record pending, wait for the receipt, record the outcome.
    Returns the receipt dict (None when dry). Raises Refused when the dry run reverts or the tx fails."""
    me = address(key)
    try:
        run(['cast', 'call', '--from', me, to, sig, *args], chain=chain)
    except RuntimeError as e:
        refuse(f'dry run of {sig} reverts: {e}')
    if dry:
        return None
    est = int(run(['cast', 'estimate', '--from', me, to, sig, *args], chain=chain).split()[0])
    lim = max(est * GAS_MARGIN[0] // GAS_MARGIN[1], gas_floor or GAS_FLOOR[chain])
    nonce = int(run(['cast', 'nonce', '--block', 'pending', me], chain=chain))
    try:
        h = run(['cast', 'send', '--async', *wallet(key), '--nonce', str(nonce), '--gas-limit', str(lim), to, sig,
                 *args], chain=chain).split()[-1]
    except RuntimeError as e:
        # the broadcast may have happened: record the nonce, so the landed transaction (if any) is found and recorded
        record(chain, purpose, f'unknown:{me.lower()}:nonce{nonce}', status='send-error', signer=key, to=to.lower(),
               function=sig.split('(')[0], error=str(e)[:200], **(extra or {}))
        refuse(f'cast send failed for {key} nonce {nonce} (recorded as pending): check it before anything else')
    record(chain, purpose, h, status='pending', signer=key, to=to.lower(), function=sig.split('(')[0], gasLimit=lim,
           **(extra or {}))
    r = receipt(chain, h)
    if r is None:
        refuse(f'{h}: no receipt after 160 s (recorded as pending): check it before anything else')
    ok = int(r['status'], 16) == 1
    record_update(h, status='ok' if ok else 'FAILED', block=int(r['blockNumber'], 16), gasUsed=int(r['gasUsed'], 16))
    if not ok:
        refuse(f'{h} reverted on chain (recorded as FAILED)')
    r['tx'] = h
    return r


# ------------------------------------------------------------------ binding to the anchored records

PREREG = ROOT / 'audits' / 'preregistration.json'
DEVIATIONS = ROOT / 'audits' / 'deviations'
DEPLOYER = '0x07F30b8e65938aBC2F728878e8AFc51FfEdB8213'


def sha256(path):
    import hashlib
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def anchored(path):
    """(ok, why): `path` has an anchor record whose tx landed on Sepolia, from the deployer, with calldata = sha256."""
    path = pathlib.Path(path)
    a = path.with_name(path.stem + '.anchor.json')
    if not path.exists() or not a.exists():
        return False, f'{path.name}: no anchor record'
    h, rec = sha256(path), json.loads(a.read_text())
    if rec.get('sha256') != h:
        return False, f'{path.name}: the anchor names a different hash'
    tx = json.loads(cast('sepolia', 'tx', '--json', rec['tx']))
    r = receipt('sepolia', rec['tx'], tries=3)
    ok = (r is not None and int(r['status'], 16) == 1 and tx['from'].lower() == DEPLOYER.lower()
          and tx['input'].lower().removeprefix('0x') == h)
    return ok, f'{path.name}: anchored' if ok else f'{path.name}: the anchor tx does not carry the hash from the deployer'


def bound_hashes():
    """The harness file hashes in force: the pre-registration, then each ANCHORED deviation in order (an unanchored
    record is not in force). Returns (hashes, [record names applied])."""
    pre = json.loads(PREREG.read_text())
    hashes, applied = dict(pre['files_sha256']), ['preregistration']
    for d in sorted(DEVIATIONS.glob('[0-9][0-9][0-9].json')):
        if not d.with_name(d.stem + '.anchor.json').exists():
            break
        hashes.update(json.loads(d.read_text()).get('files_sha256_after', {}))
        applied.append(d.stem)
    return hashes, applied


def check_binding(onchain=True):
    """Refuses unless every harness file equals the latest anchored record and every applied record is anchored on
    chain. Called at every agent start: the code that runs is the code that was published."""
    hashes, applied = bound_hashes()
    for name in applied:
        p = PREREG if name == 'preregistration' else DEVIATIONS / f'{name}.json'
        if onchain:
            ok, why = anchored(p)
            if not ok:
                refuse(why)
    bad = [f for f, h in hashes.items() if sha256(ROOT / f) != h]
    if bad:
        refuse(f'harness files differ from the latest anchored record ({applied[-1]}): {", ".join(bad)}')
    return applied[-1]


# ------------------------------------------------------------------ logs and liveness

def log(agent, **obj):
    OUT.mkdir(parents=True, exist_ok=True)
    obj = {'utc': now_utc(), **obj}
    with open(OUT / f'{agent}.jsonl', 'a') as f:
        f.write(json.dumps(obj) + '\n')
    return obj


def beat(agent, **state):
    """The liveness file the watchdog reads: the last heartbeat time and a small state summary."""
    OUT.mkdir(parents=True, exist_ok=True)
    # the pid lets a status reader match the liveness file to one running process exactly (deviation 003)
    (OUT / f'{agent}.alive').write_text(json.dumps({'utc': now_utc(), 'ts': int(time.time()), 'pid': os.getpid(),
                                                     **state}))


# ------------------------------------------------------------------ Uniswap math

_TM = [0xfffcb933bd6fad37aa2d162d1a594001, 0xfff97272373d413259a46990580e213a, 0xfff2e50f5f656932ef12357cf3c7fdcc,
       0xffe5caca7e10e4e61c3624eaa0941cd0, 0xffcb9843d60f6159c9db58835c926644, 0xff973b41fa98c081472e6896dfb254c0,
       0xff2ea16466c96a3843ec78b326b52861, 0xfe5dee046a99a2a811c461f1969c3053, 0xfcbe86c7900a88aedcffc83b479aa3a4,
       0xf987a7253ac413176f2b074cf7815e54, 0xf3392b0822b70005940c7a398e4b70f3, 0xe7159475a2c29b7443b29c7fa6e889d9,
       0xd097f3bdfd2022b8845ad8f792aa5825, 0xa9f746462d870fdf8a65dc1f90e061e5, 0x70d869a156d2a1b890bb3df62baf32f7,
       0x31be135f97d08fd981231505542fcfa6, 0x9aa508b5b7a84e1c677de54f3e99bc9, 0x5d6af8dedb81196699c329225ee604,
       0x2216e584f5fa1ea926041bedfe98, 0x48a170391f7dc42444e8fa2]


def sqrt_at(tick):
    """Uniswap's TickMath.getSqrtPriceAtTick, bit for bit (so a moveTo lands spot exactly on `tick`)."""
    a = abs(int(tick))
    assert a <= 887272, tick
    r = _TM[0] if a & 1 else 1 << 128
    for i in range(1, 20):
        if a & (1 << i):
            r = (r * _TM[i]) >> 128
    if tick > 0:
        r = ((1 << 256) - 1) // r
    return (r >> 32) + (1 if r % (1 << 32) else 0)


def tick_at(sqrt_x96):
    """TickMath.getTickAtSqrtPrice: the greatest tick whose sqrt price is <= sqrt_x96 (by bisection on sqrt_at)."""
    lo, hi = -887272, 887272
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if sqrt_at(mid) <= sqrt_x96:
            lo = mid
        else:
            hi = mid - 1
    return lo


def to_int(x):
    """cast --json renders ints as numbers or decimal strings."""
    return int(x, 0) if isinstance(x, str) else int(x)
