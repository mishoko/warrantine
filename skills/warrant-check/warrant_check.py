#!/usr/bin/env python3
"""warrant-check: is this agent warranted, under which rule, since which block; and is its ENS name locked.

  warrant_check.py check <name | label> [--block N] [--json] [--commit FILE]   e.g. kestrel.warrantine.eth
  warrant_check.py check --chain <id> --agent <agentId> [--block N] [--json] [--commit FILE]
  warrant_check.py commit --ur <address> --factory <address> --out <file> [--block N]
  warrant_check.py build                                     # refresh WarrantCheck.initcode.json from forge's out/
  warrant_check.py selftest                                  # offline; prints "selftest OK"

`check` reads at ONE pinned block (the head minus 2, or `--block N`):
  1. the deploy record (audits/g2/names.json) names the agent's resolver, its runtime code hash, its UserRegistry and
     the entry (chain, contract, agentId, seedBlock) the resolver must serve;
  2. one deployless eth_call runs WarrantCheck.sol's creation code at that block: the resolver the UserRegistry names
     for the label, its code hash, its entry(node), the contract's status(agentId), and, when a lock commitment is
     given, the lock (spec §2: checks 0-3 and EXPIRY; the head may be at most 10 blocks ahead of the pinned block);
  3. the seed block: exactly one Deployed log of the tier factory (deployments/sepolia.json) names the bound vault in
     the recorded seedBlock, and the vault had no code in the block before.
A resolver that fails any of these is UNVERIFIED (exit 3) and the warrant is not answered. The answer is the
contract's status word, its rule (reason) and its since block. This script reports a status; it says nothing about
whether to allocate capital to the agent.

Exit codes: 0 answered; 2 usage or a bad record; 3 UNVERIFIED; 4 a read failed (RPC error).
Environment: ETH_SEPOLIA_RPC_URL (else the public node the page uses), HEDERA_RPC_URL (else Hashio). The seed-block
reads need log history from block 12,265,321: they try the configured RPC, then HISTORY_RPC; if every source fails, the
read failed (exit 4). Writes nothing except `commit --out` and `build`. Sends no transaction.
"""
import datetime, hashlib, json, os, pathlib, re, shutil, subprocess, sys, urllib.request

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NAMES = ROOT / 'audits' / 'g2' / 'names.json'
SEPOLIA_DEPLOY = ROOT / 'deployments' / 'sepolia.json'
HEDERA_DEPLOY = ROOT / 'audits' / 'gf' / 'deploy.json'
DEFAULT_COMMIT = ROOT / 'audits' / 'x2' / 'lock-commit.json'
ARTIFACT = HERE / 'WarrantCheck.initcode.json'
SOURCE = HERE / 'WarrantCheck.sol'
OUT_JSON = ROOT / 'out' / 'WarrantCheck.sol' / 'WarrantCheck.json'
FACTORY_ABI = ROOT / 'out' / 'ITouchstoneFactory.sol' / 'ITouchstoneFactory.json'

SEPOLIA, HEDERA = 11155111, 296
PUBLIC_RPC = {SEPOLIA: 'https://ethereum-sepolia-rpc.publicnode.com', HEDERA: 'https://testnet.hashio.io/api'}
# public Sepolia endpoints that served the seed block's logs and pre-seed code (s13); used for those two reads only
HISTORY_RPC = ['https://sepolia.gateway.tenderly.co', 'https://ethereum-sepolia.gateway.tatum.io']
ARCHIVE_HINT = 'set ETH_SEPOLIA_RPC_URL to an archive node'
X2_LOCK = ROOT / 'audits' / 'x2' / 'lock.json'
RESOLVER_BASE = ROOT / 'test' / 'fork' / 'ens' / 'ResolverBase.sol'
RPC_ENV = {SEPOLIA: 'ETH_SEPOLIA_RPC_URL', HEDERA: 'HEDERA_RPC_URL'}
PIN_LAG = 2  # as the page: every node behind a load-balanced public RPC already has the pinned block
MAX_BEHIND = 10  # spec §2: the pinned block is at most 10 behind the head, else "unknown (stale read)"
EIP1967_IMPL = '0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc'
SEL = {'status': '0x42d21ef7', 'ROOT_REGISTRY': '0xc92cc49a', 'getSubregistry': '0x35af6216',
       'verifyContract': '0x3d200b45'}  # selftest re-derives each with `cast sig` when cast is installed

# WarrantCore's enum order (the same tables as frontend/app.js and script/ops/names_live.py)
STATUS = ['UNBOUND', 'ACTIVE', 'LAPSED', 'STALE', 'QUARANTINED', 'VOID']
REASON = ['NONE', 'BREACHES', 'BOND_BURN', 'UNLATCHED_BREACHES', 'UNLATCHED_BOND_BURN', 'VOID_OWNER', 'VOID_WALLET',
          'STALE_REF', 'STALE_LAG', 'IDENTITY_UNKNOWN', 'BOND', 'RETIRED',
          # Hedera reasons 12-17 (src/hedera/IHedera.sol, HederaWarrant.sol R_*)
          'DRAWDOWN', 'MISSED_HEARTBEAT', 'UNLATCHED_HEARTBEAT', 'ENDED', 'STALE_PRICE', 'STALE_CHECK']
# WarrantCheckLib.Outcome order (= LockCheck.Outcome)
OUTCOME = ['LOCKED', 'UNKNOWN_STALE', 'UNKNOWN_READ_FAILED', 'NOT_LOCKED_ROOT_CHANGED', 'LOCK_ENDED', 'NOT_LOCKED']


class ReadFailed(Exception):
    pass


class BadRecord(Exception):
    pass


# ------------------------------------------------------------------ ABI (the subset WarrantCheck.sol's Query needs)

NAME_T = ('tuple', ['address', 'string', 'string', 'bytes32', 'uint', 'address', 'uint', 'uint'])
COMMIT_T = ('tuple', [('array', 'address'), 'bytes32', 'address', 'bytes32', 'address', 'bytes32', 'address', 'string',
                      'address', 'address', 'string', 'address'])
QUERY_T = ('tuple', [NAME_T, 'bool', COMMIT_T, ('array', 'bytes32'), 'uint'])
RESULT_FIELDS = ['version', 'pinned', 'timestamp',
                 'resolver', 'codeHash', 'entry', 'verified', 'vault',
                 'statusOk', 'status', 'reason', 'since',
                 'outcome', 'lockEnd', 'rootLinks', 'check0Ours', 'check1', 'check2', 'check3']
ADDRESS_FIELDS = {'resolver', 'vault'}
BOOL_FIELDS = {'codeHash', 'entry', 'verified', 'statusOk', 'rootLinks', 'check0Ours', 'check1', 'check2', 'check3'}


def _dynamic(t):
    if t == 'string':
        return True
    if isinstance(t, tuple):
        return t[0] == 'array' or any(_dynamic(x) for x in t[1])
    return False


def _word(n):
    return int(n).to_bytes(32, 'big')


def _enc(t, v):
    if t in ('uint', 'bool'):
        n = int(v)
        if n < 0 or n >= 1 << 256:
            raise ValueError(f'out of range: {v}')
        return _word(n)
    if t == 'address':
        if not re.fullmatch(r'0x[0-9a-fA-F]{40}', str(v)):
            raise ValueError(f'not an address: {v}')
        return _word(int(v, 16))
    if t == 'bytes32':
        b = bytes.fromhex(str(v)[2:])
        if len(b) != 32:
            raise ValueError(f'not a bytes32: {v}')
        return b
    if t == 'string':
        b = str(v).encode()
        return _word(len(b)) + b + b'\0' * (-len(b) % 32)
    if t[0] == 'array':
        return _word(len(v)) + _enc_tuple([t[1]] * len(v), list(v))
    return _enc_tuple(t[1], list(v))


def _enc_tuple(ts, vs):
    if len(ts) != len(vs):
        raise ValueError('arity')
    heads, tails = [], b''
    hsize = 32 * len(ts)
    for t, v in zip(ts, vs):
        if _dynamic(t):
            heads.append(_word(hsize + len(tails)))
            tails += _enc(t, v)
        else:
            heads.append(_enc(t, v))
    return b''.join(heads) + tails


def encode_query(q):
    """abi.encode(Query) for the constructor (one dynamic struct argument)."""
    return _enc_tuple([QUERY_T], [q])


def decode_result(hexdata):
    b = bytes.fromhex(hexdata[2:] if hexdata.startswith('0x') else hexdata)
    if len(b) != 32 * len(RESULT_FIELDS):
        raise ReadFailed(f'the predicate returned {len(b)} bytes, expected {32 * len(RESULT_FIELDS)}')
    out = {}
    for i, f in enumerate(RESULT_FIELDS):
        n = int.from_bytes(b[32 * i:32 * i + 32], 'big')
        out[f] = '0x%040x' % n if f in ADDRESS_FIELDS else bool(n) if f in BOOL_FIELDS else n
    if out['version'] != 1:
        raise ReadFailed(f"unknown predicate version {out['version']}")
    return out


# ------------------------------------------------------------------ JSON-RPC (no key is printed; the URL is never shown)

class Rpc:
    def __init__(self, chain, url=None):
        self.chain = chain
        self.url = url or os.environ.get(RPC_ENV[chain]) or PUBLIC_RPC[chain]

    def __call__(self, method, *params):
        body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': list(params)}).encode()
        req = urllib.request.Request(self.url, data=body, headers={'Content-Type': 'application/json',
                                                                    'User-Agent': 'warrant-check'})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                res = json.loads(r.read())
        except Exception as e:  # noqa: BLE001 (any transport failure is "read failed")
            raise ReadFailed(f'{method}: {type(e).__name__}') from None
        if 'error' in res:
            raise ReadFailed(f"{method}: {str(res['error'].get('message', res['error']))[:160]}")
        return res['result']


class HistoryRpc:
    """For the seed-block reads only: each call tries the sources in order and returns the first answer. A fallback
    source must first answer Sepolia's chain id. Labels only are printed, never URLs."""

    def __init__(self, sources):
        self.sources = sources  # [(label, callable, check_chain)]
        self.chain_ok = set()

    def __call__(self, method, *params):
        errs = []
        for label, src, check_chain in self.sources:
            try:
                if check_chain and label not in self.chain_ok:
                    cid = int(src('eth_chainId'), 16)
                    if cid != SEPOLIA:
                        raise ReadFailed(f'answered chain {cid}')
                    self.chain_ok.add(label)
                return src(method, *params)
            except ReadFailed as e:
                errs.append(f'{label}: {str(e)[:100]}')
        pruned = any(re.search(r'prun|histor|missing trie|state', x, re.I) for x in errs)
        raise ReadFailed(f'seed-block read {method} failed at every source ({"; ".join(errs)})'
                         + (f'; {ARCHIVE_HINT}' if pruned else ''))


def history_rpc(rpc):
    return HistoryRpc([('the configured RPC', rpc, False)] +
                      [(f'fallback {i + 1}', Rpc(SEPOLIA, u), True) for i, u in enumerate(HISTORY_RPC)])


def _hex(n):
    return hex(int(n))


# ------------------------------------------------------------------ records

def load_json(p):
    try:
        return json.loads(pathlib.Path(p).read_text())
    except (OSError, ValueError) as e:
        raise BadRecord(f'cannot read {p}: {e}') from None


def deploy_problems(d):
    p = []
    if d.get('ok') is not True:
        p.append('the deploy record does not say ok')
    if d.get('errors') != []:
        p.append('the deploy record lists errors')
    if d.get('chain') != SEPOLIA:
        p.append(f"the deploy record is for chain {d.get('chain')}")
    return p


def find_entry(names, query=None, chain=None, agent=None):
    """The deploy record's entry for `query` (a full name or a label) or for (chain, agentId)."""
    parent = f"{names['parent']}"
    for e in names['names']:
        if query is not None and query.lower() in (e['name'].lower(), e['label'].lower()):
            return e
        if chain is not None and int(e['chain']) == int(chain) and int(e['agentId']) == int(agent):
            return e
    if query is not None:
        raise BadRecord(f'{query} is not a name in the deploy record ({parent}: '
                        f"{', '.join(e['label'] for e in names['names'])})")
    return None


def resolver_base_constants():
    """ETH_REGISTRY and USER_REGISTRY_IMPL as the fork tests pin them (ResolverBase.sol), read from the source."""
    try:
        src = RESOLVER_BASE.read_text()
    except OSError as e:
        raise BadRecord(f'cannot read {RESOLVER_BASE}: {e}') from None
    out = {}
    for k, pat in (('ethRegistry', r'\bETH_REGISTRY\s*=\s*\w+\((0x[0-9a-fA-F]{40})\)'),
                   ('userRegistryImpl', r'\bUSER_REGISTRY_IMPL\s*=\s*(0x[0-9a-fA-F]{40})\b')):
        m = re.findall(pat, src)
        if len(m) != 1:
            raise BadRecord(f'{RESOLVER_BASE.name}: expected one {k} constant, found {len(m)}')
        out[k] = m[0]
    return out


def first_lock_block():
    txs = load_json(X2_LOCK).get('txs') or []
    blocks = [int(t['block']) for t in txs if isinstance(t, dict) and 'block' in t]
    if not blocks:
        raise BadRecord(f'{X2_LOCK} records no lock tx block')
    return min(blocks)


def load_commit(path, names, explicit=False):
    """The lock commitment or None (only when the default file is absent). It must name the record's registry and
    resolver, be read before the first X2 lock tx, and name the fork tests' .eth registry and UserRegistry impl."""
    if path is None:
        return None
    if not pathlib.Path(path).exists():
        if explicit:
            raise BadRecord(f'--commit {path}: no such file')
        return None
    c = load_json(path)
    need = ['readAtBlock', 'universalResolverHops', 'urCodeHash', 'root', 'rootCodeHash', 'ethRegistry', 'ethRegistryCodeHash',
            'verifiableFactory', 'userRegistryImpl', 'parentLabel', 'userRegistry', 'resolver']
    miss = [k for k in need if k not in c]
    if miss:
        raise BadRecord(f'{path} lacks {miss}')
    if c['userRegistry'].lower() != names['userRegistry'].lower() or c['resolver'].lower() != names['resolver'].lower():
        raise BadRecord(f'{path} names another UserRegistry or resolver than the deploy record')
    if f"{c['parentLabel']}.eth" != names['parent']:
        raise BadRecord(f'{path} names another parent than the deploy record')
    lock_block = first_lock_block()
    if not isinstance(c['readAtBlock'], int) or not 0 < c['readAtBlock'] < lock_block:
        raise BadRecord(f"{path} was read at block {c['readAtBlock']}, not before the lock (block {lock_block})")
    for k, v in resolver_base_constants().items():
        if str(c[k]).lower() != v.lower():
            raise BadRecord(f'{path}: {k} {c[k]} is not {RESOLVER_BASE.name}\'s {v}')
    return c


# ------------------------------------------------------------------ the check

def query_for(names, e, commit, head, slots):
    n = [names['userRegistry'], names['parent'].removesuffix('.eth'), e['label'], names['resolverCodeHash'],
         int(e['chain']), e['contract'], int(e['agentId']), int(e['seedBlock'])]
    if commit is None:
        z = '0x' + '00' * 20
        c = [[], '0x' + '00' * 32, z, '0x' + '00' * 32, z, '0x' + '00' * 32, z, '', z, z, '', z]
        return [n, False, c, [], head]
    c = [commit['universalResolverHops'], commit['urCodeHash'], commit['root'], commit['rootCodeHash'],
         commit['ethRegistry'], commit['ethRegistryCodeHash'], commit['verifiableFactory'], commit['parentLabel'],
         commit['userRegistry'], commit['userRegistryImpl'], e['label'], commit['resolver']]
    return [n, True, c, slots, head]


def seed_check(rpc, vault, seed_block, factory, topic):
    """(ok, why): exactly one Deployed log of the tier factory in `seed_block` names `vault`, and the vault had no
    code in the block before (spec §9.1 A7)."""
    zero = '0x' + '00' * 20
    if vault == zero:
        return (seed_block == 0, 'the agent is not bound' if seed_block == 0 else 'a seed block for an unbound agent')
    if seed_block == 0:
        return False, 'no seed block recorded for a bound agent'
    logs = rpc('eth_getLogs', {'fromBlock': _hex(seed_block), 'toBlock': _hex(seed_block), 'address': factory,
                               'topics': [topic]})
    n = sum(1 for lg in logs if len(lg.get('data', '')) >= 66 and int(lg['data'][2:66], 16) == int(vault, 16))
    if n != 1:
        return False, f'{n} Deployed logs for the vault in block {seed_block} (expected exactly 1)'
    if rpc('eth_getCode', vault, _hex(seed_block - 1)) not in ('0x', '0x0', ''):
        return False, f'the vault already had code in block {seed_block - 1}'
    return True, 'the seed block is the tier factory\'s only Deployed log for the vault'


def run_check(e, names, commit, rpc, block=None, artifact=None, history=None):
    """Every read at one pinned block (the seed-block reads at their own historical blocks, via `history`). Returns
    the report dict (no printing)."""
    artifact = artifact or load_json(ARTIFACT)
    chain_id = int(rpc('eth_chainId'), 16)
    if chain_id != SEPOLIA:
        raise ReadFailed(f'the Sepolia RPC answered chain {chain_id}')
    head = int(rpc('eth_blockNumber'), 16)
    pinned = head - PIN_LAG if block is None else int(block)
    if pinned > head or pinned < 1:
        raise BadRecord(f'block {pinned} is not at or below the head {head}')
    slots = []
    if commit is not None:
        slots = [rpc('eth_getStorageAt', h, EIP1967_IMPL, _hex(pinned)) for h in commit['universalResolverHops']]
        slots = ['0x' + s[2:].rjust(64, '0') for s in slots]
    data = artifact['initcode'] + encode_query(query_for(names, e, commit, head, slots)).hex()
    r = decode_result(rpc('eth_call', {'data': data, 'gas': _hex(30_000_000)}, _hex(pinned)))
    if r['pinned'] != pinned:
        raise ReadFailed(f"the node ran the call at block {r['pinned']}, not {pinned}")
    rep = {'name': e['name'], 'chain': int(e['chain']), 'agentId': int(e['agentId']), 'contract': e['contract'],
           'head': head, 'block': pinned, 'blockTime': r['timestamp'], 'resolver': r['resolver'],
           'expectedResolver': names['resolver'], 'vault': r['vault'], 'checks': {}, 'failures': []}

    def chk(k, ok, why):
        rep['checks'][k] = bool(ok)
        if not ok:
            rep['failures'].append(why)

    chk('resolver', r['resolver'].lower() == names['resolver'].lower(),
        f"the UserRegistry names resolver {r['resolver']}, not the deploy record's {names['resolver']}")
    chk('codeHash', r['codeHash'], "the resolver's runtime code hash is not the deploy record's")
    chk('entry', r['entry'], "the resolver's entry for this name is not the deploy record's (chain, contract, agentId, seedBlock)")
    if r['entry']:
        tier_factory = load_json(SEPOLIA_DEPLOY)['touchstone']['factory']
        ok, why = seed_check(history or history_rpc(rpc), r['vault'], int(e['seedBlock']), tier_factory, artifact['deployedTopic'])
        chk('seedBlock', ok, why)
    else:
        chk('seedBlock', False, 'not checked: the entry differs')
    rep['verified'] = bool(not rep['failures'] and r['verified'])
    if r['statusOk']:
        rep['status'] = {'status': _w(STATUS, r['status']), 'reason': _w(REASON, r['reason']), 'since': r['since']}
    else:
        rep['statusError'] = 'status() reverted or returned something else'
    rep['lock'] = lock_report(r, commit)
    return finalize(rep)


def finalize(rep):
    """`warranted`: true/false from the status word; null, with no status, when the resolver is UNVERIFIED or the
    status read failed (an UNVERIFIED name gives no warrant answer, in text or JSON)."""
    if rep['verified'] is False:
        rep.pop('status', None)
        rep.pop('statusError', None)
        rep['warranted'] = None
    else:
        st = rep.get('status')
        rep['warranted'] = (st['status'] == 'ACTIVE') if st else None
    return rep


def _w(table, i):
    return table[i] if 0 <= i < len(table) else f'UNKNOWN({i})'


def lock_report(r, commit):
    if commit is None:
        return {'outcome': 'NOT_EVALUATED', 'text': 'not evaluated: no lock commitment was given (--commit)'}
    out = {'outcome': _w(OUTCOME, r['outcome']), 'lockEnd': r['lockEnd'],
           'checks': {k: r[k] for k in ('rootLinks', 'check0Ours', 'check1', 'check2', 'check3')}}
    end = _date(r['lockEnd'])
    o = out['outcome']
    if o == 'LOCKED':
        out['text'] = (f'LOCKED: we cannot overrule this name until {end} (lockEnd {r["lockEnd"]}); this covers '
                       'resolution through the pinned Universal Resolver only')
    elif o == 'UNKNOWN_STALE':
        out['text'] = f'unknown (stale read): the pinned block is more than {MAX_BEHIND} blocks behind the head'
    elif o == 'NOT_LOCKED_ROOT_CHANGED':
        out['text'] = 'not locked (ENS root changed)'
    elif o == 'LOCK_ENDED':
        out['text'] = f'lock ended {end}'
    elif o == 'NOT_LOCKED':
        failed = [n for k, n in (('check0Ours', 'check 0 (our links)'), ('check1', 'check 1'), ('check2', 'check 2'),
                                 ('check3', 'check 3')) if not r[k]]
        out['text'] = 'not locked' + (f" (failed: {', '.join(failed)})" if failed else ' (an expiry read failed)')
    else:
        out['text'] = f'unknown ({o})'
    return out


def _date(ts):
    try:
        return datetime.datetime.fromtimestamp(int(ts), datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    except (OverflowError, ValueError, OSError):
        return f'timestamp {ts}'


def hedera_report(agent, rpc, block=None):
    """A Hedera agent has no ENS name: its status is read from the warrant contract in the fund's deploy record."""
    warrant = load_json(HEDERA_DEPLOY)['addresses']['warrant']
    chain_id = int(rpc('eth_chainId'), 16)
    if chain_id != HEDERA:
        raise ReadFailed(f'the Hedera RPC answered chain {chain_id}')
    head = int(rpc('eth_blockNumber'), 16)
    pinned = head - PIN_LAG if block is None else int(block)
    if pinned > head or pinned < 1:
        raise BadRecord(f'block {pinned} is not at or below the head {head}')
    ret = rpc('eth_call', {'to': warrant, 'data': SEL['status'] + _word(int(agent)).hex()}, _hex(pinned))
    rep = {'name': None, 'chain': HEDERA, 'agentId': int(agent), 'contract': warrant, 'head': head, 'block': pinned,
           'verified': None, 'checks': {}, 'failures': [],
           'lock': {'outcome': 'NOT_APPLICABLE', 'text': 'not applicable: a Hedera agent has no ENS name'}}
    b = bytes.fromhex(ret[2:])
    if len(b) == 96:
        s, rs, since = (int.from_bytes(b[i:i + 32], 'big') for i in (0, 32, 64))
        rep['status'] = {'status': _w(STATUS, s), 'reason': _w(REASON, rs), 'since': since}
    else:
        rep['statusError'] = 'status() returned something else'
    return finalize(rep)


def answer_lines(rep):
    """The human answer. It states the status, its rule and since block; it does not advise on funding."""
    who = rep['name'] or f"Hedera agent {rep['agentId']}"
    lines = [f"{who}: chain {rep['chain']}, agent {rep['agentId']}, read at block {rep['block']} (head {rep['head']})"]
    if rep['verified'] is False:
        lines.append('resolver: UNVERIFIED: ' + '; '.join(rep['failures']))
        lines.append('warrant: not answered, because the name is UNVERIFIED')
    else:
        if rep['verified']:
            lines.append(f"resolver: VERIFIED {rep['resolver']} (code hash, entry and seed block match the deploy record)")
        st = rep.get('status')
        if st:
            word = 'warranted' if st['status'] == 'ACTIVE' else 'not warranted'
            lines.append(f"warrant: {word}: {st['status']}, rule {st['reason']}, since block {st['since']}")
        else:
            lines.append(f"warrant: unknown ({rep.get('statusError')})")
    lines.append(f"lock: {rep['lock']['text']}")
    return lines


def exit_code(rep):
    if rep['verified'] is False:
        return 3
    return 0 if rep.get('status') else 4


# ------------------------------------------------------------------ commit (a candidate for pre-registration)

def cast_keccak(hexdata):
    if not shutil.which('cast'):
        raise BadRecord('`cast` (Foundry) is required for this command')
    p = subprocess.run(['cast', 'keccak', hexdata], capture_output=True, text=True)
    if p.returncode != 0:
        raise BadRecord(f'cast keccak failed: {p.stderr.strip()[:120]}')
    return p.stdout.strip()


def _addr_of(word_hex):
    return '0x' + word_hex[-40:]


def commit_cmd(ur, factory, out, block=None):
    """Reads, at one pinned block, the values a lock commitment freezes, and writes them to `out` for review. A
    commitment is meaningful only if it is read at a block before the lock, which anyone can re-derive with
    `commit --block <that block>` on an archive node; this command never publishes it."""
    names = load_json(NAMES)
    rpc = Rpc(SEPOLIA)
    head = int(rpc('eth_blockNumber'), 16)
    b = _hex(head - PIN_LAG if block is None else int(block))
    hops = [ur]
    while True:
        s = rpc('eth_getStorageAt', hops[-1], EIP1967_IMPL, b)
        if int(s, 16) == 0:
            break
        hops.append(_addr_of(s))
        if len(hops) > 6:
            raise BadRecord('more than 6 proxy hops')
    codehash = lambda a: cast_keccak(rpc('eth_getCode', a, b))  # noqa: E731
    root = _addr_of(rpc('eth_call', {'to': ur, 'data': SEL['ROOT_REGISTRY']}, b))
    eth = _addr_of(rpc('eth_call', {'to': root, 'data': SEL['getSubregistry'] + _enc_tuple(['string'], ['eth']).hex()}, b))
    parent = names['parent'].removesuffix('.eth')
    ureg = _addr_of(rpc('eth_call', {'to': eth, 'data': SEL['getSubregistry'] + _enc_tuple(['string'], [parent]).hex()}, b))
    if ureg.lower() != names['userRegistry'].lower():
        raise BadRecord(f"{names['parent']} points at {ureg}, not the deploy record's UserRegistry")
    impl = _addr_of(rpc('eth_call', {'to': factory, 'data': SEL['verifyContract'] + _word(int(ureg, 16)).hex()}, b))
    c = {'_doc': 'warrant-check lock commitment candidate (spec §2 check 0): values read at readAtBlock, which must '
                 'be before the lock; anyone can re-derive them with `commit --block <readAtBlock>` on an archive node',
         'chain': SEPOLIA, 'readAtBlock': int(b, 16), 'universalResolverHops': hops, 'urCodeHash': codehash(hops[-1]),
         'root': root, 'rootCodeHash': codehash(root), 'ethRegistry': eth, 'ethRegistryCodeHash': codehash(eth),
         'verifiableFactory': factory, 'userRegistryImpl': impl, 'parentLabel': parent,
         'userRegistry': names['userRegistry'], 'resolver': names['resolver']}
    pathlib.Path(out).write_text(json.dumps(c, indent=1) + '\n')
    print(f'wrote {out} (read at block {c["readAtBlock"]}, {len(hops)} hops)')


# ------------------------------------------------------------------ build and selftest

def _canonical(inp):
    if inp['type'].startswith('tuple'):
        return '(' + ','.join(_canonical(x) for x in inp['components']) + ')' + inp['type'][len('tuple'):]
    return inp['type']


def deployed_signature():
    abi = load_json(FACTORY_ABI)['abi']
    ev = next(x for x in abi if x.get('type') == 'event' and x['name'] == 'Deployed')
    return 'Deployed(' + ','.join(_canonical(i) for i in ev['inputs']) + ')'


def build():
    j = load_json(OUT_JSON)
    init = j['bytecode']['object']
    if not init.startswith('0x') or len(init) < 100:
        raise BadRecord(f'{OUT_JSON} has no creation code (run forge build / the fork test first)')
    sig = deployed_signature()
    art = {'_doc': 'creation code of skills/warrant-check/WarrantCheck.sol:WarrantCheck (forge, solc 0.8.26, via_ir, '
                   'cancun), run as a deployless eth_call by warrant_check.py; regenerate with `warrant_check.py build`',
           'sourceSha256': hashlib.sha256(SOURCE.read_bytes()).hexdigest(), 'initcode': init,
           'deployedEvent': sig, 'deployedTopic': cast_keccak('0x' + sig.encode().hex())}
    ARTIFACT.write_text(json.dumps(art, indent=1) + '\n')
    print(f'wrote {ARTIFACT.relative_to(ROOT)} ({len(init) // 2 - 1} bytes of creation code)')


def _cast_literal(t, v):
    """`cast abi-encode`'s argument syntax for a value of type `t` (selftest cross-check only)."""
    if isinstance(t, tuple) and t[0] == 'array':
        return '[' + ','.join(_cast_literal(t[1], x) for x in v) + ']'
    if isinstance(t, tuple):
        return '(' + ','.join(_cast_literal(tt, x) for tt, x in zip(t[1], v)) + ')'
    return ('true' if v else 'false') if t == 'bool' else str(v)


def selftest():
    fails = []

    def t(ok, msg):
        if not ok:
            fails.append(msg)

    # 1. the artifact is the build of the current source (a stale artifact would run another predicate)
    art = load_json(ARTIFACT)
    t(art['sourceSha256'] == hashlib.sha256(SOURCE.read_bytes()).hexdigest(),
      'the artifact was built from another WarrantCheck.sol (run `warrant_check.py build`)')
    if OUT_JSON.exists() and OUT_JSON.stat().st_mtime >= SOURCE.stat().st_mtime:
        t(load_json(OUT_JSON)['bytecode']['object'] == art['initcode'], "the artifact's creation code differs from out/")
    # 2. the ABI encoder: a hand-checked layout of one dynamic struct (offset, then the tuple's head and tail)
    enc = _enc_tuple([('tuple', ['uint', 'string', ('array', 'address')])], [[7, 'ab', ['0x' + '11' * 20]]])
    words = [enc[i:i + 32].hex() for i in range(0, len(enc), 32)]
    t(int(words[0], 16) == 32 and int(words[1], 16) == 7 and int(words[2], 16) == 96 and int(words[3], 16) == 160,
      'tuple head offsets')
    t(int(words[4], 16) == 2 and words[5].startswith('6162') and int(words[6], 16) == 1 and words[7].endswith('11' * 20),
      'string and array tails')
    if shutil.which('cast'):
        q = [['0x' + '22' * 20, 'warrantine', 'kestrel', '0x' + 'ab' * 32, SEPOLIA, '0x' + '33' * 20, 11586, 12265321],
             True, [['0x' + '44' * 20, '0x' + '55' * 20], '0x' + 'cd' * 32, '0x' + '66' * 20, '0x' + 'ef' * 32,
                    '0x' + '77' * 20, '0x' + '01' * 32, '0x' + '88' * 20, 'warrantine', '0x' + '99' * 20,
                    '0x' + 'aa' * 20, 'kestrel', '0x' + 'bb' * 20], ['0x' + '00' * 32, '0x' + '12' * 32], 123]
        sig = ('f(((address,string,string,bytes32,uint256,address,uint256,uint64),bool,(address[],bytes32,address,'
               'bytes32,address,bytes32,address,string,address,address,string,address),bytes32[],uint256))')
        arg = _cast_literal(QUERY_T, q)
        p = subprocess.run(['cast', 'abi-encode', sig, arg], capture_output=True, text=True)
        t(p.returncode == 0 and p.stdout.strip() == '0x' + encode_query(q).hex(),
          f'the Query encoding differs from cast abi-encode ({p.stderr.strip()[:80]})')
        for name, s in (('status', 'status(uint256)'), ('ROOT_REGISTRY', 'ROOT_REGISTRY()'),
                        ('getSubregistry', 'getSubregistry(string)'), ('verifyContract', 'verifyContract(address)')):
            p = subprocess.run(['cast', 'sig', s], capture_output=True, text=True)
            t(p.stdout.strip() == SEL[name], f'selector {s}')
        t(cast_keccak('0x' + art['deployedEvent'].encode().hex()) == art['deployedTopic'], 'the Deployed topic')
    # 3. decoding and the answer: every outcome has its words; the answer never advises funding
    base = dict(version=1, pinned=100, timestamp=1_800_000_000, resolver='0x' + '00' * 19 + '01', codeHash=1, entry=1,
                verified=1, vault=0, statusOk=1, status=1, reason=0, since=90, outcome=0, lockEnd=1_900_000_000,
                rootLinks=1, check0Ours=1, check1=1, check2=1, check3=1)
    raw = '0x' + b''.join(_word(int(base[f], 16) if isinstance(base[f], str) else base[f]) for f in RESULT_FIELDS).hex()
    r = decode_result(raw)
    t(r['pinned'] == 100 and r['resolver'] == '0x' + '00' * 19 + '01' and r['check3'] is True, 'decode')
    try:
        decode_result(raw[:-64])
        t(False, 'a short result is refused')
    except ReadFailed:
        pass
    commit = {'x': 1}
    texts = {}
    for i, o in enumerate(OUTCOME):
        texts[o] = lock_report(dict(r, outcome=i, check1=(o != 'NOT_LOCKED')), commit)['text']
    t(texts['LOCKED'].startswith('LOCKED: we cannot overrule this name until 2030-03-17'), 'LOCKED shows its end')
    t(texts['UNKNOWN_STALE'] == f'unknown (stale read): the pinned block is more than {MAX_BEHIND} blocks behind the head', 'stale')
    t(texts['NOT_LOCKED_ROOT_CHANGED'] == 'not locked (ENS root changed)', 'root changed')
    t(texts['LOCK_ENDED'].startswith('lock ended 2030-03-17'), 'lock ended shows its date')
    t(texts['NOT_LOCKED'] == 'not locked (failed: check 1)', 'not locked names the failed check')
    t(lock_report(r, None)['outcome'] == 'NOT_EVALUATED', 'no commitment: the lock is not evaluated')
    names = {'resolver': '0x' + '00' * 19 + '01'}
    e = {'name': 'kestrel.warrantine.eth', 'chain': SEPOLIA, 'agentId': 1, 'contract': '0x' + '00' * 20}
    rep = {'name': e['name'], 'chain': SEPOLIA, 'agentId': 1, 'head': 102, 'block': 100, 'verified': True,
           'resolver': names['resolver'], 'failures': [], 'status': {'status': 'ACTIVE', 'reason': 'NONE', 'since': 90},
           'lock': lock_report(r, None)}
    ok_lines = answer_lines(rep)
    t('warrant: warranted: ACTIVE, rule NONE, since block 90' in ok_lines and exit_code(rep) == 0, 'ACTIVE answer')
    q = dict(rep, status={'status': 'QUARANTINED', 'reason': 'BREACHES', 'since': 95})
    t('warrant: not warranted: QUARANTINED, rule BREACHES, since block 95' in answer_lines(q), 'QUARANTINED answer')
    u = dict(rep, verified=False, failures=["the resolver's runtime code hash is not the deploy record's"])
    ul = answer_lines(u)
    t(exit_code(u) == 3 and any(x.startswith('resolver: UNVERIFIED') for x in ul) and not any('ACTIVE' in x for x in ul),
      'UNVERIFIED: exit 3 and no warrant answer')
    every = ' '.join(ok_lines + ul + answer_lines(q) + list(texts.values()))
    t(not re.search(r'\b(fund|funding|invest|allocate|buy|sell)\b', every, re.I), 'the answer gives no funding advice')
    # 4. records: the deploy record says ok and every name resolves by label and by (chain, agentId)
    nm = load_json(NAMES)
    t(deploy_problems(nm) == [], f'deploy record: {deploy_problems(nm)}')
    for x in nm['names']:
        t(find_entry(nm, x['label']) is x and find_entry(nm, x['name'].upper()) is x, f"lookup {x['name']}")
        t(find_entry(nm, chain=x['chain'], agent=x['agentId']) is x, f"lookup ({x['chain']}, {x['agentId']})")
    try:
        find_entry(nm, 'nobody')
        t(False, 'an unknown name is refused')
    except BadRecord:
        pass
    selftest_seed(t)
    selftest_records(t, nm)
    selftest_live_seed(t, nm)
    if fails:
        for f in fails:
            print('FAIL', f)
        print(f'warrant-check selftest: {len(fails)} failure(s)')
        return 1
    print('warrant-check selftest OK')
    return 0


def _raises(exc, fn, *a, **k):
    try:
        fn(*a, **k)
    except exc as e:
        return str(e) or True
    return False


class StubRpc:
    """A stub JSON-RPC: `answers` maps a method to a value or to fn(*params); every call is logged."""

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def __call__(self, method, *params):
        self.calls.append((method, params))
        a = self.answers.get(method)
        if isinstance(a, Exception):
            raise a
        if a is None:
            raise ReadFailed(f'{method}: not stubbed')
        return a(*params) if callable(a) else a


def selftest_seed(t):
    """WC-M1: every seed_check branch, each with its control (spec §9.1 A7: the committed seedBlock matches; a
    shifted one does not)."""
    fac, topic, seed = '0x' + 'fa' * 20, '0x' + 'dd' * 32, 12265321
    vault, other, zero = '0x' + '00' * 12 + 'ab' * 20, '0x' + '00' * 12 + 'cd' * 20, '0x' + '00' * 20
    log = lambda v: {'data': '0x' + v[2:].rjust(64, '0') + '00' * 32}  # noqa: E731 (vault, then a second word)

    def stub(logs, code='0x'):
        return StubRpc(eth_getLogs=lambda q: [log(v) for v in logs] if q['fromBlock'] == q['toBlock'] == _hex(seed)
                       and q['address'] == fac and q['topics'] == [topic] else [log(vault), log(vault)],
                       eth_getCode=lambda a, b: code if (a, b) == (vault, _hex(seed - 1)) else '0x' + '60' * 4)
    whys = set()

    def run(rpc, v, sb, want, msg):
        ok, why = seed_check(rpc, v, sb, fac, topic)
        whys.add(re.sub(r'\d+', 'N', why))
        t(ok is want, f'seed_check: {msg} (got {ok}: {why})')
        return rpc

    good = run(stub([vault]), vault, seed, True, 'one matching log, no prior code passes (control)')
    t([m for m, _ in good.calls] == ['eth_getLogs', 'eth_getCode'], 'seed_check reads the logs, then the prior code')
    run(stub([]), vault, seed, False, 'zero Deployed logs fail')
    run(stub([vault, vault]), vault, seed, False, 'two Deployed logs fail')
    run(stub([other]), vault, seed, False, 'a log for another vault fails')
    run(stub([other, vault]), vault, seed, True, 'a log for another vault beside ours passes (control)')
    run(stub([vault], code='0x6080'), vault, seed, False, 'code at seedBlock-1 fails')
    run(stub([vault]), vault, seed + 1, False, 'a shifted seed (+1) fails')
    run(stub([vault]), vault, seed - 1, False, 'a shifted seed (-1) fails')
    u = run(StubRpc(), zero, 0, True, 'an unbound agent with seed 0 passes (control)')
    t(u.calls == [], 'an unbound agent needs no read')
    run(StubRpc(), zero, seed, False, 'an unbound agent with a seed fails')
    run(StubRpc(), vault, 0, False, 'a bound agent with seed 0 fails')
    # every return site of seed_check produced its own reason (a new branch without a case fails here)
    import inspect
    returns = len(re.findall(r'^\s+return\b', inspect.getsource(seed_check), re.M))
    t(len(whys) == returns + 1, f'seed_check: {len(whys)} distinct reasons covered, {returns + 1} branches')
    # WC-M2: the history reads fall back past a pruned source; when all fail, exit 4 with the archive hint
    pruned = ReadFailed('eth_getLogs: pruned history unavailable')
    sep = hex(SEPOLIA)
    h = HistoryRpc([('a', StubRpc(eth_getLogs=pruned), False),
                    ('b', StubRpc(eth_chainId=sep, eth_getLogs=[log(vault)]), True)])
    t(h('eth_getLogs', {}) == [log(vault)], 'history: a pruned source falls back to the next (control)')
    h = HistoryRpc([('a', StubRpc(eth_getLogs=pruned), False), ('b', StubRpc(eth_chainId='0x1', eth_getLogs=[]), True)])
    e = _raises(ReadFailed, h, 'eth_getLogs', {})
    t(e and ARCHIVE_HINT in e, 'history: a fallback on another chain is not used; all failed gives the archive hint')
    e = _raises(ReadFailed, HistoryRpc([('a', StubRpc(eth_getLogs=ReadFailed('eth_getLogs: HTTPError')), False)]),
                'eth_getLogs', {})
    t(e and ARCHIVE_HINT not in e, 'history: a transport failure gives no archive hint (control)')
    import contextlib, io
    g, real = globals(), globals()['run_check']

    def failing(*a, **k):
        raise ReadFailed(f'seed-block read eth_getLogs failed at every source; {ARCHIVE_HINT}')
    g['run_check'] = failing
    try:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = main(['check', 'kestrel'])
        t(code == 4 and ARCHIVE_HINT in err.getvalue(), 'CLI: every history source failed exits 4 with the hint')
        with contextlib.redirect_stderr(io.StringIO()):
            t(main(['check', 'kestrel', '--commit', str(ROOT / 'no-such-commit.json')]) == 2,
              'CLI: an explicit missing --commit exits 2')
    finally:
        g['run_check'] = real


def selftest_records(t, nm):
    """WC-m1 (JSON withholds the status when UNVERIFIED), WC-m2 (an explicit --commit must exist), WC-m3 (the
    commitment was read before the lock and names the fork tests' constants; Hedera --block <= head)."""
    import tempfile
    st = {'status': 'ACTIVE', 'reason': 'NONE', 'since': 90}
    v = finalize({'verified': True, 'status': dict(st)})
    t(v['warranted'] is True and v['status']['status'] == 'ACTIVE', 'JSON: VERIFIED keeps the status (control)')
    u = json.loads(json.dumps(finalize({'verified': False, 'status': dict(st)})))
    t(u['warranted'] is None and 'status' not in u, 'JSON: UNVERIFIED has warranted null and no status')
    t(finalize({'verified': None, 'status': dict(st, status='QUARANTINED')})['warranted'] is False,
      'JSON: a Hedera status gives warranted false')
    base = load_json(DEFAULT_COMMIT)
    t(load_commit(DEFAULT_COMMIT, nm, True) is not None, 'the shipped commitment loads (control)')
    t(load_commit(ROOT / 'no-such-commit.json', nm, False) is None, 'a missing default commitment is not evaluated')
    t(_raises(BadRecord, load_commit, ROOT / 'no-such-commit.json', nm, True), 'an explicit missing --commit is refused')
    lock_block = first_lock_block()
    t(lock_block == 12280711 and base['readAtBlock'] < lock_block, 'the X2 lock block is read from lock.json')
    consts = resolver_base_constants()
    t(consts['userRegistryImpl'].lower() == base['userRegistryImpl'].lower(), 'ResolverBase USER_REGISTRY_IMPL is read')
    with tempfile.TemporaryDirectory() as d:
        def bad(msg, **over):
            c = dict(base, **over)
            for k in [k for k, x in over.items() if x is None]:
                del c[k]
            f = pathlib.Path(d) / 'c.json'
            f.write_text(json.dumps(c))
            t(_raises(BadRecord, load_commit, f, nm, True), f'commitment refused: {msg}')
        bad('read at the lock block', readAtBlock=lock_block)
        bad('read after the lock', readAtBlock=lock_block + 100)
        bad('no readAtBlock', readAtBlock=None)
        bad('another UserRegistry impl', userRegistryImpl='0x' + '11' * 20)
        bad('another .eth registry', ethRegistry='0x' + '22' * 20)
        f = pathlib.Path(d) / 'ok.json'
        f.write_text(json.dumps(dict(base, readAtBlock=lock_block - 1)))
        t(load_commit(f, nm, True) is not None, 'a commitment read one block before the lock loads (control)')
    word = lambda n: _word(n).hex()  # noqa: E731
    h = lambda: StubRpc(eth_chainId=hex(HEDERA), eth_blockNumber=hex(100),  # noqa: E731
                        eth_call='0x' + word(1) + word(0) + word(42))
    t(_raises(BadRecord, hedera_report, 320, h(), 101), 'Hedera: --block above the head is refused')
    r = hedera_report(320, h(), 100)
    t(r['status']['status'] == 'ACTIVE' and r['block'] == 100 and r['warranted'] is True,
      'Hedera: --block at the head reads (control)')


def selftest_live_seed(t, nm):
    """WC-M1 live (archive-gated): the recorded seed of the first name passes and seed+-1 fail, on ETH_SEPOLIA_RPC_URL
    only (no fallback); skipped without it."""
    if not os.environ.get(RPC_ENV[SEPOLIA]):
        print(f'selftest: live seed case skipped ({RPC_ENV[SEPOLIA]} unset)')
        return
    e = nm['names'][0]
    rpc = Rpc(SEPOLIA)
    try:
        rep = run_check(e, nm, None, rpc, history=rpc)
        fac = load_json(SEPOLIA_DEPLOY)['touchstone']['factory']
        topic = load_json(ARTIFACT)['deployedTopic']
        seed = int(e['seedBlock'])
        t(rep['checks'].get('seedBlock') is True, f"live: {e['label']}'s recorded seed {seed} passes")
        for sb in (seed - 1, seed + 1):
            t(seed_check(rpc, rep['vault'], sb, fac, topic)[0] is False, f"live: {e['label']} seed {sb} fails")
        print(f"selftest: live seed case ran ({e['label']}, seed {seed} and +-1)")
    except ReadFailed as x:
        t(False, f'live seed case: read failed ({x})')


# ------------------------------------------------------------------ CLI

def _arg(argv, flag, default=None):
    if flag in argv:
        i = argv.index(flag)
        if i + 1 >= len(argv):
            raise BadRecord(f'{flag} needs a value')
        v = argv[i + 1]
        del argv[i:i + 2]
        return v
    return default


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], list(argv[1:])
    try:
        if cmd in ('selftest', '--selftest') and not rest:
            return selftest()
        if cmd == 'build' and not rest:
            build()
            return 0
        if cmd == 'commit':
            ur, fac, out, blk = (_arg(rest, f) for f in ('--ur', '--factory', '--out', '--block'))
            if rest or not (ur and fac and out):
                raise BadRecord('usage: commit --ur <address> --factory <address> --out <file> [--block N]')
            commit_cmd(ur, fac, out, blk)
            return 0
        if cmd == 'check':
            blk, chain, agent = _arg(rest, '--block'), _arg(rest, '--chain'), _arg(rest, '--agent')
            cpath = _arg(rest, '--commit')
            as_json = '--json' in rest
            rest = [x for x in rest if x != '--json']
            if blk is not None and not re.fullmatch(r'\d+', blk):
                raise BadRecord('--block takes a block number')
            if (chain is None) == (len(rest) != 1) or (chain is None) != (agent is None) or len(rest) > 1:
                raise BadRecord('usage: check <name | label> | check --chain <id> --agent <agentId>')
            if chain is not None and int(chain) == HEDERA:
                rep = hedera_report(int(agent), Rpc(HEDERA), blk)
            else:
                names = load_json(NAMES)
                probs = deploy_problems(names)
                if probs:
                    raise BadRecord('; '.join(probs))
                e = find_entry(names, rest[0] if rest else None, chain, agent)
                if e is None:
                    raise BadRecord(f'no name in the deploy record for chain {chain}, agent {agent}')
                rep = run_check(e, names, load_commit(cpath or DEFAULT_COMMIT, names, cpath is not None),
                                Rpc(SEPOLIA), blk)
            print(json.dumps(rep, indent=1) if as_json else '\n'.join(answer_lines(rep)))
            return exit_code(rep)
        print(__doc__)
        return 2
    except BadRecord as e:
        print(f'warrant-check: {e}', file=sys.stderr)
        return 2
    except ReadFailed as e:
        print(f'warrant-check: unknown (read failed): {e}', file=sys.stderr)
        return 4


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
