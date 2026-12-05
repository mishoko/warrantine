#!/usr/bin/env python3
"""GF live on Hedera testnet (296): the single deploy of tUSD, OracleSwap, WarrantFund (+ HederaWarrant) and FundClock,
the three binds, the clock's HBAR and first tick, and the venue's inventory (spec §4.3 items 2, 12, 15; §3.6; §14 rows
37, 39, 40; design internal/drafts/gf-deploy-design.md with its r1-r4 resolutions). Every transaction is recorded in
audits/runs.json by script (agents/wt.py), never typed by hand.

  gf_live.py register [--go]        stage 1 (owner's go-ahead: without --go it only shows the cost): each curator key
                                    registers its agent (IDENTITY.register; the key owns its NFT and is its wallet,
                                    ruling s2), then OPS sends the receipt-calibration and read-class txs (gfd3-1): one
                                    empty and one 100-B tx to a no-entity address (gfd4-1: mirror 404 on /accounts and
                                    /contracts), and top-level calls of latestRoundData (feed proxy), ownerOf,
                                    getAgentWallet (a new agent) and getValidationStatus (an existing filed request).
  gf_live.py plan [--fork-register] the whole sequence on an anvil fork of 296 pinned at one block, no live send:
                                    the ratio r_max from receipts (live vs fork replay at the parent block), the caps
                                    (script/deploy/DeployGF.s.sol caps mode, x the Sepolia s2 ratio for G_REC, each read
                                    cap >= 4x its live Hashio execution), the GF cells re-run with the real caps (env
                                    overrides of the fixture, with a perturbed positive-control run first), the §4.3
                                    clock formula with every fork term x r_max, DeployGF deploy mode (every immutable
                                    checked), then every send replayed on the fork at its explicit limit. Writes
                                    output/gf-live/plan.json and prints the HBAR cost table. --fork-register: stage 1 has
                                    not happened, so the registrations and the calibration txs are simulated on the fork
                                    and both ratio classes are PROVISIONAL (fork-only stand-in r = 1); `send` refuses it.
  gf_live.py send --approved-hbar N stages 2-9 from the plan, each send once (a recorded one adopted, a pending one
                                    settled, a send error stops: registry_live.py resolve), then `verify`.
  gf_live.py fund-ops --amount H --approved-hbar N   one recorded transfer HED_FALLBACK -> HED_OPS (<= 800 HBAR, §14
                                    row 40), only after the owner approved the cost table.
  gf_live.py verify                 at ONE pinned block: F-021(a) runtime == build with immutables masked, every
                                    immutable and the pairing, G_MIN, GAS_LIMIT, the binds (terms by position), the clock
                                    (balance >= budget - recorded clock fees), the inventory, the ratio record's method and
                                    baselines. Sends nothing, but NOT read-only: it runs `forge build` (refuses on a failed
                                    build) and writes. HEAD may differ from the plan's commit only outside src lib
                                    foundry.toml script/deploy (gfx1-2). Every check passes: writes the full record
                                    (assertions, formula, sepoliaRatio, clockBudget, inventory, cells, sizes, inputs; gfx1-1)
                                    to audits/gf/deploy.json; otherwise writes output/gf-live/verify-failed.json and refuses.
  gf_live.py verify-clock           after the first nextCheck: the mirror's scheduled CONTRACTCALL paid by the clock
                                    (transaction_id payer = the clock, SUCCESS), the next Scheduled, each fee <= the
                                    budget's per-tick assumption (refuses above it), the ticks the balance still covers;
                                    recorded in audits/gf/deploy.json.
  gf_live.py --selftest             offline unit tests of the pure logic.

Units: tUSD 6 dp; native HBAR in the EVM is tinybars (8 dp); a JSON-RPC tx value is weibar (tinybar x 1e10). On the
anvil fork there is no conversion, so fork values are sent in tinybar units. Keys reach cast only through keystores
(wt.wallet); RPC URLs only through the environment (wt.run; a local relay for the Sepolia fork). Forge runs only through
output/s9/forge-lock.sh.
"""
import datetime as dt, http.server, json, math, os, pathlib, re, secrets, socket, subprocess, sys, tempfile, threading
import time, urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
import wt  # noqa: E402

STATE = ROOT / 'output' / 'gf-live'
LOCK = ROOT / 'output' / 's9' / 'forge-lock.sh'
CHAIN = 'hedera-testnet'
MIRROR = 'https://testnet.mirrornode.hedera.com/api/v1'
IDENTITY = '0x8004A818BFB912233c491871b3d84c89A494BD9e'
VALIDATION = '0x8004Cb1BF31DAf7788923b405b754f57acEB4272'
FEED = '0x59bC155EB6c6C415fE43255aF66EcF0523c92B4a'
CALIB = '0x7a11000000000000000000000000000000000001'  # gfd4-1: no entity on the testnet mirror (checked each run)
TRANSFER = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'
VALIDATION_REQUEST_TOPIC = '0x530436c3634a98e1e626b0898be2f1e9980cc1bd2a78c07a0aba52d0a48a5059'
HSS_RESCHEDULE = 1_507_879  # G0 live kick gas (audits/g0/hedera.json hss), never scaled
C_STEP, GRACE = 700_000, 600  # owner, s8 (§3.6)
G_POST, C_FRAME = 40_000, 20_000  # the fixture's constants
WORST_STEP = 325_319  # test_GF_C_STEP_covers_twice_the_measured_worst_step (s8)
SUPPLY, T_STOCK = 1_000_000 * 10 ** 6, 1_000 * 10 ** 6  # tUSD supply (the fixture's); inventory tUSD (§14 row 40)
TX_MAX, CREATE_MAX, RUNTIME_MAX = 15_000_000, 30_000, 22_000
MARGIN = 1.5
HSS_PATH_FLOOR, GAS_FLOOR = 2_000_000, 400_000
CONFIRM_TOLERANCE = 1.25  # gfd2-3
FALLBACK_MAX_HBAR = 800
SEPOLIA_CAPS = ROOT / 'audits' / 'g1' / 'gas-caps.json'
G0_REQUEST = '0x686d5cdd3f8117fac296789a41924f119c6a015ba7169431e63891d350231234'  # gas_caps.py
G0_VALIDATOR = '0xFE56d7A5b0A749C4A71085AEA1faEd8038B07f7A'
CELLS = ('test_GF_C_STEP_covers_twice_the_measured_worst_step|test_GF_scheduled_gas_limit_is_below_15M|'
         'test_TQ_C_FRAME_covers_twice_the_measured_frame|test_GF_env_override_of_G_REC_reaches_G_MIN|'
         'test_GF_env_override_of_G_POST_and_C_FRAME_reaches_the_warrant')
OVERRIDE_CELLS = 'test_GF_env_override_of_G_REC_reaches_G_MIN|test_GF_env_override_of_G_POST_and_C_FRAME_reaches_the_warrant'


# ------------------------------------------------------------------ pure logic (selftest covers every function here)

def calldata_cost(data):
    b = bytes.fromhex(data[2:] if data.startswith('0x') else data)
    return sum(4 if x == 0 else 16 for x in b)


def execution(gas, empty, data):
    """gfd2-2/gfd3-1: a receipt's (or an estimate's) gas less that chain's empty-tx figure of the SAME kind less the
    calldata difference from the empty tx."""
    return gas - empty - calldata_cost(data)


def ratio(live, fork):
    if fork <= 0:
        raise ValueError('fork execution must be positive')
    return live / fork


def r_max(classes):
    """The larger of every class ratio; a ratio below 1 never shrinks a fork measurement (floor 1)."""
    vals = [r for c in classes.values() for r in c.values()]
    m = max(vals) if vals else 1.0
    return max(m, 1.0), m


def scale(x, r):
    return math.ceil(x * r)


def g_min(c_step, g_id, g_feed, g_rec, g_post):
    """WarrantFund's constructor formula, integer for integer."""
    return (c_step + 4 * (g_id * 64 // 63 + g_post) + (g_feed * 64 // 63 + g_post) + (g_rec * 64 // 63 + g_post)) \
        * 64 // 63


def gas_limit(honest, g_feed, gmin):
    """test_GF_scheduled_gas_limit_is_below_15M's expression, integer for integer (plan checks that it reproduces the
    cell's logged limit with r = 1)."""
    return (HSS_RESCHEDULE + (honest + g_feed * 64 // 63 + 3 * gmin) * 64 // 63) * 13 // 10


def inventory_hbar(cap, answer):
    """gfd1-6 / §14 row 40: H = ceil(3 CAP / (0.5 P)) whole HBAR; CAP 6-dp USD, answer 8-dp USD per HBAR."""
    return -(-(3 * cap * 2 * 10 ** 8) // (answer * 10 ** 6))


def ticks_to_end(end, now, interval):
    return max(0, -(-(end - now) // interval))


def clock_budget(limit, honest_scaled, price_tb, end, now, interval):
    """gfd1-2, in tinybars: GAS_LIMIT x price x 1.2 (HSS prepays the limit, refunds the rest) + (ticks to END + 3) x
    (HSS_RESCHEDULE + the honest checkpoint x r_max) x price x 1.5."""
    ticks = ticks_to_end(end, now, interval)
    prepay = math.ceil(limit * price_tb * 1.2)
    runs = math.ceil((ticks + 3) * (HSS_RESCHEDULE + honest_scaled) * price_tb * 1.5)
    return prepay + runs, {'ticks_to_end': ticks, 'spare_ticks': 3, 'prepay_tinybar': prepay, 'runs_tinybar': runs,
                           'per_tick_gas': HSS_RESCHEDULE + honest_scaled}


def send_limit(kind, fork_est, glimit, live=True):
    """gfd1-3/gfd2-1: creates on the HSS path 1.5 x fork gas (>= 2M); the checkpoint GAS_LIMIT - HSS_RESCHEDULE; tick
    GAS_LIMIT live (on the fork, where 0x16b is a stub, GAS_LIMIT - HSS_RESCHEDULE); every other call 1.5 x the fork's
    eth_estimateGas (>= the chain floor)."""
    if kind == 'checkpoint':
        return glimit - HSS_RESCHEDULE
    if kind == 'tick':
        return glimit if live else glimit - HSS_RESCHEDULE
    if kind == 'create':
        return max(math.ceil(fork_est * MARGIN), HSS_PATH_FLOOR)
    return max(math.ceil(fork_est * MARGIN), GAS_FLOOR)


def tinybar_to_weibar(tb):
    return tb * 10 ** 10


def hbar_to_tinybar(h):
    return int(h) * 10 ** 8


def tb_hbar(tb):
    return tb / 10 ** 8


def adopt_outsider_tick(current_seq, next_check, now, scheduled_logs):
    """gfd1-4: a first tick already done by someone else is adopted only when it really started the loop."""
    return current_seq >= 1 and next_check > now and scheduled_logs > 0


def confirm_ok(live_exec, predicted):
    """gfd2-3: stage 6's live execution against the plan's prediction (fork x r_max)."""
    return live_exec / predicted <= CONFIRM_TOLERANCE


def mask(code_hex, refs):
    """F-021(a): the runtime with every immutable range zeroed (refs: the build's immutableReferences)."""
    b = bytearray.fromhex(code_hex[2:] if code_hex.startswith('0x') else code_hex)
    for ranges in refs.values():
        for r in ranges:
            b[r['start']:r['start'] + r['length']] = bytes(r['length'])
    return b.hex()


TERMS_FIELDS = (('owner', 0), ('heartbeat', 2), ('wallet', 3), ('maxDrawdownBps', 5), ('minTradeInterval', 6),
                ('maxNotionalUsd', 7), ('version', 8), ('requestHash', 9), ('policyHash', 10))


def terms_problems(t, want):
    """gfx1-3: the stored Terms compared field by field, by position (never a substring of the printed tuple)."""
    if len(t) != 11:
        return [f'terms has {len(t)} fields, not 11']
    return [f'terms.{k} = {t[i]} != {want[k]}' for k, i in TERMS_FIELDS if not same(t[i], want[k])]


def clock_balance_ok(balance_tb, budget_tb, fees_tb):
    """gfx1-3: the clock holds its budget less the clock fees recorded so far (verify-clock)."""
    return balance_tb >= budget_tb - sum(fees_tb)


def code_unchanged(base, head, cwd=ROOT):
    """gfx1-2: HEAD may differ from the plan's commit only outside the code the deploy built."""
    r = subprocess.run(['git', 'diff', '--quiet', base, head, '--', 'src', 'lib', 'foundry.toml', 'script/deploy'],
                       cwd=cwd, capture_output=True, text=True)
    if r.returncode not in (0, 1):
        wt.refuse(f'git diff {base[:12]} {head[:12]} failed: {r.stderr.strip()[:200]}')
    return r.returncode == 0


def fund_at_predicted(sends, predicted, live=None, require_live=False):
    """gfx1-6: the fork replay's created address (and the live receipt's, when given) equals the predicted one. A plan
    made before forkContractAddress was stored falls back to the replay's own comparison (forkProblems). At verify
    (require_live) a missing live receipt address is a failure, never a vacuous pass (gfx2-2, F-032(a))."""
    s = next(x for x in sends if x['purpose'] == 'GF fund create')
    fork = s.get('forkContractAddress')
    fork_ok = same(fork, predicted) if fork is not None else \
        bool(s.get('forkOk')) and not any(str(x).startswith('created') for x in s.get('forkProblems', ['missing']))
    ok = fork_ok and (same(live, predicted) if live is not None else not require_live)
    return ok, {'fork': fork or ('== predicted (replay comparison)' if fork_ok else 'differs'), 'live': live}


RECORD_KEYS = {'assertions': (), 'formula': ('honest_fork', 'honest_x_r_max', 'HSS_RESCHEDULE', 'expression', 'GAS_LIMIT'),
               'sepoliaRatio': ('live_execution', 'live_method', 'fork_execution', 'fork_estimate',
                                'fork_empty_estimate', 'fork_method', 'ratio'),
               'clockBudget': ('tinybar', 'derivation', 'per_tick_gas', 'ticks_to_end'),
               'inventory': ('answer', 'tinybar', 'tusd', 'rule', 'live'), 'cells': ('control', 'real'),
               'sizes': ('fundCreationSize', 'fundCreationSizeLive', 'runtimes'), 'inputs': ('gasPriceTinybar', 'feedAnswer')}


def deploy_record(p, live):
    """gfx1-1: the committed record = the plan's evidence (assertions, formula terms, the Sepolia ratio with its method
    and baselines, the clock-budget derivation, the inventory with its feed answer, the cell results, the sizes, the
    inputs) + the live reads (live: block, addresses, txs, clock, inventory counters, fund creation size, ...)."""
    sim = p['simulation']
    return {**{k: v for k, v in live.items() if k not in ('inventory', 'fundCreationSize')},
            'caps': p['caps'], 'G_MIN': p['formula']['G_MIN'], 'GAS_LIMIT': p['formula']['GAS_LIMIT'],
            'r_max': p['r_max'], 'r_max_raw': p.get('r_max_raw'), 'ratios': p['ratios'],
            'calibration': p['calibration'], 'calibTarget': p['calibTarget'], 'planCommit': p['commit'],
            'forkBlock': p.get('forkBlock'), 'assertions': p['assertions'], 'formula': p['formula'],
            'sepoliaRatio': p['sepoliaRatio'], 'clockBudget': p['clockBudget'],
            'inventory': {**p['inventory'], 'live': live.get('inventory')}, 'cells': p['cells'],
            'sizes': {'fundCreationSize': sim.get('fundCreationSize'), 'fundCreationSizeLive': live.get('fundCreationSize'),
                      'runtimes': p.get('runtimes')},
            'inputs': p['inputs'], 'fundCreationSize': live.get('fundCreationSize')}


def record_problems(rec):
    """gfx1-1's standing check: every evidence key and sub-key present, every assertion present and passing."""
    bad = []
    for k, subs in RECORD_KEYS.items():
        if not rec.get(k):
            bad.append(f'record lacks {k}')
            continue
        bad += [f'record lacks {k}.{s}' for s in subs if rec[k].get(s) is None]
    if rec.get('assertions'):
        bad += [f'assertion fails: {k}' for k, v in rec['assertions'].items() if v.get('pass') is not True]
    res = ((rec.get('cells') or {}).get('real') or {}).get('results') or {}
    if rec.get('cells') and (not res or any(v.get('logs') is None for v in res.values())):
        bad.append("record lacks the real cells' results with their logs")
    return bad


def clock_runs(txs, cid):
    """gfx1-5 / gfd1-5 / gfx2-1: scheduled CONTRACTCALLs PAID by the clock. A scheduled execution's transaction_id
    carries the schedule creator's (relay operator's) prefix, never the clock's (audits/g0/hedera.json HSS-TXID), so the
    payer is read from `transfers`: an entry debiting the clock exactly the charged fee."""
    def paid_by_clock(t):
        fee = t.get('charged_tx_fee')
        return fee is not None and any(x.get('account') == cid and x.get('amount') == -fee
                                       for x in t.get('transfers') or [])
    return [t for t in txs if t.get('scheduled') and t.get('name') == 'CONTRACTCALL' and paid_by_clock(t)]


def per_tick_tinybar(per_tick_gas, price_tb):
    """The budget's per-tick assumption (gfd1-2): (HSS_RESCHEDULE + honest x r_max) x price x 1.5."""
    return math.ceil(per_tick_gas * price_tb * 1.5)


def clock_fee_problems(fees, per_tick_tb):
    return [f'a clock run charged {f} tinybar > the per-tick assumption {per_tick_tb}' for f in fees if f > per_tick_tb]


def logged(log, tag):
    """The value printed as `tag value` (console2.log) on one line."""
    m = re.search(rf'^\s*{re.escape(tag)} (\S+)\s*$', log, re.M)
    if not m:
        wt.refuse(f'the forge log has no {tag}')
    return m.group(1)


def cell_logs(text):
    """forge test -vv output -> {test name: {'pass': bool, 'logs': {key: int}}}."""
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r'^\[(PASS|FAIL)[^\]]*\] (\w+)\(', line)
        if m:
            cur = m.group(2)
            out[cur] = {'pass': m.group(1) == 'PASS', 'logs': {}}
            continue
        m = re.match(r'^\s+(.+?): (\d+)\s*$', line)
        if cur and m:
            out[cur]['logs'][m.group(1)] = int(m.group(2))
        if line.startswith('Suite result') or line.startswith('Ran '):
            cur = None
    return out


def unix(iso):
    return int(dt.datetime.strptime(iso, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc).timestamp())


# ------------------------------------------------------------------ state, record, one send per purpose

def load(n):
    p = STATE / f'{n}.json'
    return json.loads(p.read_text()) if p.exists() else {}


def save(n, d):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / f'{n}.json').write_text(json.dumps(d, indent=1) + '\n')


def same(a, b):
    return str(a).lower() == str(b).lower()


def open_entry(r):
    return r.get('status') != 'FAILED' and not r.get('resolved')


def prior(purpose, tries=10):
    """registry_live.prior on 296: the receipt of this purpose's landed send, None if none or it reverted; a send
    error or a pending entry without a receipt refuses (the operator settles it: registry_live.py resolve)."""
    rows = [r for r in json.loads(wt.RUNS.read_text()) if r.get('purpose') == purpose and r.get('chain') == CHAIN
            and open_entry(r)]
    if not rows:
        return None
    if len(rows) > 1:
        wt.refuse(f'{len(rows)} entries for "{purpose}" in audits/runs.json: the operator decides')
    r = rows[0]
    if str(r.get('tx', '')).startswith('unknown:'):
        wt.refuse(f'"{purpose}" has a send error recorded ({r["tx"]}): run `registry_live.py resolve {r["tx"]} '
                  '[<hash>]` first')
    rc = wt.receipt(CHAIN, r['tx'], tries=tries)
    if rc is None:
        wt.refuse(f'"{purpose}" ({r["tx"]}) has no receipt yet: wait, then run again')
    ok = int(rc['status'], 16) == 1
    if r.get('status') == 'pending':
        wt.record_update(r['tx'], status='ok' if ok else 'FAILED', block=int(rc['blockNumber'], 16),
                         gasUsed=int(rc['gasUsed'], 16), settledBy='script/ops/gf_live.py')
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


def failed_entries(purpose):
    return [r for r in json.loads(wt.RUNS.read_text()) if r.get('purpose') == purpose and r.get('status') == 'FAILED']


def refuse_failed_creates(sends):
    """gfx1-4 (design: no automatic #2): after a FAILED create of any contract, nothing is sent; the operator re-plans."""
    bad = [s['purpose'] for s in sends if s['kind'] == 'create' and failed_entries(s['purpose'])]
    if bad:
        wt.refuse(f'a create FAILED ({", ".join(bad)}): no automatic redo; the operator re-plans (the orphaned '
                  'contracts are listed in the record)')


def recorded(purpose):
    """This purpose's open runs.json row on 296 (its flags, e.g. adoptedOutsider), None if none."""
    rows = [r for r in json.loads(wt.RUNS.read_text()) if r.get('purpose') == purpose and r.get('chain') == CHAIN
            and open_entry(r)]
    return rows[0] if rows else None


def live_tx(key, to, data, limit, purpose, value_weibar=0, create=False, extra=None):
    """One live send at an EXPLICIT limit (the plan's; Hashio estimates prove nothing for creates). A call is dry-run
    first (eth_call); recorded pending before the receipt wait, then from the receipt (gasUsed, HBAR charged)."""
    me = wt.address(key)
    val = ['--value', str(value_weibar)] if value_weibar else []
    if not create:
        try:
            wt.run(['cast', 'call', '--from', me, *val, to, data], chain=CHAIN)
        except RuntimeError as e:
            wt.refuse(f'dry run of "{purpose}" reverts: {e}')
    nonce = int(wt.run(['cast', 'nonce', '--block', 'pending', me], chain=CHAIN))
    target = ['--create', data] if create else [to, data]
    try:
        h = wt.run(['cast', 'send', '--async', *wt.wallet(key), '--nonce', str(nonce), '--gas-limit', str(limit), *val,
                    *target], chain=CHAIN).split()[-1]
    except RuntimeError as e:
        wt.record(CHAIN, purpose, f'unknown:{me.lower()}:nonce{nonce}', status='send-error', signer=key,
                  error=str(e)[:200], **(extra or {}))
        wt.refuse(f'cast send failed for {key} nonce {nonce} (recorded): check it before anything else')
    wt.record(CHAIN, purpose, h, status='pending', signer=key, to=('create' if create else to.lower()), gasLimit=limit,
              valueWeibar=str(value_weibar), **(extra or {}))
    rc = wt.receipt(CHAIN, h)
    if rc is None:
        wt.refuse(f'{h}: no receipt yet (recorded as pending): run again to settle and adopt it')
    ok = int(rc['status'], 16) == 1
    used, price = int(rc['gasUsed'], 16), int(rc.get('effectiveGasPrice', '0x0'), 16)
    wt.record_update(h, status='ok' if ok else 'FAILED', block=int(rc['blockNumber'], 16), gasUsed=used,
                     hbarCharged=used * price / 10 ** 18)
    if not ok:
        wt.refuse(f'{h} ("{purpose}") reverted on chain (recorded as FAILED)')
    rc['tx'] = h
    return rc


# ------------------------------------------------------------------ chain helpers

def curl_json(url):
    r = subprocess.run(['curl', '-s', '-A', 'Mozilla/5.0', '-w', '\n%{http_code}', url], capture_output=True, text=True,
                       timeout=60)
    body, _, code = r.stdout.rpartition('\n')
    return int(code or 0), (json.loads(body) if body.strip().startswith(('{', '[')) else None)


def no_entity(addr):
    """gfd4-1: the testnet mirror knows no account and no contract at `addr`."""
    a, _ = curl_json(f'{MIRROR}/accounts/{addr}')
    c, _ = curl_json(f'{MIRROR}/contracts/{addr}')
    return {'accounts': a, 'contracts': c, 'no_entity': a == 404 and c == 404}


def calib_target_check(sender):
    st = no_entity(CALIB)
    if not st['no_entity']:
        wt.refuse(f'the calibration target {CALIB} is an entity on the mirror ({st}): pick another (gfd4-1)')
    try:
        est = int(wt.run(['cast', 'estimate', '--from', sender, CALIB, '0x'], chain=CHAIN).split()[0])
    except RuntimeError as e:
        wt.refuse(f'a zero-value tx to {CALIB} does not estimate on Hashio: {e}')
    st['hashio_estimate_empty'] = est
    return st


def filed_request():
    """An existing filed Validation request on 296 (topic 3 of the newest ValidationRequest log), for the
    getValidationStatus read-class tx (gfd3-1 'where one exists')."""
    _, d = curl_json(f'{MIRROR}/contracts/{VALIDATION}/results/logs?limit=25&order=desc')
    for lg in (d or {}).get('logs', []):
        t = lg.get('topics') or []
        if len(t) >= 4 and t[0] == VALIDATION_REQUEST_TOPIC:
            try:
                wt.call(CHAIN, VALIDATION, 'getValidationStatus(bytes32)(address,uint256,uint8,bytes32,string,uint256)',
                        t[3])
                return t[3]
            except RuntimeError:
                continue
    wt.refuse('no filed Validation request found on the 296 mirror')


def gas_price_tinybar():
    return int(wt.cast(CHAIN, 'gas-price')) // 10 ** 10


def feed_answer():
    return wt.to_int(wt.call(CHAIN, FEED, 'latestRoundData()(uint80,int256,uint256,uint256,uint80)')[1])


def curators():
    return json.loads((ROOT / 'agents' / 'fleet.json').read_text())['hedera']['curators']


def prereg():
    p = json.loads(wt.PREREG.read_text())
    h = p['warrant_parameters']['hedera']
    return {'END_TIME': unix(p['end_times']['hedera_END_TIME_utc']), 'END_TIME_utc': p['end_times']['hedera_END_TIME_utc'],
            'MAX_PRICE_AGE': h['maxPriceAge_s'], 'CHECK_INTERVAL': h['CHECK_INTERVAL_s'], 'HEARTBEAT': h['HEARTBEAT_s'],
            'maxDrawdownBps': h['maxDrawdownBps'], 'MAX_NOTIONAL': h['maxNotionalUsd'] * 10 ** 6,
            'minTradeInterval': h['minTradeInterval_s'], 'CAP': h['perAgentCapUsd'] * 10 ** 6,
            'spreadBps': h['spreadBps']}


ALLOWED_DIRTY = {' M audits/runs.json'}


def clean_tree():
    r = subprocess.run(['git', 'status', '--porcelain', '--untracked-files=all'], cwd=ROOT, capture_output=True,
                       text=True)
    dirty = [x for x in r.stdout.splitlines() if x not in ALLOWED_DIRTY]
    left = list((ROOT / 'src').rglob('*.mutorig'))
    if r.returncode != 0 or dirty or left:
        wt.refuse('the deploy builds only a clean, committed tree with no mutation leftover: '
                  + ('; '.join(dirty)[:300] or ', '.join(map(str, left))))
    return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True, text=True).stdout.strip()


def topic(sig):
    return wt.run(['cast', 'keccak', sig])


def logs_with(rc, t, addr=None):
    return [lg for lg in rc.get('logs', []) if lg['topics'] and same(lg['topics'][0], t)
            and (addr is None or same(lg['address'], addr))]


# ------------------------------------------------------------------ forks

def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Relay:
    """A localhost JSON-RPC relay, so anvil forks a keyed RPC whose URL never enters a process list."""

    def __init__(self, url):
        target = url

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                req = urllib.request.Request(target, data=body, headers={'Content-Type': 'application/json',
                                                                         'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=120) as r:
                    out = r.read()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        class S(http.server.ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass  # anvil closing its connection at shutdown (a broken pipe) is not an error of the relay
        self.srv = S(('127.0.0.1', 0), H)
        self.url = f'http://127.0.0.1:{self.srv.server_address[1]}'

    def __enter__(self):
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *a):
        self.srv.shutdown()


class Anvil:
    """An anvil fork (auto-impersonating, so fork sends need no key) at `block`."""

    def __init__(self, fork_url, block=None):
        self.port = free_port()
        self.url = f'http://127.0.0.1:{self.port}'
        self.args = ['anvil', '--fork-url', fork_url, '--port', str(self.port), '--auto-impersonate', '--silent',
                     '--gas-limit', '100000000', '--no-storage-caching']
        if block is not None:
            self.args += ['--fork-block-number', str(block)]

    def __enter__(self):
        self.p = subprocess.Popen(self.args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(120):
            try:
                self.cast('block-number')
                return self
            except RuntimeError:
                time.sleep(1)
        self.p.kill()
        wt.refuse('the anvil fork did not start')

    def __exit__(self, *a):
        self.p.terminate()
        try:
            self.p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.p.kill()

    def cast(self, *a):
        r = subprocess.run(['cast', *a], capture_output=True, text=True, env={**os.environ, 'ETH_RPC_URL': self.url},
                           timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f'cast {a[0]} (fork) failed: {(r.stderr or r.stdout).strip()[-400:]}')
        return r.stdout.strip()

    def fund(self, *addrs):
        for a in addrs:
            self.cast('rpc', 'anvil_setBalance', a, hex(10 ** 30))

    def estimate(self, frm, to, data, value=0, create=False):
        val = ['--value', str(value)] if value else []
        tgt = ['--create', data] if create else [to, data]
        return int(self.cast('estimate', '--from', frm, *val, *tgt).split()[0])

    def send(self, frm, to, data, limit, value=0, create=False):
        val = ['--value', str(value)] if value else []
        tgt = ['--create', data] if create else [to, data]
        out = self.cast('send', '--json', '--unlocked', '--from', frm, '--gas-limit', str(limit), *val, *tgt)
        return json.loads(out)


# ------------------------------------------------------------------ stage 1: register (owner's go-ahead)

def calib_txs(ops, id0, rh):
    """gfd3-1: the receipt-calibration and read-class txs OPS sends (and the fork replays), in order."""
    return [('calib empty', CALIB, '0x'), ('calib 100B', CALIB, '0x' + '11' * 100),
            ('read latestRoundData', FEED, wt.run(['cast', 'calldata', 'latestRoundData()'])),
            ('read ownerOf', IDENTITY, wt.run(['cast', 'calldata', 'ownerOf(uint256)', str(id0)])),
            ('read getAgentWallet', IDENTITY, wt.run(['cast', 'calldata', 'getAgentWallet(uint256)', str(id0)])),
            ('read getValidationStatus', VALIDATION, wt.run(['cast', 'calldata', 'getValidationStatus(bytes32)', rh]))]


def agent_id_from(rc, owner):
    ids = [int(lg['topics'][3], 16) for lg in rc['logs'] if same(lg['address'], IDENTITY) and same(lg['topics'][0], TRANSFER)
           and int(lg['topics'][1], 16) == 0 and int(lg['topics'][2], 16) == int(owner, 16)]
    if len(ids) != 1:
        wt.refuse(f"could not read the new agent id from {rc.get('tx', rc.get('transactionHash'))}'s logs")
    return ids[0]


def refuse_if_hedera_agent_runs():
    r = subprocess.run(['pgrep', '-fl', 'agents/.*(heron|plover|wren|HED_)'], capture_output=True, text=True)
    if r.stdout.strip():
        wt.refuse('a Hedera curator/allocator process runs and could send from the same key: stop it first')


def register(go=False):
    wt.load_env()
    refuse_if_hedera_agent_runs()
    ops = wt.address('HED_OPS')
    price = gas_price_tinybar()
    calib = calib_target_check(ops)
    st = load('register')
    reg_data = {c['name']: wt.run(['cast', 'calldata', 'register(string)', f"warrantine:hedera:{c['name']}"])
                for c in curators()}
    est_reg = max(int(wt.run(['cast', 'estimate', '--from', wt.address(c['key']), IDENTITY, reg_data[c['name']]],
                             chain=CHAIN).split()[0]) for c in curators())
    approx = (3 * est_reg + 6 * 40_000) * price * MARGIN / 10 ** 8
    print(f'stage 1: 3 x register (curator keys, Hashio estimate {est_reg:,} gas each) + 6 OPS calibration/read txs; '
          f'about {approx:.2f} HBAR at {price} tinybar/gas (x{MARGIN})')
    print(f'calibration target {CALIB}: mirror /accounts {calib["accounts"]}, /contracts {calib["contracts"]}; '
          f'Hashio zero-value estimate {calib["hashio_estimate_empty"]:,}')
    if not go:
        print('nothing sent: run `gf_live.py register --go` with the owner\'s go-ahead')
        return
    st.setdefault('agents', {})
    for c in curators():
        name, key = c['name'], c['key']
        if st['agents'].get(name, {}).get('agentId') is not None:
            continue
        me = wt.address(key)
        purpose = f'GF {name} register'
        rc = once(purpose, lambda: wt.send(CHAIN, key, IDENTITY, 'register(string)', f'warrantine:hedera:{name}',
                                           purpose=purpose, extra={'agent': name}))
        st['agents'][name] = {'agentId': agent_id_from(rc, me), 'key': key, 'owner': me, 'tx': rc['tx'],
                              'block': int(rc['blockNumber'], 16), 'data': reg_data[name]}
        save('register', st)
    id0 = st['agents'][curators()[0]['name']]['agentId']
    st.setdefault('requestHash', filed_request())
    st['calibTarget'] = {'address': CALIB, **calib}
    save('register', st)
    st.setdefault('calib', {})
    for tag, to, data in calib_txs(ops, id0, st['requestHash']):
        if st['calib'].get(tag):
            continue
        purpose = f'GF {tag}'
        rc = once(purpose, lambda: live_tx('HED_OPS', to, data, 200_000, purpose))
        st['calib'][tag] = {'tx': rc['tx'], 'to': to, 'data': data, 'block': int(rc['blockNumber'], 16),
                            'gasUsed': int(rc['gasUsed'], 16)}
        save('register', st)
    print('stage 1 done: ' + ', '.join(f"{n} agent {a['agentId']}" for n, a in st['agents'].items()))


# ------------------------------------------------------------------ plan

def forge(args, log_name, env_extra, timeout=3000):
    env = {k: v for k, v in os.environ.items() if not k.endswith('_PK')}
    env.update({k: str(v) for k, v in env_extra.items()})
    r = subprocess.run([str(LOCK), *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout)
    log = wt.redact(r.stdout + r.stderr)
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / log_name).write_text(log)
    return r.returncode, log


def forge_script(env_extra, log_name):
    code, log = forge(['forge', 'script', 'script/deploy/DeployGF.s.sol:DeployGF'], log_name, env_extra)
    if code != 0:
        wt.refuse(f'DeployGF failed (see {STATE / log_name}): {log[-800:]}')
    return log


def sepolia_ratio():
    """G_REC's Sepolia factor (design item 12): s2's live validationResponse execution (audits/g1/gas-caps.json, an
    estimate-baseline measurement) against the SAME call estimated on an anvil fork of Sepolia at the file's block, by
    the same estimate recipe (gfd3-2: estimate against estimate). The fork figure is not in the committed file, so it
    is measured here and recorded."""
    caps = json.loads(SEPOLIA_CAPS.read_text())
    live = caps['measured']['validationResponse']['execution']
    url = os.environ.get('ETH_SEPOLIA_RPC_URL')
    if not url:
        wt.refuse('ETH_SEPOLIA_RPC_URL is not set')
    data = wt.run(['cast', 'calldata', 'validationResponse(bytes32,uint8,string,bytes32,string)', G0_REQUEST, '0',
                   'warrantine:quarantine:v1', '0x' + '11' * 32, 'warrant:v1'])
    with Relay(url) as rl, Anvil(rl.url, caps['block']) as a:
        full = a.estimate(G0_VALIDATOR, VALIDATION, data)
        base = a.estimate(G0_VALIDATOR, CALIB, '0x')
    fork = execution(full, base, data)
    return {'live_execution': live, 'live_method': 'eth_estimateGas, baseline the empty-call estimate (s2)',
            'fork_execution': fork, 'fork_estimate': full, 'fork_empty_estimate': base,
            'fork_method': 'anvil eth_estimateGas at Sepolia block %d, baseline the empty-call estimate' % caps['block'],
            'ratio': ratio(live, fork)}


def hashio_exec(sender, to, data, empty):
    est = int(wt.run(['cast', 'estimate', '--from', sender, to, data], chain=CHAIN).split()[0])
    return execution(est, empty, data)


def run_cells(block, caps, tag, match):
    env = {'FORK_BLOCK_296': block, 'GF_EXPECT_OVERRIDE': 'true', 'GF_G_ID': caps['G_ID'], 'GF_G_VAL': caps['G_VAL'],
           'GF_G_FEED': caps['G_FEED'], 'GF_G_REC': caps['G_REC'], 'GF_G_POST': caps['G_POST'],
           'GF_C_FRAME': caps['C_FRAME']}
    code, log = forge(['forge', 'test', '--match-path', 'test/hedera/**/*.sol', '--match-test', match, '-vv',
                       '--threads', '2'], f'cells-{tag}.log', env)
    if re.search(r'504|timed out|failed to set up|error sending request', log, re.I) and code != 0:
        wt.refuse(f'the {tag} cell run hit an RPC failure (see {STATE}/cells-{tag}.log): re-run; never accepted')
    res = cell_logs(log)
    return code, res


def plan(fork_register=False):
    wt.load_env()
    head = clean_tree()
    STATE.mkdir(parents=True, exist_ok=True)
    pre = prereg()
    if pre['spreadBps'] != 100:
        wt.refuse('the pre-registered spread is not the venue constant 100 bps')
    keys = {'OPS': 'HED_OPS', 'ALLOCATOR': 'HED_ALLOCATOR'}
    addr = {k: wt.address(v) for k, v in keys.items()}
    curs = curators()
    for c in curs:
        addr[c['name']] = wt.address(c['key'])
    price = gas_price_tinybar()
    answer = feed_answer()
    now = int(time.time())
    calib = calib_target_check(addr['OPS'])
    reg = load('register')
    provisional = bool(fork_register)
    if not fork_register and not (reg.get('agents') and len(reg.get('calib', {})) == 6):
        wt.refuse('stage 1 has not run (gf_live.py register --go), or is incomplete: plan --fork-register simulates it')
    if fork_register and reg.get('agents'):
        wt.refuse('stage 1 has run: plan without --fork-register uses its receipts')
    salts = load('salts')
    for c in curs:
        salts.setdefault(c['name'], '0x' + secrets.token_hex(32))
    save('salts', salts)
    block = wt.block_number(CHAIN)
    out = {'commit': head, 'utc': wt.now_utc(), 'provisional': provisional, 'forkBlock': block,
           'mode': 'fork-register (stage 1 simulated on the fork)' if fork_register else 'live stage-1 receipts',
           'inputs': {**pre, 'C_STEP': C_STEP, 'GRACE': GRACE, 'G_POST': G_POST, 'C_FRAME': C_FRAME,
                      'SUPPLY': SUPPLY, 'gasPriceTinybar': price, 'feedAnswer': answer, 'planUnix': now},
           'addresses': addr, 'calibTarget': {'address': CALIB, **calib}}
    sep = sepolia_ratio()
    out['sepoliaRatio'] = sep
    print(f"Sepolia s2 ratio for G_REC: live {sep['live_execution']:,} / fork {sep['fork_execution']:,} = "
          f"{sep['ratio']:.4f}")
    with Anvil(wt.HASHIO, block) as a:
        a.fund(*addr.values())
        # ---- stage 1 on the fork, or the live receipts replayed at their parent blocks
        ratios, fork_reg = measure_ratios(a, addr, curs, reg, fork_register, out)
        ids = [fork_reg[c['name']] for c in curs]
        out['agentIds'] = dict(zip([c['name'] for c in curs], ids))
        rmax, rraw = r_max({cl: {k: v['r'] for k, v in ratios.items() if v['class'] == cl} for cl in ('write', 'read')})
        out['ratios'] = ratios
        out['r_max'] = rmax
        out['r_max_raw'] = rraw
        # ---- caps
        log = forge_script({'GF_FORK_URL': a.url, 'GF_MODE': 'caps'}, 'deploygf-caps.log')
        fork_caps = {k: int(logged(log, f'CAPS_{k}')) for k in ('G_ID', 'G_VAL', 'G_FEED', 'G_REC_FORK')}
        empty = calib['hashio_estimate_empty']
        rh = reg.get('requestHash') or filed_request()
        rid = str(agent_on_296() if fork_register else ids[0])  # an agent that exists LIVE (Hashio)
        live_reads = {
            'ownerOf': hashio_exec(addr['OPS'], IDENTITY, wt.run(['cast', 'calldata', 'ownerOf(uint256)', rid]), empty),
            'getAgentWallet': hashio_exec(addr['OPS'], IDENTITY,
                                          wt.run(['cast', 'calldata', 'getAgentWallet(uint256)', rid]), empty),
            'getValidationStatus': hashio_exec(addr['OPS'], VALIDATION,
                                               wt.run(['cast', 'calldata', 'getValidationStatus(bytes32)', rh]), empty),
            'latestRoundData': hashio_exec(addr['OPS'], FEED, wt.run(['cast', 'calldata', 'latestRoundData()']), empty)}
        caps = {'G_ID': max(fork_caps['G_ID'], 4 * max(live_reads['ownerOf'], live_reads['getAgentWallet'])),
                'G_VAL': max(fork_caps['G_VAL'], 4 * live_reads['getValidationStatus']),
                'G_FEED': max(fork_caps['G_FEED'], 4 * live_reads['latestRoundData']),
                'G_REC': math.ceil(fork_caps['G_REC_FORK'] * sep['ratio']), 'G_POST': G_POST, 'C_FRAME': C_FRAME}
        out['caps'] = {'final': caps, 'fork': fork_caps, 'hashioReadExecutions': live_reads,
                       'method': 'read caps: max(4x fork cold cost (_measureCaps), 4x the live Hashio execution '
                                 '(estimate - empty-call estimate to the no-entity target - calldata)); G_REC = '
                                 '4x the fork first validationResponse x the Sepolia s2 ratio'}
        gmin = g_min(C_STEP, caps['G_ID'], caps['G_FEED'], caps['G_REC'], G_POST)
        # ---- cells: the perturbed positive control first, then the real caps
        ctrl_caps = {k: v + 1_111 for k, v in caps.items()}
        code_c, ctrl = run_cells(block, ctrl_caps, 'control', OVERRIDE_CELLS)
        code_r, cells = run_cells(block, caps, 'real', CELLS)
        out['cells'] = {'control': {'caps': ctrl_caps, 'exit': code_c, 'results': ctrl},
                        'real': {'exit': code_r, 'results': cells}}
        honest = cells.get('test_GF_scheduled_gas_limit_is_below_15M', {}).get('logs', {}) \
            .get('steps 0, 1, 6 and 7 as one whole honest 3-book checkpoint')
        worst = cells.get('test_GF_C_STEP_covers_twice_the_measured_worst_step', {}).get('logs', {}) \
            .get('worst one-book checkpoint gas (an upper bound of step(i))')
        xcons = cells.get('test_TQ_C_FRAME_covers_twice_the_measured_frame', {}).get('logs', {}).get('X conservative')
        cell_limit = cells.get('test_GF_scheduled_gas_limit_is_below_15M', {}).get('logs', {}).get('scheduled gas limit')
        cell_gmin = cells.get('test_GF_env_override_of_G_REC_reaches_G_MIN', {}).get('logs', {}).get('G_MIN')
        if None in (honest, worst, xcons, cell_limit, cell_gmin):
            wt.refuse(f'a cell did not log its measurement (see {STATE}/cells-real.log)')
        honest_s = scale(honest, rmax)
        glimit = gas_limit(honest_s, caps['G_FEED'], gmin)
        budget, bud = clock_budget(glimit, honest_s, price, pre['END_TIME'], now, pre['CHECK_INTERVAL'])
        h = inventory_hbar(pre['CAP'], answer)
        out['formula'] = {'G_MIN': gmin, 'honest_fork': honest, 'honest_x_r_max': honest_s, 'GAS_LIMIT': glimit,
                          'cell_limit_r1': cell_limit, 'python_limit_r1': gas_limit(honest, caps['G_FEED'], gmin),
                          'expression': '(HSS_RESCHEDULE + (honest x r_max + G_FEED*64/63 + 3*G_MIN)*64/63)*13/10',
                          'HSS_RESCHEDULE': HSS_RESCHEDULE}
        out['clockBudget'] = {'tinybar': budget, 'hbar': tb_hbar(budget), **bud, 'unrecoverable': True,
                              'derivation': 'GAS_LIMIT x price x 1.2 + (ticks to END_TIME + 3) x (HSS_RESCHEDULE + '
                                            'honest x r_max) x price x 1.5 (gfd1-2); FundClock has no withdraw path'}
        out['inventory'] = {'hbar': h, 'tinybar': hbar_to_tinybar(h), 'weibar': str(hbar_to_tinybar(h) * 10 ** 10),
                            'tusd': T_STOCK, 'answer': answer, 'rule': 'H = ceil(3 CAP / (0.5 P)), tUSD 1,000 '
                            '(§14 row 40); recoverable by OPS after END_TIME (OracleSwap.withdraw)',
                            'spec_3_6_old': '900 HBAR + 30 tUSD (replaced by §14 row 40)'}
        # ---- the whole sequence in forge on the fork (every immutable checked), then replayed send by send
        env = {'GF_FORK_URL': a.url, 'GF_MODE': 'deploy', 'GF_OPS': addr['OPS'], 'GF_ALLOCATOR': addr['ALLOCATOR'],
               'GF_G_ID': caps['G_ID'], 'GF_G_VAL': caps['G_VAL'], 'GF_G_FEED': caps['G_FEED'], 'GF_G_REC': caps['G_REC'],
               'GF_G_POST': G_POST, 'GF_C_FRAME': C_FRAME, 'GF_C_STEP': C_STEP, 'GF_END_TIME': pre['END_TIME'],
               'GF_MAX_PRICE_AGE': pre['MAX_PRICE_AGE'], 'GF_CHECK_INTERVAL': pre['CHECK_INTERVAL'],
               'GF_MAX_NOTIONAL': pre['MAX_NOTIONAL'], 'GF_CAP': pre['CAP'], 'GF_GAS_LIMIT': glimit, 'GF_GRACE': GRACE,
               'GF_BUDGET': budget, 'GF_H_TINYBAR': hbar_to_tinybar(h), 'GF_T': T_STOCK, 'GF_SUPPLY': SUPPLY,
               'GF_MAX_DRAWDOWN_BPS': pre['maxDrawdownBps'], 'GF_HEARTBEAT': pre['HEARTBEAT'],
               'GF_MIN_TRADE_INTERVAL': pre['minTradeInterval']}
        for i, c in enumerate(curs):
            env.update({f'GF_CURATOR{i}': addr[c['name']], f'GF_AGENT_ID{i}': ids[i], f'GF_SALT{i}': salts[c['name']]})
        dlog = forge_script(env, 'deploygf-deploy.log')
        if logged(dlog, 'PLAN_OK') != '1':
            wt.refuse('DeployGF did not finish')
        sim = {'G_MIN': int(logged(dlog, 'PLAN_G_MIN')), 'opsNonce': int(logged(dlog, 'PLAN_OPS_NONCE')),
               'fundCreationSize': int(logged(dlog, 'PLAN_FUND_CREATION_SIZE')), 'warrant': logged(dlog, 'PLAN_WARRANT'),
               'tickScheduled': int(logged(dlog, 'PLAN_TICK_SCHEDULED'))}
        for t in ('TUSD', 'VENUE', 'FUND', 'CLOCK'):
            sim[f'addr_{t}'] = logged(dlog, f'PLAN_ADDR_{t}')
            sim[f'runtime_{t}'] = int(logged(dlog, f'PLAN_RUNTIME_{t}'))
        out['simulation'] = sim
        sends = plan_sends(dlog, addr, curs, sim, budget, h)
        replay(a, sends, glimit, sim, out)
        out['sends'] = sends
        out['runtimes'] = {t: sim[f'runtime_{t}'] for t in ('TUSD', 'VENUE', 'FUND', 'CLOCK')}
        out['runtimes']['WARRANT'] = int(a.cast('codesize', sim['warrant']))
    assertions(out, caps, gmin, honest, worst, xcons, cell_limit, cell_gmin, ctrl, cells, code_c, code_r)
    costs(out, price)
    save('plan', out)
    report(out)
    if not all(x['pass'] for x in out['assertions'].values()):
        wt.refuse('a plan assertion fails (above): nothing past stage 1 may be sent; the owner rules')


def agent_on_296():
    """A registered agent id on 296 for the Hashio cap cross-check before stage 1 (the newest filed request's agent)."""
    rh = filed_request()
    return wt.to_int(wt.call(CHAIN, VALIDATION, 'getValidationStatus(bytes32)(address,uint256,uint8,bytes32,string,uint256)', rh)[1])


def measure_ratios(a, addr, curs, reg, fork_register, out):
    """gfd3-1/gfd3-2: r per tx = live execution / fork execution, each = receipt gasUsed - that chain's empty-tx
    receipt - the calldata difference. The two codeless txs must match exactly. Returns (ratios, agent ids)."""
    ratios, ids = {}, {}
    if fork_register:
        for c in curs:
            data = wt.run(['cast', 'calldata', 'register(string)', f"warrantine:hedera:{c['name']}"])
            rc = a.send(addr[c['name']], IDENTITY, data, 1_000_000)
            ids[c['name']] = agent_id_from(rc, addr[c['name']])
            ratios[f"register {c['name']}"] = {'fork_gasUsed': int(rc['gasUsed'], 16), 'data': data}
        rh = filed_request()
        fork = {}
        for tag, to, data in calib_txs(addr['OPS'], ids[curs[0]['name']], rh):
            rc = a.send(addr['OPS'], to, data, 200_000)
            if int(rc['status'], 16) != 1:
                wt.refuse(f'the fork {tag} tx reverted')
            fork[tag] = {'fork_gasUsed': int(rc['gasUsed'], 16), 'data': data}
        empty = fork['calib empty']['fork_gasUsed']
        res = {}
        for k, v in list(ratios.items()) + [(k, v) for k, v in fork.items() if k.startswith('read')]:
            fe = execution(v['fork_gasUsed'], empty, v['data'])
            res[k] = {'r': 1.0, 'provisional': True, 'fork_execution': fe, 'live_execution': None,
                      'class': 'write' if k.startswith('register') else 'read',
                      'live_method': None, 'fork_method': 'anvil receipt gasUsed, baseline the fork empty-tx receipt',
                      'note': 'fork-only stand-in: stage 1 not sent, so no live receipt exists (r = 1 until plan '
                              'reruns on the live receipts)'}
        out['calibration'] = {'provisional': True, 'fork_empty': empty, 'fork_100B': fork['calib 100B']['fork_gasUsed'],
                              'live_empty': None, 'live_100B': None, 'exact': None}
        return {k: v for k, v in res.items()}, ids
    # the live receipts, each replayed on a fork at its parent block
    rows = [(f"register {n}", v['tx'], v['data']) for n, v in reg['agents'].items()] + \
           [(k, v['tx'], v['data']) for k, v in reg['calib'].items()]
    live, fork = {}, {}
    for tag, h, data in rows:
        rc = wt.receipt(CHAIN, h, tries=3)
        tx = json.loads(wt.cast(CHAIN, 'tx', '--json', h))
        if rc is None or int(rc['status'], 16) != 1:
            wt.refuse(f'stage-1 tx {tag} ({h}) has no successful receipt')
        if not same(tx['input'], data):
            wt.refuse(f'stage-1 tx {tag}: its input differs from the recorded calldata')
        live[tag] = {'gasUsed': int(rc['gasUsed'], 16), 'block': int(rc['blockNumber'], 16), 'from': tx['from'],
                     'to': tx['to'], 'gas': int(tx['gas'], 16), 'data': data, 'tx': h}
    for tag, v in live.items():
        with Anvil(wt.HASHIO, v['block'] - 1) as fa:
            fa.fund(v['from'])
            rc = fa.send(v['from'], v['to'], v['data'], v['gas'])
            fork[tag] = int(rc['gasUsed'], 16)
    le, fe = live['calib empty']['gasUsed'], fork['calib empty']
    l100, f100 = live['calib 100B']['gasUsed'], fork['calib 100B']
    exact = le == fe and l100 == f100
    out['calibration'] = {'provisional': False, 'live_empty': le, 'fork_empty': fe, 'live_100B': l100,
                          'fork_100B': f100, 'exact': exact, 'target': CALIB}
    if not exact:
        wt.refuse(f'the codeless calibration txs differ live vs fork (empty {le} vs {fe}, 100B {l100} vs {f100}): no r '
                  'is accepted; the owner rules (gfd3-1/gfd4-1)')
    ratios = {}
    for tag, v in live.items():
        if tag.startswith('calib'):
            continue
        lx, fx = execution(v['gasUsed'], le, v['data']), execution(fork[tag], fe, v['data'])
        ratios[tag] = {'r': ratio(lx, fx), 'provisional': False, 'live_execution': lx, 'fork_execution': fx,
                       'class': 'write' if tag.startswith('register') else 'read',
                       'live_method': 'receipt gasUsed, baseline the live empty-tx receipt',
                       'fork_method': 'anvil replay at the parent block, receipt gasUsed, baseline the fork empty-tx '
                                      'receipt', 'tx': v['tx']}
    ids = {n: v['agentId'] for n, v in reg['agents'].items()}
    # the main fork (pinned after stage 1) holds the agents already
    return ratios, ids


def plan_sends(dlog, addr, curs, sim, budget, h):
    """Stages 2-9 in order: purpose, payer, target, calldata, value (tinybar), limit kind."""
    s = [('GF tUSD create', 'HED_OPS', None, logged(dlog, 'PLAN_INIT_TUSD'), 0, 'create'),
         ('GF venue create', 'HED_OPS', None, logged(dlog, 'PLAN_INIT_VENUE'), 0, 'create'),
         ('GF fund create', 'HED_OPS', None, logged(dlog, 'PLAN_INIT_FUND'), 0, 'create')]
    for i, c in enumerate(curs):
        s += [(f"GF {c['name']} validationRequest", c['key'], VALIDATION, logged(dlog, f'PLAN_CALL_REQ_{i}'), 0, 'call'),
              (f"GF {c['name']} bind", c['key'], sim['warrant'], logged(dlog, f'PLAN_CALL_BIND_{i}'), 0, 'call'),
              (f"GF {c['name']} openBook", c['key'], sim['addr_FUND'], logged(dlog, f'PLAN_CALL_OPEN_{i}'), 0, 'call')]
    s += [('GF checkpoint (gff1-3 confirmation)', 'HED_OPS', sim['addr_FUND'], logged(dlog, 'PLAN_CALL_CHECKPOINT'), 0,
           'checkpoint'),
          ('GF FundClock create', 'HED_OPS', None, logged(dlog, 'PLAN_INIT_CLOCK'), 0, 'create'),
          ('GF clock budget', 'HED_OPS', sim['addr_CLOCK'], '0x', budget, 'call'),
          ('GF clock first tick', 'HED_OPS', sim['addr_CLOCK'], logged(dlog, 'PLAN_CALL_TICK'), 0, 'tick'),
          ('GF tUSD approve venue', 'HED_OPS', sim['addr_TUSD'], logged(dlog, 'PLAN_CALL_APPROVE'), 0, 'call'),
          ('GF venue stock', 'HED_OPS', sim['addr_VENUE'], logged(dlog, 'PLAN_CALL_STOCK'), hbar_to_tinybar(h), 'call')]
    rhs = {c['name']: logged(dlog, f'PLAN_RH_{i}') for i, c in enumerate(curs)}
    return [{'purpose': p, 'key': k, 'to': to, 'data': d, 'valueTinybar': v, 'kind': kind,
             **({'requestHash': rhs[p.split()[1]]} if p.endswith('validationRequest') else {})}
            for p, k, to, d, v, kind in s]


def replay(a, sends, glimit, sim, out):
    """Every send on the fork, in order, at exactly its explicit limit: success, the predicted address for each
    create, no StepFailed (checkpoint), no CheckpointFailed (tick), no GasGuard (a revert)."""
    t_step, t_cpf = topic('StepFailed(uint256,bytes)'), topic('CheckpointFailed(uint256)')
    addrs = {'GF tUSD create': sim['addr_TUSD'], 'GF venue create': sim['addr_VENUE'],
             'GF fund create': sim['addr_FUND'], 'GF FundClock create': sim['addr_CLOCK']}
    keyaddr = out['addresses']
    names = {c['key']: c['name'] for c in curators()}
    hss = json.loads((ROOT / 'out' / 'HssMock.sol' / 'HssMock.json').read_text())['deployedBytecode']['object']
    for s in sends:
        if s['kind'] == 'tick':  # the fork's 0x16b stub burns the forwarded gas: the test HSS model stands in
            a.cast('rpc', 'anvil_setCode', '0x' + '0' * 37 + '16b', hss)
        frm = keyaddr['OPS'] if s['key'] == 'HED_OPS' else keyaddr[names[s['key']]]
        create = s['kind'] == 'create'
        est = None
        if s['kind'] in ('create', 'call'):
            est = a.estimate(frm, s['to'], s['data'], s['valueTinybar'], create)
        s['forkEstimate'] = est
        s['limit'] = send_limit(s['kind'], est, glimit, live=True)
        fork_limit = send_limit(s['kind'], est, glimit, live=False)
        rc = a.send(frm, s['to'], s['data'], fork_limit, s['valueTinybar'], create)
        s['forkGasUsed'] = int(rc['gasUsed'], 16)
        s['forkLimit'] = fork_limit
        s['forkOk'] = int(rc['status'], 16) == 1
        bad = []
        if not s['forkOk']:
            bad.append('reverted (GasGuard or another error) at its limit')
        if create:
            s['forkContractAddress'] = rc.get('contractAddress')
        if create and not same(rc.get('contractAddress'), addrs[s['purpose']]):
            bad.append(f"created {rc.get('contractAddress')} != predicted {addrs[s['purpose']]}")
        if s['kind'] == 'checkpoint' and logs_with(rc, t_step):
            bad.append('StepFailed')
        if s['kind'] == 'tick' and logs_with(rc, t_cpf):
            bad.append('CheckpointFailed')
        s['forkProblems'] = bad
        if create:
            s['creationSize'] = (len(s['data']) - 2) // 2
        print(f"  fork {s['purpose']:<40} limit {fork_limit:>10,}  gas {s['forkGasUsed']:>10,}  "
              f"{'ok' if not bad else 'FAIL: ' + '; '.join(bad)}")


def assertions(out, caps, gmin, honest, worst, xcons, cell_limit, cell_gmin, ctrl, cells, code_c, code_r):
    r = out['r_max']
    f = out['formula']
    A = {}

    def add(name, value, bound, ok, note=''):
        A[name] = {'value': value, 'bound': bound, 'pass': bool(ok), **({'note': note} if note else {})}
    worst_all = max(WORST_STEP, worst)
    add('C_STEP >= 2 x worst step x r_max', C_STEP, 2 * worst_all * r, C_STEP >= 2 * worst_all * r,
        f'worst step max(325,319 s8, {worst:,} re-run)')
    add('C_FRAME >= 2 x X conservative x r_max', C_FRAME, 2 * xcons * r, C_FRAME >= 2 * xcons * r)
    add('GAS_LIMIT < 15,000,000', f['GAS_LIMIT'], TX_MAX, f['GAS_LIMIT'] < TX_MAX)
    add('python formula == the 15M cell (r = 1)', f['python_limit_r1'], cell_limit, f['python_limit_r1'] == cell_limit)
    add('G_MIN: python == DeployGF == override cell', gmin, [out['simulation']['G_MIN'], cell_gmin],
        gmin == out['simulation']['G_MIN'] == cell_gmin)
    add('fund creation <= 30,000 B', out['simulation']['fundCreationSize'], CREATE_MAX,
        out['simulation']['fundCreationSize'] <= CREATE_MAX)
    add('every runtime <= 22,000 B', out['runtimes'], RUNTIME_MAX, all(v <= RUNTIME_MAX for v in out['runtimes'].values()))
    cal = out['calibration']
    add('calibration: codeless txs equal live vs fork exactly', cal, 'exact',
        cal['exact'] if not cal['provisional'] else True,
        'PROVISIONAL: no live receipts yet (fork-register)' if cal['provisional'] else '')
    add('send margin 1.5 >= r_max', MARGIN, r, MARGIN >= r)
    ce = out['caps']['hashioReadExecutions']
    add('G_ID >= 4 x live Hashio read', caps['G_ID'], 4 * max(ce['ownerOf'], ce['getAgentWallet']),
        caps['G_ID'] >= 4 * max(ce['ownerOf'], ce['getAgentWallet']))
    add('G_VAL >= 4 x live Hashio read', caps['G_VAL'], 4 * ce['getValidationStatus'],
        caps['G_VAL'] >= 4 * ce['getValidationStatus'])
    add('G_FEED >= 4 x live Hashio read', caps['G_FEED'], 4 * ce['latestRoundData'],
        caps['G_FEED'] >= 4 * ce['latestRoundData'])
    vr = out['caps']['fork']['G_REC_FORK'] // 4
    add('G_REC >= 4 x fork validationResponse x r_max', caps['G_REC'], 4 * vr * r, caps['G_REC'] >= 4 * vr * r)
    ctrl_ok = code_c == 0 and all(x['pass'] for x in ctrl.values()) and len(ctrl) == 2
    add('positive control: perturbed overrides reach the fund (2 cells)', {k: v['pass'] for k, v in ctrl.items()},
        'all pass', ctrl_ok)
    real_ok = code_r == 0 and all(x['pass'] for x in cells.values()) and len(cells) == 5
    add('GF cells with the real caps (C_STEP, 15M incl. burning callees/G_POST, C_FRAME incl. floor regime, overrides)',
        {k: v['pass'] for k, v in cells.items()}, 'all 5 pass', real_ok)
    probs = {s['purpose']: s['forkProblems'] for s in out['sends'] if s['forkProblems']}
    add('every send replayed at its limit: no GasGuard / StepFailed / CheckpointFailed', probs or 'none', 'none',
        not probs)
    ok, where = fund_at_predicted(out['sends'], out['simulation']['addr_FUND'])
    add('fund at the predicted address (OPS nonce n+2)', where, out['simulation']['addr_FUND'], ok,
        'the fork replay\'s created address (DeployGF also requires it)')
    out['assertions'] = A


def costs(out, price):
    rows, payer = [], {}
    for s in out['sends']:
        hb = s['forkGasUsed'] * price * MARGIN / 10 ** 8
        rows.append({'purpose': s['purpose'], 'payer': s['key'], 'limit': s['limit'], 'forkGas': s['forkGasUsed'],
                     'gasHbar': hb})
        payer[s['key']] = payer.get(s['key'], 0) + hb
    clock, inv = out['clockBudget']['hbar'], out['inventory']['hbar']
    payer['HED_OPS'] = payer.get('HED_OPS', 0) + clock + inv
    total = sum(payer.values())
    out['costTable'] = {'rows': rows, 'clockBudgetHbar': clock, 'inventoryHbar': inv, 'byPayer': payer,
                        'totalHbar': total, 'opsHbar': payer['HED_OPS'],
                        'basis': f'fork gasUsed x live {price} tinybar/gas x {MARGIN}; values at face'}


def report(out):
    ct = out['costTable']
    print()
    if out['provisional']:
        print('*** PROVISIONAL PLAN (fork-register): r_max is a fork-only stand-in; `send` refuses this plan ***')
    print(f"plan at {out['commit'][:12]}, fork block {out['forkBlock']}, r_max {out['r_max']:.4f} "
          f"(raw {out['r_max_raw']:.4f})")
    print(f"{'send':<42}{'payer':<14}{'limit':>12}{'fork gas':>12}{'HBAR':>10}")
    for r in ct['rows']:
        print(f"{r['purpose']:<42}{r['payer']:<14}{r['limit']:>12,}{r['forkGas']:>12,}{r['gasHbar']:>10.3f}")
    cb = out['clockBudget']
    print(f"{'clock budget (UNRECOVERABLE)':<42}{'HED_OPS':<14}{'':>24}{ct['clockBudgetHbar']:>10.3f}")
    print(f"    = {out['formula']['GAS_LIMIT']:,} x {out['inputs']['gasPriceTinybar']} x 1.2 + ({cb['ticks_to_end']} + 3) "
          f"x {cb['per_tick_gas']:,} x {out['inputs']['gasPriceTinybar']} x 1.5 tinybar")
    print(f"{'venue inventory (recoverable after END_TIME)':<42}{'HED_OPS':<14}{'':>24}{ct['inventoryHbar']:>10.3f}"
          f"   + {out['inventory']['tusd'] / 1e6:,.0f} tUSD")
    for k, v in ct['byPayer'].items():
        print(f'  payer {k}: {v:,.3f} HBAR')
    print(f"TOTAL {ct['totalHbar']:,.3f} HBAR (HED_OPS {ct['opsHbar']:,.3f})")
    print('assertions:')
    for k, v in out['assertions'].items():
        print(f"  [{'PASS' if v['pass'] else 'FAIL'}] {k}: {v['value']} vs {v['bound']}"
              + (f"  ({v['note']})" if v.get('note') else ''))


# ------------------------------------------------------------------ send (stages 2-9)

def balance_hbar(a):
    return int(wt.cast(CHAIN, 'balance', a)) / 10 ** 18


def send(approved):
    wt.load_env()
    refuse_if_hedera_agent_runs()
    head = clean_tree()
    p = load('plan')
    if not p:
        wt.refuse('plan first')
    if p.get('provisional'):
        wt.refuse('the plan is provisional (fork-register): run stage 1 (register --go), then plan, then send')
    if p['commit'] != head:
        wt.refuse(f"the plan was made at {p['commit'][:12]}, HEAD is {head[:12]}: plan again")
    if not all(x['pass'] for x in p['assertions'].values()):
        wt.refuse('the plan has a failing assertion')
    ct = p['costTable']
    if approved is None or approved < ct['totalHbar']:
        wt.refuse(f"--approved-hbar {approved} is below the plan's total {ct['totalHbar']:.3f} HBAR (the owner's number)")
    refuse_failed_creates(p['sends'])
    sends = {s['purpose']: s for s in p['sends']}
    started = prior('GF tUSD create') is not None
    if not started:
        ops_bal = balance_hbar(p['addresses']['OPS'])
        if ops_bal < ct['opsHbar']:
            wt.refuse(f"HED_OPS holds {ops_bal:,.3f} HBAR, the plan needs {ct['opsHbar']:,.3f}: shortfall "
                      f"{ct['opsHbar'] - ops_bal:,.3f} HBAR (fund-ops moves up to {FALLBACK_MAX_HBAR} HBAR from "
                      'HED_FALLBACK, owner-approved)')
        for c in curators():
            need = ct['byPayer'].get(c['key'], 0)
            have = balance_hbar(p['addresses'][c['name']])
            if have < need:
                wt.refuse(f"{c['key']} holds {have:.3f} HBAR, needs {need:.3f}")
        n = int(wt.run(['cast', 'nonce', '--block', 'pending', p['addresses']['OPS']], chain=CHAIN))
        if n != p['simulation']['opsNonce']:
            wt.refuse(f"OPS's nonce is {n}, the plan predicted at {p['simulation']['opsNonce']}: plan again")
    rec = load('deploy')
    rec.update(plan=str(STATE / 'plan.json'), approvedHbar=approved, commit=head)

    def go(purpose, **kw):
        s = sends[purpose]
        create = s['kind'] == 'create'
        if create and failed_entries(purpose):
            refuse_failed_creates(p['sends'])
        rc = once(purpose, lambda: live_tx(s['key'], s['to'], s['data'], s['limit'], purpose,
                                            tinybar_to_weibar(s['valueTinybar']), create, extra={'stage': 'GF deploy'}))
        rec.setdefault('txs', {})[purpose] = {'tx': rc['tx'], 'block': int(rc['blockNumber'], 16),
                                              'gasUsed': int(rc['gasUsed'], 16), **kw}
        save('deploy', rec)
        return rc
    sim = p['simulation']
    # stages 2-4: tUSD, venue, fund (one pair, gfd1-3)
    for purpose, key in (('GF tUSD create', 'addr_TUSD'), ('GF venue create', 'addr_VENUE')):
        rc = go(purpose)
        if not same(rc['contractAddress'], sim[key]):
            wt.refuse(f"{purpose}: created {rc['contractAddress']}, the plan predicted {sim[key]}")
    rc = go('GF fund create')
    if not same(rc['contractAddress'], sim['addr_FUND']):
        wt.refuse(f"the fund landed at {rc['contractAddress']}, not the predicted {sim['addr_FUND']}")
    fund, venue = sim['addr_FUND'], sim['addr_VENUE']
    w = wt.call(CHAIN, fund, 'WARRANT()(address)')[0]
    if not (same(wt.call(CHAIN, venue, 'FUND()(address)')[0], fund) and same(w, sim['warrant'])
            and same(wt.call(CHAIN, w, 'FUND()(address)')[0], fund)):
        wt.refuse('the pairing read back differs (VENUE.FUND, WARRANT, WARRANT.FUND)')
    if wt.to_int(wt.call(CHAIN, fund, 'G_MIN()(uint256)')[0]) != p['formula']['G_MIN']:
        wt.refuse("the deployed fund's G_MIN differs from the plan's")
    # stage 5: binds (a fresh simulation, eth_call on the chain as it is, right before each bind)
    for c in curators():
        go(f"GF {c['name']} validationRequest", requestHash=sends[f"GF {c['name']} validationRequest"]['requestHash'])
        b = sends[f"GF {c['name']} bind"]
        if prior(b['purpose']) is None:
            try:
                wt.run(['cast', 'call', '--from', p['addresses'][c['name']], b['to'], b['data']], chain=CHAIN)
            except RuntimeError as e:
                wt.refuse(f"the fresh simulation of {c['name']}'s bind reverts: {e}")
        go(b['purpose'])
        go(f"GF {c['name']} openBook")
    # stage 6: the honest checkpoint, a recorded confirmation (gfd1-1, gfd2-3)
    rc = go('GF checkpoint (gff1-3 confirmation)')
    if logs_with(rc, topic('StepFailed(uint256,bytes)')):
        wt.refuse('the live checkpoint emitted StepFailed: stop; the owner rules')
    reg = load('register')
    cp = sends['GF checkpoint (gff1-3 confirmation)']
    live_exec = execution(int(rc['gasUsed'], 16), reg['calib']['calib empty']['gasUsed'], cp['data'])
    fork_exec = execution(cp['forkGasUsed'], p['calibration']['fork_empty'], cp['data'])
    pred = fork_exec * p['r_max']
    rec['confirmation'] = {'liveExecution': live_exec, 'forkExecution': fork_exec, 'predicted': pred,
                           'ratio': live_exec / pred, 'tolerance': CONFIRM_TOLERANCE}
    save('deploy', rec)
    if not confirm_ok(live_exec, pred):
        wt.refuse(f'stage 6: live/predicted {live_exec / pred:.3f} > {CONFIRM_TOLERANCE}: stop before the clock; the owner '
                  'rules (gfd2-3)')
    # stage 7: the clock
    rc = go('GF FundClock create')
    clock = sim['addr_CLOCK']
    if not same(rc['contractAddress'], clock):
        wt.refuse(f"FundClock landed at {rc['contractAddress']}, not {clock}")
    # stage 8: its HBAR right after the deploy, then the first tick (an outsider's is adopted, gfd1-4)
    go('GF clock budget')
    seq = wt.to_int(wt.call(CHAIN, clock, 'currentSeq()(uint256)')[0])
    nxt = wt.to_int(wt.call(CHAIN, clock, 'nextCheck()(uint256)')[0])
    sched = topic('Scheduled(uint256,uint256,address)')
    if prior('GF clock first tick') is None and seq >= 1:
        lg = json.loads(wt.cast(CHAIN, 'logs', '--json', '--from-block', str(rec['txs']['GF FundClock create']['block']),
                                '--address', clock, sched) or '[]')
        if not adopt_outsider_tick(seq, nxt, int(time.time()), len(lg)):
            wt.refuse('the clock has currentSeq >= 1 but no live schedule: the operator decides')
        wt.record(CHAIN, 'GF clock first tick', lg[0]['transactionHash'], status='ok', adoptedOutsider=True)
        print(f"adopted an outsider's first tick {lg[0]['transactionHash']}")
    rc = go('GF clock first tick')
    if logs_with(rc, topic('CheckpointFailed(uint256)'), clock):
        wt.refuse('the first tick emitted CheckpointFailed')
    if not logs_with(rc, sched, clock) and not (recorded('GF clock first tick') or {}).get('adoptedOutsider'):
        wt.refuse('the first tick scheduled nothing (ScheduleFailed): the operator decides')
    # stage 9: the inventory, after the pairing is re-read (h-m1)
    if not (same(wt.call(CHAIN, venue, 'FUND()(address)')[0], fund)
            and same(wt.call(CHAIN, fund, 'VENUE()(address)')[0], venue)):
        wt.refuse('the pairing re-read before the inventory differs')
    go('GF tUSD approve venue')
    go('GF venue stock')
    rec['addresses'] = {'tusd': sim['addr_TUSD'], 'venue': venue, 'fund': fund, 'warrant': sim['warrant'],
                        'clock': clock}
    save('deploy', rec)
    verify()


def fund_ops(amount, approved):
    wt.load_env()
    p = load('plan')
    if not p or p.get('provisional'):
        wt.refuse('a non-provisional plan (the measured cost table) comes first')
    if approved is None or approved < p['costTable']['totalHbar']:
        wt.refuse('the owner approves the cost table first (--approved-hbar >= its total)')
    if not 0 < amount <= FALLBACK_MAX_HBAR:
        wt.refuse(f'at most {FALLBACK_MAX_HBAR} HBAR (§14 row 40)')
    ops = wt.address('HED_OPS')
    purpose = 'GF fallback -> ops'
    once(purpose, lambda: live_tx('HED_FALLBACK', ops, '0x', 100_000, purpose, tinybar_to_weibar(hbar_to_tinybar(amount))))


# ------------------------------------------------------------------ verify

def artifact(name):
    d = json.loads((ROOT / 'out' / f'{name}.sol' / f'{name}.json').read_text())
    return d['deployedBytecode']['object'], d['deployedBytecode'].get('immutableReferences') or {}


def verify():
    """Sends nothing; runs `forge build` and writes (see the module docstring)."""
    wt.load_env()
    p, rec = load('plan'), load('deploy')
    if not rec.get('addresses'):
        wt.refuse('nothing deployed yet')
    blk = wt.block_number(CHAIN)
    A, bad = rec['addresses'], []
    head = clean_tree()
    if head != p['commit'] and not code_unchanged(p['commit'], head):
        bad.append(f"HEAD {head[:12]} differs from the plan's commit {p['commit'][:12]} in src, lib, foundry.toml or "
                   'script/deploy')
    b = subprocess.run([str(LOCK), 'forge', 'build'], cwd=ROOT, capture_output=True, text=True)
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / 'verify-build.log').write_text(b.stdout + b.stderr)
    if b.returncode != 0:
        wt.refuse(f'forge build failed (exit {b.returncode}, see {STATE}/verify-build.log): no comparison with stale '
                  'artifacts')
    for name, a in (('TUSD', A['tusd']), ('OracleSwap', A['venue']), ('WarrantFund', A['fund']),
                    ('HederaWarrant', A['warrant']), ('FundClock', A['clock'])):
        code, refs = artifact(name)
        live = wt.cast(CHAIN, 'code', a, block=blk)
        if mask(live, refs) != mask(code, refs):
            bad.append(f'{name}: the live runtime differs from the build (immutables masked)')
    pre = p['inputs']

    def eq(addr, sig, want):
        got = wt.call(CHAIN, addr, sig, block=blk)[0]
        got = wt.to_int(got) if 'int' in sig.split(')(')[1] else got
        if not same(got, want):
            bad.append(f'{addr} {sig}: {got} != {want}')
    caps = p['caps']['final']
    for sig, want in (('FUND()(address)', A['fund']), ('FEED()(address)', FEED), ('TUSD()(address)', A['tusd']),
                      ('OPS()(address)', p['addresses']['OPS']), ('MAX_PRICE_AGE()(uint256)', pre['MAX_PRICE_AGE']),
                      ('END_TIME()(uint256)', pre['END_TIME']), ('G_FEED()(uint256)', caps['G_FEED']),
                      ('SPREAD_BPS()(uint256)', 100)):
        eq(A['venue'], sig, want)
    for sig, want in (('IDENTITY()(address)', IDENTITY), ('FEED()(address)', FEED), ('VENUE()(address)', A['venue']),
                      ('TUSD()(address)', A['tusd']), ('OPS()(address)', p['addresses']['OPS']),
                      ('ALLOCATOR()(address)', p['addresses']['ALLOCATOR']), ('WARRANT()(address)', A['warrant']),
                      ('END_TIME()(uint256)', pre['END_TIME']), ('MAX_PRICE_AGE()(uint256)', pre['MAX_PRICE_AGE']),
                      ('CHECK_INTERVAL()(uint256)', pre['CHECK_INTERVAL']), ('MAX_NOTIONAL()(uint256)', pre['MAX_NOTIONAL']),
                      ('G_ID()(uint256)', caps['G_ID']), ('G_FEED()(uint256)', caps['G_FEED']),
                      ('G_MIN()(uint256)', g_min(C_STEP, caps['G_ID'], caps['G_FEED'], caps['G_REC'], G_POST)),
                      ('CAP()(uint256)', pre['CAP'])):
        eq(A['fund'], sig, want)
    for sig, want in (('FUND()(address)', A['fund']), ('IDENTITY()(address)', IDENTITY),
                      ('VALIDATION()(address)', VALIDATION), ('END_TIME()(uint256)', pre['END_TIME']),
                      ('G_ID()(uint256)', caps['G_ID']), ('G_VAL()(uint256)', caps['G_VAL']),
                      ('G_REC()(uint256)', caps['G_REC']), ('G_POST()(uint256)', G_POST), ('C_FRAME()(uint256)', C_FRAME)):
        eq(A['warrant'], sig, want)
    for sig, want in (('FUND()(address)', A['fund']), ('INTERVAL()(uint256)', pre['CHECK_INTERVAL']),
                      ('GAS_LIMIT()(uint256)', p['formula']['GAS_LIMIT']), ('GRACE()(uint256)', GRACE)):
        eq(A['clock'], sig, want)
    if p['formula']['GAS_LIMIT'] >= TX_MAX:
        bad.append('GAS_LIMIT >= 15M')
    ftx = json.loads(wt.cast(CHAIN, 'tx', '--json', rec['txs']['GF fund create']['tx']))
    size = (len(ftx['input']) - 2) // 2
    if size > CREATE_MAX:
        bad.append(f'fund creation {size} B > {CREATE_MAX}')
    frc = wt.receipt(CHAIN, rec['txs']['GF fund create']['tx'], tries=3) or {}
    assertions_ = json.loads(json.dumps(p['assertions']))
    ok, where = fund_at_predicted(p['sends'], p['simulation']['addr_FUND'], frc.get('contractAddress'), require_live=True)
    assertions_['fund at the predicted address (OPS nonce n+2)'] = {
        'value': where, 'bound': p['simulation']['addr_FUND'], 'pass': ok,
        'note': "the fork replay's and the live receipt's created address (gfx1-6)"}
    raw = wt.call(CHAIN, A['fund'], 'agentIds()(uint256[3])', block=blk)[0]
    ids = [wt.to_int(x) for x in (raw if isinstance(raw, list) else re.findall(r'\d+', str(raw)))]
    if ids != [p['agentIds'][c['name']] for c in curators()]:
        bad.append(f'agentIds {ids} != the registrations')
    policy = logged((STATE / 'deploygf-deploy.log').read_text(), 'PLAN_POLICY_HASH')
    for c in curators():
        aid, me = p['agentIds'][c['name']], p['addresses'][c['name']]
        tr = wt.call(CHAIN, A['fund'], 'book(uint256)((address,uint64,uint64,uint64,uint8,uint64,bool,uint8,uint64,'
                                       'int256,uint128,uint128,uint128))', str(aid), block=blk)[0]
        if not same(tr[0], me):
            bad.append(f"{c['name']}: book trader {tr[0]} is not its key")
        t = wt.call(CHAIN, A['warrant'], 'terms(uint256)((address,uint64,uint32,address,uint64,uint16,uint32,uint64,'
                                         'uint32,bytes32,bytes32))', str(aid), block=blk)[0]
        rh = next(s['requestHash'] for s in p['sends'] if s['purpose'] == f"GF {c['name']} validationRequest")
        bad += [f"{c['name']}: {x}" for x in terms_problems(t, {
            'owner': me, 'wallet': me, 'heartbeat': pre['HEARTBEAT'], 'maxDrawdownBps': pre['maxDrawdownBps'],
            'minTradeInterval': pre['minTradeInterval'], 'maxNotionalUsd': pre['MAX_NOTIONAL'], 'version': 1,
            'requestHash': rh, 'policyHash': policy})]
    nxt = wt.to_int(wt.call(CHAIN, A['clock'], 'nextCheck()(uint256)', block=blk)[0])
    bal = int(wt.cast(CHAIN, 'balance', A['clock'], block=blk))
    fees = rec.get('clockFeesTinybar', [])
    if not clock_balance_ok(bal // 10 ** 10, p['clockBudget']['tinybar'], fees):
        bad.append(f"clock balance {bal // 10 ** 10} tinybar < budget {p['clockBudget']['tinybar']} - recorded clock "
                   f'fees {sum(fees)}')
    inv = [wt.to_int(wt.call(CHAIN, A['venue'], f'{k}()(uint256)', block=blk)[0]) for k in ('hbarInventory', 'tusdInventory')]
    if inv != [p['inventory']['tinybar'], T_STOCK]:
        bad.append(f'inventory counters {inv} != {[p["inventory"]["tinybar"], T_STOCK]}')
    for k, v in p['ratios'].items():
        if v.get('provisional') or 'receipt' not in (v.get('live_method') or '') or 'receipt' not in v['fork_method']:
            bad.append(f'ratio {k}: method/baseline mismatch or provisional ({v.get("live_method")} vs {v["fork_method"]})')
    if nxt <= int(time.time()) and not rec.get('clockVerified'):
        bad.append('nextCheck is not in the future (run verify-clock after it fires)')
    out = deploy_record({**p, 'assertions': assertions_}, {
        'block': blk, 'utc': wt.now_utc(), 'commit': head, 'addresses': A, 'txs': rec.get('txs'),
        'confirmation': rec.get('confirmation'), 'fundCreationSize': size, 'policyHash': policy,
        'clock': {'nextCheck': nxt, 'balanceWeibar': str(bal), 'budgetTinybar': p['clockBudget']['tinybar'],
                  'recordedClockFeesTinybar': fees},
        'inventory': {'hbarTinybar': inv[0], 'tusd': inv[1]}, 'approvedHbar': rec.get('approvedHbar')})
    bad += record_problems(out)
    out['checks'] = 'ok' if not bad else bad
    if bad:
        (STATE / 'verify-failed.json').write_text(json.dumps(out, indent=1) + '\n')
        wt.refuse(f'verify (written to {STATE}/verify-failed.json, the committed record untouched): ' + '; '.join(bad))
    d = ROOT / 'audits' / 'gf'
    d.mkdir(parents=True, exist_ok=True)
    old = json.loads((d / 'deploy.json').read_text()) if (d / 'deploy.json').exists() else {}
    (d / 'deploy.json').write_text(json.dumps({**old, **out}, indent=1) + '\n')
    print(f'GF verified at block {blk}: every runtime equals the build (immutables masked), every immutable and the '
          'pairing equal the plan, every assertion passes; written audits/gf/deploy.json')


def verify_clock():
    wt.load_env()
    rec, plan_ = load('deploy'), load('plan')
    clock = rec.get('addresses', {}).get('clock')
    if not clock:
        wt.refuse('nothing deployed yet')
    code, c = curl_json(f'{MIRROR}/contracts/{clock}')
    if code != 200:
        wt.refuse(f'mirror /contracts/{clock}: HTTP {code}')
    cid = c['contract_id']
    code, d = curl_json(f'{MIRROR}/transactions?account.id={cid}&order=desc&limit=50')
    runs = clock_runs((d or {}).get('transactions', []), cid)
    ok = [t for t in runs if t.get('result') == 'SUCCESS']
    if not ok:
        wt.refuse(f'no scheduled CONTRACTCALL paid by the clock {cid} with SUCCESS yet ({len(runs)} scheduled calls)')
    seq = wt.to_int(wt.call(CHAIN, clock, 'currentSeq()(uint256)')[0])
    nxt = wt.to_int(wt.call(CHAIN, clock, 'nextCheck()(uint256)')[0])
    if seq < 2 or nxt <= int(time.time()):
        wt.refuse(f'no next schedule after the first run (currentSeq {seq}, nextCheck {nxt})')
    per_tick = per_tick_tinybar(plan_['clockBudget']['per_tick_gas'], plan_['inputs']['gasPriceTinybar'])
    fees = [int(t.get('charged_tx_fee') or 0) for t in runs]
    bal = int(wt.cast(CHAIN, 'balance', clock)) // 10 ** 10
    left = ticks_to_end(plan_['inputs']['END_TIME'], int(time.time()), plan_['inputs']['CHECK_INTERVAL'])
    first = ok[-1]
    p = ROOT / 'audits' / 'gf' / 'deploy.json'
    d0 = json.loads(p.read_text()) if p.exists() else {}
    d0['clockRun'] = {'contract_id': cid, 'transaction_id': first['transaction_id'],
                      'consensus_timestamp': first['consensus_timestamp'], 'result': first['result'],
                      'charged_tx_fee_tinybar': first.get('charged_tx_fee'), 'currentSeq': seq, 'nextCheck': nxt,
                      'feesTinybar': fees, 'perTickAssumptionTinybar': per_tick, 'balanceTinybar': bal,
                      'ticksCovered': bal // per_tick, 'ticksLeftToEnd': left, 'utc': wt.now_utc()}
    probs = clock_fee_problems(fees, per_tick)
    if probs:
        d0['clockRun']['problems'] = probs
    p.write_text(json.dumps(d0, indent=1) + '\n')
    if probs:
        wt.refuse('verify-clock: ' + '; '.join(probs) + ' (the budget under-models a tick: the owner rules)')
    rec['clockVerified'] = True
    rec['clockFeesTinybar'] = fees
    save('deploy', rec)
    print(f"clock {cid}: scheduled run {first['transaction_id']} SUCCESS, fee {first.get('charged_tx_fee')} tinybar "
          f'(<= {per_tick} per tick); next schedule seq {seq} at {nxt}; balance covers {bal // per_tick} ticks, '
          f'{left} left to END_TIME')


# ------------------------------------------------------------------ selftest

def selftest():
    # unit conversions and the inventory (§14 row 40: ≈ 1,338 HBAR at $0.0449)
    assert calldata_cost('0x') == 0 and calldata_cost('0x0011') == 20
    assert inventory_hbar(10 * 10 ** 6, 4_485_361) == 1338
    assert inventory_hbar(10 * 10 ** 6, 5_000_000) == 1200  # exact division, no ceil bump
    assert inventory_hbar(10 * 10 ** 6, 4_999_999) == 1201
    assert tinybar_to_weibar(hbar_to_tinybar(1338)) == 1338 * 10 ** 18 and tinybar_to_weibar(1) == 10 ** 10
    assert tb_hbar(10 ** 8) == 1.0
    # the receipt recipe and the ratio
    assert execution(50_000, 21_000, '0x11') == 50_000 - 21_000 - 16
    assert abs(ratio(150, 100) - 1.5) < 1e-12
    try:
        ratio(1, 0)
        raise AssertionError('a zero fork execution must refuse')
    except ValueError:
        pass
    assert r_max({'a': {'x': 1.2}, 'b': {'y': 1.4, 'z': 0.9}}) == (1.4, 1.4)
    assert r_max({'a': {'x': 0.8}}) == (1.0, 0.8), 'a ratio below 1 never shrinks a fork term'
    assert scale(100, 1.01) == 101 and scale(100, 1.0) == 100
    # the formulas, integer for integer
    gm = g_min(700_000, 43_000, 99_000, 1_600_000, 40_000)
    want = (700_000 + 4 * (43_000 * 64 // 63 + 40_000) + (99_000 * 64 // 63 + 40_000)
            + (1_600_000 * 64 // 63 + 40_000)) * 64 // 63
    assert gm == want
    assert gas_limit(1_000_000, 100_000, 1_000_000) == (1_507_879 + (1_000_000 + 101_587 + 3_000_000) * 64 // 63) * 13 // 10
    # the clock budget: 20 h to END at 90 min -> 14 ticks (+3)
    b, d = clock_budget(10_000_000, 1_000_000, 200, 100 + 20 * 3600, 100, 5400)
    assert d['ticks_to_end'] == 14
    assert b == math.ceil(10_000_000 * 200 * 1.2) + math.ceil(17 * (HSS_RESCHEDULE + 1_000_000) * 200 * 1.5)
    assert ticks_to_end(100, 200, 5400) == 0
    # limits (gfd1-3, gfd2-1)
    assert send_limit('create', 1_000_000, 12_000_000) == 2_000_000
    assert send_limit('create', 4_000_000, 12_000_000) == 6_000_000
    assert send_limit('checkpoint', None, 12_000_000) == 12_000_000 - HSS_RESCHEDULE
    assert send_limit('tick', None, 12_000_000) == 12_000_000
    assert send_limit('tick', None, 12_000_000, live=False) == 12_000_000 - HSS_RESCHEDULE
    assert send_limit('call', 100_000, 12_000_000) == 400_000 and send_limit('call', 300_000, 0) == 450_000
    # adoption rules (gfd1-4) and the stage-6 tolerance (gfd2-3)
    assert adopt_outsider_tick(1, 2000, 1000, 1) and not adopt_outsider_tick(0, 2000, 1000, 1)
    assert not adopt_outsider_tick(1, 900, 1000, 1) and not adopt_outsider_tick(1, 2000, 1000, 0)
    assert confirm_ok(125, 100) and not confirm_ok(126, 100)
    # F-021(a) masking
    refs = {'1': [{'start': 1, 'length': 2}]}
    assert mask('0xaabbccdd', refs) == 'aa0000dd' and mask('0xaa1122dd', refs) == mask('0xaabbccdd', refs)
    # log parsing
    assert logged('  PLAN_G_MIN 1486809\n', 'PLAN_G_MIN') == '1486809'
    t = ('[PASS] test_a() (gas: 1)\nLogs:\n  G_MIN: 12\n  X conservative: 7\n\n[FAIL: boom] test_b() (gas: 2)\n'
         'Logs:\n  k: 3\nSuite result: FAILED\n')
    c = cell_logs(t)
    assert c['test_a'] == {'pass': True, 'logs': {'G_MIN': 12, 'X conservative': 7}} and c['test_b']['pass'] is False
    assert unix('2026-12-06T10:00:00Z') == 1796551200
    # one send per purpose on 296: pending -> settled and adopted; a reverted one allows a new send; a send error refuses
    tmp = pathlib.Path(tempfile.mkdtemp(prefix='gf-live-'))
    real = (wt.RUNS, wt.receipt)
    try:
        wt.RUNS = tmp / 'runs.json'
        wt.RUNS.write_text('[]')
        sends = []
        wt.receipt = lambda chain, tx, tries=0, wait=0: None
        wt.record(CHAIN, 'GF x', '0xaa', status='pending')
        try:
            once('GF x', lambda: sends.append('x'))
            raise AssertionError('a pending entry with no receipt must refuse')
        except wt.Refused:
            pass
        wt.receipt = lambda chain, tx, tries=0, wait=0: {'status': '0x1', 'blockNumber': '0x5', 'gasUsed': '0x1'}
        rc = once('GF x', lambda: sends.append('x'))
        assert sends == [] and rc['tx'] == '0xaa' and json.loads(wt.RUNS.read_text())[0]['status'] == 'ok'
        wt.record('sepolia', 'GF y', '0xbb', status='ok')  # another chain's entry never counts
        assert once('GF y', lambda: 'sent') == 'sent'
        wt.record(CHAIN, 'GF z', '0xcc', status='pending')
        wt.receipt = lambda chain, tx, tries=0, wait=0: {'status': '0x0', 'blockNumber': '0x6', 'gasUsed': '0x1'}
        assert once('GF z', lambda: 'sent') == 'sent' and failed_entries('GF z')
        wt.record(CHAIN, 'GF w', 'unknown:0x1:nonce3', status='send-error')
        try:
            once('GF w', lambda: sends.append('w'))
            raise AssertionError('a send error must refuse')
        except wt.Refused:
            pass
        assert 'w' not in sends
        # gfx1-4: a FAILED create of any contract (not only the fund) refuses before any send
        creates = [{'purpose': p, 'kind': 'create'} for p in ('GF tUSD create', 'GF venue create', 'GF fund create')]
        refuse_failed_creates(creates)  # positive control: no FAILED entry, no refusal
        wt.record(CHAIN, 'GF venue create', '0xdd', status='FAILED')
        try:
            refuse_failed_creates(creates)
            raise AssertionError('a FAILED venue create must refuse before any send')
        except wt.Refused:
            pass
        # gfx1-6: the adoptedOutsider flag is read from the runs.json row (prior() returns a receipt)
        wt.record(CHAIN, 'GF clock first tick', '0xee', status='ok', adoptedOutsider=True)
        assert recorded('GF clock first tick').get('adoptedOutsider') is True
        assert recorded('GF no such purpose') is None
    finally:
        wt.RUNS, wt.receipt = real
    # gfx1-3: terms by position; 1800 in place of 800 (maxDrawdownBps) fails, where the old substring test passed
    me, rh, ph = '0x' + 'ab' * 20, '0x' + '11' * 32, '0x' + '22' * 32
    want = {'owner': me, 'wallet': me, 'heartbeat': 21600, 'maxDrawdownBps': 800, 'minTradeInterval': 1800,
            'maxNotionalUsd': 5_000_000, 'version': 1, 'requestHash': rh, 'policyHash': ph}
    good = [me, 1, 21600, me, 2, 800, 1800, 5_000_000, 1, rh, ph]
    assert terms_problems(good, want) == []
    wrong = good[:5] + [1800] + good[6:]
    assert '800' in str(wrong) and terms_problems(wrong, want) == ['terms.maxDrawdownBps = 1800 != 800']
    assert terms_problems(good[:10], want)
    assert clock_balance_ok(100, 100, []) and not clock_balance_ok(99, 100, []) and clock_balance_ok(90, 100, [10])
    # gfx1-5: only runs paid by the clock count; a fee above the per-tick assumption refuses
    # G0-shaped rows (gfx2-1): the txid carries the relay operator's prefix; the clock pays in `transfers`
    def row(sched, payer, fee=5):
        return {'scheduled': sched, 'name': 'CONTRACTCALL', 'transaction_id': '0.0.7314364-1-2', 'charged_tx_fee': fee,
                'transfers': [{'account': payer, 'amount': -fee}, {'account': '0.0.802', 'amount': fee}]}
    txs = [row(True, '0.0.77'), row(True, '0.0.777'), row(False, '0.0.77')]
    assert clock_runs(txs, '0.0.77') == txs[:1]  # kept: paid by the clock, whatever its txid prefix
    assert clock_runs([{**txs[0], 'transfers': [{'account': '0.0.77', 'amount': -4}]}], '0.0.77') == []
    pt = per_tick_tinybar(1_887_736, 202)
    assert pt == math.ceil(1_887_736 * 202 * 1.5) and clock_fee_problems([pt], pt) == []
    assert clock_fee_problems([pt + 1], pt)
    # gfx1-6: the fund row is computed from the replay's (and the live) created address
    fa = '0x' + 'cd' * 20
    sd = [{'purpose': 'GF fund create', 'forkContractAddress': fa, 'forkOk': True, 'forkProblems': []}]
    assert fund_at_predicted(sd, fa)[0] and fund_at_predicted(sd, fa, fa.upper().replace('0X', '0x'))[0]
    assert not fund_at_predicted(sd, '0x' + 'ce' * 20)[0] and not fund_at_predicted(sd, fa, '0x' + 'ce' * 20)[0]
    legacy = [{'purpose': 'GF fund create', 'forkOk': True, 'forkProblems': []}]
    assert fund_at_predicted(legacy, fa)[0]
    assert not fund_at_predicted(sd, fa, None, require_live=True)[0] and fund_at_predicted(sd, fa, fa, require_live=True)[0]
    assert not fund_at_predicted([{**legacy[0], 'forkProblems': ['created 0x1 != predicted 0x2']}], fa)[0]
    # gfx1-1: the record built from a stub plan carries every evidence key; a missing key or a failing assertion refuses
    stub = {'commit': 'c' * 40, 'forkBlock': 1, 'r_max': 1.0, 'r_max_raw': 1.0, 'ratios': {}, 'calibration': {},
            'calibTarget': {}, 'caps': {'final': {}},
            'assertions': {'C_STEP >= 2 x worst step x r_max': {'value': 700_000, 'bound': 650_638, 'pass': True}},
            'formula': {'G_MIN': 1, 'GAS_LIMIT': 2, 'honest_fork': 379_857, 'honest_x_r_max': 379_857,
                        'HSS_RESCHEDULE': HSS_RESCHEDULE, 'expression': 'e'},
            'sepoliaRatio': {'live_execution': 368_016, 'live_method': 'm', 'fork_execution': 89_527,
                             'fork_estimate': 1, 'fork_empty_estimate': 1, 'fork_method': 'm', 'ratio': 4.1107},
            'clockBudget': {'tinybar': 1, 'derivation': 'd', 'per_tick_gas': 1, 'ticks_to_end': 1},
            'inventory': {'answer': 4_514_386, 'tinybar': 1, 'tusd': 1, 'rule': 'r'},
            'cells': {'control': {'results': {}}, 'real': {'results': {'test_a': {'pass': True, 'logs': {'x': 1}}}}},
            'simulation': {'fundCreationSize': 28_203}, 'runtimes': {'FUND': 1}, 'inputs': {'gasPriceTinybar': 202,
                                                                                            'feedAnswer': 4_514_386}}
    live = {'block': 1, 'fundCreationSize': 28_203, 'inventory': {'hbarTinybar': 1, 'tusd': 1}}
    r = deploy_record(stub, live)
    assert record_problems(r) == [], record_problems(r)
    assert r['sepoliaRatio']['ratio'] == 4.1107 and r['inventory']['answer'] == 4_514_386
    assert r['sizes']['fundCreationSizeLive'] == 28_203 and r['formula']['honest_fork'] == 379_857
    for k in RECORD_KEYS:
        assert record_problems({**r, k: None}), f'a record without {k} must refuse'
    assert record_problems({**r, 'sepoliaRatio': {**r['sepoliaRatio'], 'fork_method': None}})
    fail = {**r, 'assertions': {'x': {'pass': False}}}
    assert record_problems(fail) == ['assertion fails: x']
    # gfx1-2: a commit touching only audits/ keeps the plan valid; one touching src/ does not (a scratch repo)
    g = pathlib.Path(tempfile.mkdtemp(prefix='gf-git-'))

    def git(*a):
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *a], cwd=g, capture_output=True,
                              text=True, check=True).stdout.strip()
    git('init', '-q')
    for d_, n_ in (('src', 'A.sol'), ('audits', 'runs.json'), ('script/deploy', 'D.s.sol'), ('script/ops', 'o.py')):
        (g / d_).mkdir(parents=True, exist_ok=True)
        (g / d_ / n_).write_text('0')
    git('add', '-A')
    git('commit', '-qm', 'plan')
    base = git('rev-parse', 'HEAD')
    (g / 'audits' / 'runs.json').write_text('1')
    (g / 'script' / 'ops' / 'o.py').write_text('1')
    git('commit', '-qam', 'record and ops')
    assert code_unchanged(base, git('rev-parse', 'HEAD'), cwd=g)
    (g / 'src' / 'A.sol').write_text('1')
    git('commit', '-qam', 'src')
    assert not code_unchanged(base, git('rev-parse', 'HEAD'), cwd=g)
    (g / 'src' / 'A.sol').write_text('0')
    (g / 'script' / 'deploy' / 'D.s.sol').write_text('1')
    git('commit', '-qam', 'deploy script')
    assert not code_unchanged(base, git('rev-parse', 'HEAD'), cwd=g)
    print('gf_live selftest: ok')


def arg(flag, cast=float):
    return cast(sys.argv[sys.argv.index(flag) + 1]) if flag in sys.argv else None


def main():
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    if a[0] == '--selftest':
        return selftest()
    cmd = a[0]
    if cmd == 'register':
        return register(go='--go' in a)
    if cmd == 'plan':
        return plan(fork_register='--fork-register' in a)
    if cmd == 'send':
        return send(arg('--approved-hbar'))
    if cmd == 'fund-ops':
        return fund_ops(arg('--amount'), arg('--approved-hbar'))
    if cmd == 'verify':
        return verify()
    if cmd == 'verify-clock':
        return verify_clock()
    sys.exit(__doc__)


if __name__ == '__main__':
    main()
