"""Shared plumbing for Warrantine's off-chain agents (spec §5): environment, chain reads through `cast`, guarded sends
from encrypted keystores, the transaction record (`audits/runs.json`), JSONL logs and liveness files.

Rules kept here so every agent obeys them:
- secrets are never printed: RPC URLs are redacted from every message, keys live in keystores under
  `output/keys/` (made by `script/ops/keystores.sh`) and reach `cast` only as `--keystore <path> --password-file <path>`;
- every send is preceded by an `eth_call` dry run of the exact call (a revert sends nothing), carries an explicit gas
  limit (1.5 x the node's estimate, never below the chain's floor), is recorded as `pending` BEFORE the receipt wait
  (a landed transaction is never lost to a timeout), and is then updated from its receipt;
- the record is written by script, never by hand (W-04).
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


def run(args, check=True):
    r = subprocess.run(args, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(redact(f'cast {args[1]} failed: {(r.stderr or r.stdout).strip()[-400:]}'))
    return r.stdout.strip()


def cast(chain, *a, block=None):
    """`cast <sub> --rpc-url R [--block B] <rest>` (options before positionals)."""
    extra = ['--block', str(block)] if block is not None else []
    return run(['cast', a[0], '--rpc-url', rpc(chain), *extra, *a[1:]])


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


def address(name):
    return os.environ[f'{name}_ADDRESS'] if f'{name}_ADDRESS' in os.environ else run(['cast', 'wallet', 'address', *wallet(name)])


# ------------------------------------------------------------------ the record

def _locked_update(fn):
    RUNS.parent.mkdir(parents=True, exist_ok=True)
    with open(str(RUNS) + '.lock', 'w') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        runs = json.loads(RUNS.read_text()) if RUNS.exists() else []
        fn(runs)
        RUNS.write_text(json.dumps(runs, indent=1) + '\n')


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
        r = subprocess.run(['cast', 'receipt', '--json', '--rpc-url', rpc(chain), tx], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            return json.loads(r.stdout)
        time.sleep(wait)
    return None


def send(chain, key, to, sig, *args, purpose, dry=False, gas_floor=None, extra=None):
    """Dry run, then (unless dry) send, record pending, wait for the receipt, record the outcome.
    Returns the receipt dict (None when dry). Raises Refused when the dry run reverts or the tx fails."""
    me = address(key)
    try:
        run(['cast', 'call', '--rpc-url', rpc(chain), '--from', me, to, sig, *args])
    except RuntimeError as e:
        refuse(f'dry run of {sig} reverts: {e}')
    if dry:
        return None
    est = int(run(['cast', 'estimate', '--rpc-url', rpc(chain), '--from', me, to, sig, *args]).split()[0])
    lim = max(est * GAS_MARGIN[0] // GAS_MARGIN[1], gas_floor or GAS_FLOOR[chain])
    h = run(['cast', 'send', '--async', *wallet(key), '--rpc-url', rpc(chain), '--gas-limit', str(lim), to, sig,
             *args]).split()[-1]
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
    (OUT / f'{agent}.alive').write_text(json.dumps({'utc': now_utc(), 'ts': int(time.time()), **state}))


# ------------------------------------------------------------------ Uniswap math

def sqrt_at(tick):
    from decimal import Decimal as D, getcontext
    getcontext().prec = 80
    return int((D('1.0001') ** int(tick)).sqrt() * (D(2) ** 96))


def tick_at(sqrt_x96):
    """floor(log_1.0001(price)), checked against sqrt_at so the result is exact at the boundary."""
    import math
    t = math.floor(math.log((sqrt_x96 / 2 ** 96) ** 2) / math.log(1.0001))
    while sqrt_at(t + 1) <= sqrt_x96:
        t += 1
    while sqrt_at(t) > sqrt_x96:
        t -= 1
    return t


def to_int(x):
    """cast --json renders ints as numbers or decimal strings."""
    return int(x, 0) if isinstance(x, str) else int(x)
