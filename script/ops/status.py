#!/usr/bin/env python3
"""The README's live status rows, derived (never typed), and the agents' published logs.

  python3 script/ops/status.py publish    copy each agent's log (output/agents/<agent>.jsonl) to audits/logs/, after a
                                          secret scan (no .env value may appear in it)
  python3 script/ops/status.py rows       print the derived rows
  python3 script/ops/status.py write      publish, then rewrite the README rows "Price mirror", "Curator agents
                                          (Ethereum)", the registry row and the Hedera fund row from the derivation
  python3 script/ops/status.py check      exit 1 if the README rows differ from the derivation (run before each
                                          public commit that touches status)

Also derived (g4 D1): the resolver and Hedera agents rows; each quarantine with its cause from the agent's log;
and the marked spans `<!-- status:KEY -->...<!-- /status:KEY -->` in README.md (lookup: Example 1 from
audits/g2/lookup-kestrel.json; runend: the run's end and what each status means after it, switching at END_TIME;
e1: E1's window) and DISCLOSURE.md (e1; clock: the clock's HBAR and the Hedera deploy commit). From END_TIME a
"running" phrase becomes "ran ... until the run ended at <END_TIME>".

Derivation, per agent: RUNNING only when the last lifecycle entry in its log (start or stopped, dry or not) is a real
start, its liveness file (output/agents/<agent>.alive) is younger than LIVE_S and written after that start, and the
operator's pid file (output/agents/pids) names a live process running exactly that agent; the record it is bound to
is that start entry's boundTo; counts come from the
published log (asks) and audits/runs.json (transactions, status ok, by purpose). A curator with no vault in
agents/fleet.json is planned; with a vault and no start, deployed and not started; otherwise running or stopped.
Ladder: 🟦 planned · 🟨 built and tested · ✅ running on testnet, with transaction hashes.
"""
import json, pathlib, re, sys, time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
sys.path.insert(0, str(ROOT / 'script' / 'ops'))
OUT = ROOT / 'output' / 'agents'
LOGS = ROOT / 'audits' / 'logs'
README = ROOT / 'README.md'
LIVE_S = 600
ROW_MIRROR = '| Price mirror |'
ROW_CURATORS = '| Curator agents (Ethereum) |'
ROW_REGISTRY = '| WarrantCore + WarrantRegistry (Ethereum) |'
ROW_HFUND = '| Swap venue, fund and scheduled checks (Hedera) |'
ROW_RESOLVER = '| WarrantResolver (ENS) |'
ROW_HAGENTS = '| Curator and allocator agents (Hedera) |'
ROW_ALLOC = '| **Allocator agent** |'
DISCLOSURE = ROOT / 'DISCLOSURE.md'
STATUS = ['UNBOUND', 'ACTIVE', 'LAPSED', 'STALE', 'QUARANTINED', 'VOID']  # WarrantCore.Status, in order
VAULT_ERRORS = {'0x8d18b2bf': '`MaxCharge`', '0xeb1967ad': '`BadMode`'}  # Touchstone's MaxCharge(), BadMode()


def fleet():
    return json.loads((ROOT / 'agents' / 'fleet.json').read_text())


def agents():
    h = fleet()['hedera']  # every agent run is published, the Hedera agents too (deviation 004)
    return ['mirror', 'watchdog'] + [c['name'] for c in fleet()['sepolia']['curators']] + \
        [c['name'] for c in h['curators']] + [h['allocator']['name'], 'hwatchdog']


def secrets():
    vals = []
    for line in (ROOT / '.env').read_text().splitlines() if (ROOT / '.env').exists() else []:
        if '=' in line and not line.lstrip().startswith('#'):
            v = line.split('=', 1)[1].strip().strip('"').strip("'")
            bare = v[2:] if v.startswith('0x') else v
            if len(bare) == 40 and all(ch in '0123456789abcdefABCDEF' for ch in bare):
                continue  # an address: public
            if len(v) >= 16:  # RPC URLs (they carry a provider key) and private keys, with or without 0x
                vals += [v.lower(), bare.lower()]
                if '://' in v:  # a provider key alone (in a path or query segment) is a secret too
                    import re
                    vals += [seg.lower() for seg in re.split(r'[/?&=:]', v.split('://', 1)[1]) if len(seg) >= 16]
    return vals


def publish():
    LOGS.mkdir(parents=True, exist_ok=True)
    sec = secrets()
    done = []
    if any(s in (ROOT / 'audits' / 'runs.json').read_text().lower() for s in sec):
        sys.exit('refused: audits/runs.json contains a value from .env')
    for a in agents():
        src = OUT / f'{a}.jsonl'
        if not src.exists():
            continue
        data = src.read_text()
        if any(s in data.lower() for s in sec):
            sys.exit(f'refused: {src.name} contains a value from .env; nothing published')
        (LOGS / src.name).write_text(data)
        done.append(src.name)
    return done


def log(a):
    p = LOGS / f'{a}.jsonl'
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def runs():
    return json.loads((ROOT / 'audits' / 'runs.json').read_text())


def utc_ts(u):
    import datetime as dt
    return dt.datetime.strptime(u, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc).timestamp()


def pid_alive(a):
    """The agent's own liveness file names its pid (deviation 003 on); before that, the operator's pid file
    (output/agents/pids, `<agent> <pid>` lines). Either way the pid must be a live process running this agent."""
    import subprocess
    cands = []
    f = OUT / f'{a}.alive'
    try:
        pid = json.loads(f.read_text()).get('pid') if f.exists() else None
    except ValueError:
        pid = None
    if isinstance(pid, int):
        cands.append([a, str(pid)])
    p = OUT / 'pids'
    if not cands and p.exists():
        cands = [line.split() for line in p.read_text().splitlines()]
    for parts in cands:
        if len(parts) == 2 and parts[0] == a:
            r = subprocess.run(['ps', '-o', 'command=', '-p', parts[1]], capture_output=True, text=True)
            cmd = r.stdout.strip()
            hed = {c['name'] for c in fleet()['hedera']['curators']}
            want = {'mirror': 'agents/mirror.py', 'watchdog': 'agents/watchdog.py',
                    'allocator': 'agents/allocator.py run'}.get(
                a, f'agents/hcurator.py run {a}' if a in hed else f'agents/curator.py run {a}')
            toks = cmd.split()
            return r.returncode == 0 and (want in cmd) and any(t.endswith(want.split()[0]) for t in toks) and (
                a in ('mirror', 'watchdog', 'allocator') or toks[-1] == a or f'run {a} ' in cmd + ' ')
    return False


PID_ALIVE = pid_alive


def last_start(a):
    s = [e for e in log(a) if e.get('kind') == 'start' and not e.get('dry')]
    return s[-1] if s else None


def running(a, now=None):
    """Running only if the LAST lifecycle entry (start or stopped, dry or not) is a real start, the liveness file is
    fresh and written after that start, and the pid file names a live process for the agent."""
    life = [e for e in log(a) if e.get('kind') in ('start', 'stopped')]
    if not life or life[-1].get('kind') != 'start' or life[-1].get('dry'):
        return False
    p = OUT / f'{a}.alive'
    if not p.exists():
        return False
    ts = json.loads(p.read_text())['ts']
    return (now or time.time()) - ts < LIVE_S and ts >= utc_ts(life[-1]['utc']) and PID_ALIVE(a)


def dev_link(b):
    return f'[deviation {b}](audits/deviations/{b}.json)' if b and b != 'preregistration' else 'the pre-registration'


def run_end():
    """The run's end: the Hedera fund's immutable END_TIME (audits/gf/deploy.json, read from the deployed fund), which
    the pre-registration also names as the Sepolia run's end. Refuses if the three disagree."""
    dep = json.loads((ROOT / 'audits' / 'gf' / 'deploy.json').read_text())
    pre = json.loads((ROOT / 'audits' / 'preregistration.json').read_text())['end_times']
    e = dep['inputs']['END_TIME_utc']  # checked against the deployed contracts' END_TIME() by gf_live.py
    if not (pre.get('hedera_END_TIME_utc') == e == pre.get('tierA_run_end_utc') and utc_ts(e) == dep['inputs']['END_TIME']):
        sys.exit('refused: END_TIME differs between audits/gf/deploy.json and the pre-registration')
    return e


def dt_utc(ts):
    import datetime as dt
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def ended(now, end):
    return bool(end) and (now or time.time()) >= utc_ts(end)


def alive_ts(n):
    """The last liveness time the agent wrote (output/agents/<n>.alive), or None."""
    p = OUT / f'{n}.alive'
    try:
        return json.loads(p.read_text()).get('ts') if p.exists() else None
    except ValueError:
        return None


ALIVE_TS = alive_ts


def named_start(n, st, now, end):
    """The start entry life() names (d1-r2 m-c): from END_TIME, the last real start before it; else `st`."""
    if not ended(now, end):
        return st
    starts = [e for e in log(n) if e.get('kind') == 'start' and not e.get('dry') and utc_ts(e['utc']) < utc_ts(end)]
    return starts[-1] if starts else None


def upto(recs, now, end):
    """r1 B1/B2: from END_TIME on, only the records up to END_TIME (inclusive, as E5 counts) are counted."""
    if not ended(now, end):
        return recs
    e_ts = utc_ts(end)
    return [r for r in recs if 'utc' not in r or utc_ts(r['utc']) <= e_ts]


def after_end(n, now, end):
    """r1 B1/B2: what the agent's own log shows after END_TIME: a stop says when it stopped; later records (or a
    liveness file written after END_TIME) say the process kept running. '' before END_TIME or when nothing follows."""
    if not ended(now, end):
        return ''
    e_ts = utc_ts(end)
    later = [e for e in log(n) if 'utc' in e and utc_ts(e['utc']) > e_ts]
    stops = [e for e in later if e.get('kind') == 'stopped' and not e.get('dry')]
    if stops:
        rest = any(e.get('kind') != 'stopped' for e in later)
        return (f'the process stopped at {stops[-1]["utc"]}'
                + (', and its records after the end time are logged but not counted' if rest else ''))
    ts = ALIVE_TS(n)
    if later or (ts is not None and ts > e_ts):
        return ('the process kept running afterwards (its log has no `stopped` record after the end time); its later records are logged '
                'but not counted')
    return ''


def life(n, st, now, end, until=' and asked until the end time'):
    """(phrase, kind): a running row always carries a time. From END_TIME on (d1-r1 M1) the phrase comes from the
    last real lifecycle entry before END_TIME: a stop says when it stopped; a start says it ran until the end time
    only if its liveness reached END_TIME (fresh within LIVE_S of it, and written after that start). What followed
    END_TIME (a stop, or a process that kept running) is after_end()'s, and is never counted (r1 B1/B2)."""
    if ended(now, end):
        e_ts = utc_ts(end)
        lc = [e for e in log(n) if e.get('kind') in ('start', 'stopped') and not e.get('dry')
              and utc_ts(e['utc']) < e_ts]
        if not lc:
            return f'`{n}` had not started when the run ended at {end}', 'ended'
        last = lc[-1]
        starts = [e for e in lc if e.get('kind') == 'start']
        s0 = starts[-1] if starts else last
        dl = dev_link(s0.get('boundTo'))
        if last.get('kind') == 'stopped':
            return f'`{n}` ran from {s0["utc"]} under {dl} until it stopped at {last["utc"]}, before the run ended at {end}', 'ended'
        ts = ALIVE_TS(n)
        if ts is not None and ts >= utc_ts(last['utc']) and ts >= e_ts - LIVE_S:
            return f'`{n}` ran from {last["utc"]} under {dl}{until}, {end}', 'ended'
        seen = dt_utc(ts) if ts is not None and ts >= utc_ts(last['utc']) else last['utc']
        return (f'`{n}` started at {last["utc"]} under {dl}; its last liveness record is from {seen}, before the run '
                f'ended at {end}'), 'ended'
    if running(n, now):
        return f'`{n}` running since {st["utc"]} under {dev_link(st.get("boundTo"))}', 'running'
    return f'`{n}` stopped (last start {st["utc"]})', 'built'


def vault_error(e):
    import re
    m = re.search(r'data: "(0x[0-9a-fA-F]{8})"', e or '')
    return VAULT_ERRORS.get(m.group(1).lower(), f'`{m.group(1)}`') if m else 'another error'


def cause(n, entries, qblock, pct):
    """The quarantine's cause, from the agent's own log fields: the re-centres it chose before the quarantine block,
    how the vault refused them in the dry run before sending, how many were sent, and the log's error entries."""
    from collections import Counter
    ch = [e for e in entries if e.get('kind') == 'ask' and (e.get('decision') or {}).get('action') == 'setPositions'
          and isinstance(e.get('block'), int) and e['block'] < qblock]
    sent = sum(1 for e in ch if e.get('sent'))
    by = Counter(vault_error(e.get('error')) for e in ch if not e.get('sent'))
    ec = Counter(error_class(e.get('why')) for e in entries if e.get('kind') == 'error')
    errs = sum(ec.values())
    ecs = ', '.join(f'{k} {v}' for v, k in sorted(ec.items(), key=lambda x: (-x[1], x[0])))
    how = ' and '.join(f'{k} with {v}' + (f" (the curator's pre-registered backstop: {pct:g}% of the vault's NAV₀, "
                                          f"which the vault enforces)" if v == '`MaxCharge`' else '')
                       for v, k in by.most_common())
    return (f'cause, from [its log](audits/logs/{n}.jsonl): before that block it chose {len(ch)} '
            f're-centre{"" if len(ch) == 1 else "s"} (`setPositions`)'
            + (f', and the vault refused {how} in the dry run before sending' if how else '')
            + f'; {sent} sent; the log keeps its {errs} error entr{"y" if errs == 1 else "ies"}' + (f' ({ecs})' if ecs else ''))


def error_class(why):
    """d1-r1 m1: an error entry's class, from its own text."""
    w = why or ''
    if w.startswith(('cast block-number failed', 'cast call failed', 'cast block failed')):
        return 'failed RPC reads'
    return 'other errors (see the log)'


def prereg():
    return json.loads((ROOT / 'audits' / 'preregistration.json').read_text())


def qrecord():
    """audits/quarantine/sepolia.json, re-judged offline by quarantine_evidence.load(); None before it exists."""
    if not (ROOT / 'audits' / 'quarantine' / 'sepolia.json').exists():
        return None
    import quarantine_evidence
    return quarantine_evidence.load()


def curator_cell(c, rs, now=None, qrec=None, end=None, pct=None):
    n = c['name']
    if not c.get('vault'):
        return '`%s` 🟦' % n, 'planned'
    st = last_start(n)
    ok_tx = sum(1 for r in upto(rs, now, end) if r.get('purpose') == f'{n} setPositions' and r.get('status') == 'ok')
    entries = upto(log(n), now, end)
    asks = sum(1 for e in entries if e.get('kind') == 'ask')
    tx_word = 'setPositions transaction' if ok_tx == 1 else 'setPositions transactions'
    if st is None:
        return f'`{n}` vault deployed, not started', 'built'
    ns = named_start(n, st, now, end)
    since = 0
    for e in (entries[entries.index(ns) + 1:] if ns in entries else []):  # up to the next real start
        if e.get('kind') == 'start' and not e.get('dry'):
            break
        since += e.get('kind') == 'ask'
    fin = ended(now, end)
    counts = (f'{since} {"ask" if since == 1 else "asks"} {"from that start to the end time" if fin else "since that start"} '
              f'({asks} in [its log](audits/logs/{n}.jsonl){" up to then" if fin else ""}), {ok_tx} {tx_word}')
    qa = next((a for a in (qrec or {}).get('agents', []) if a['agent'] == n), None)
    if qa:  # the licence outcome, from the re-judged quarantine record (g4 D1(e), (j))
        import names_live
        counts += (f'; QUARANTINED in block {qa["block"]:,} (tx `{qa["tx"][:10]}…`) for '
                   f'`{names_live.REASON[qa["warrant"]["qReason"]]}`; '
                   + cause(n, entries, qa['block'], pct if pct is not None else prereg()['fleet']['sepolia']['params']['maxChargePct']))
    phrase, kind = life(n, st, now, end)
    if kind == 'running' and ok_tx:
        kind = 'tx'
    tail = after_end(n, now, end)
    return f'{phrase}: {counts}' + (f'; {tail}' if tail else ''), kind


def registry_row(dep=None, rs=None, qrec=None):
    """The registry row from public records only: deployments/sepolia.json `registry` and its deploy and bind
    transactions landed in audits/runs.json. None until a deploy is recorded (the README row is then left as it is)."""
    dep = dep if dep is not None else json.loads((ROOT / 'deployments' / 'sepolia.json').read_text()).get('registry')
    rs = rs if rs is not None else runs()
    ok = lambda purpose, tx: any(r.get('purpose') == purpose and r.get('tx') == tx and r.get('status') == 'ok' for r in rs)
    if not dep or not ok('003 WarrantRegistry deploy', dep.get('deploy_tx')):
        return None
    bound = [(n, a['agentId']) for n, a in dep.get('agents', {}).items() if ok(f'003 {n} bind', a.get('bind_tx'))]
    names = ', '.join(f'`{n}` (ERC-8004 agent {i})' for n, i in bound)
    q = ''
    qs = [a for a in (qrec or {}).get('agents', []) if a.get('status', {}).get('response') == 0]
    if qs:  # g4 D1(j): only from the re-judged record of the receipts and getValidationStatus
        who = ', '.join(f"`{a['agent']}` in block {a['block']:,} (tx `{a['tx'][:10]}…`)" for a in qs)
        rb = qrec.get('readingBlock')
        if rb is None or any(a['status'].get('block') != rb for a in qs):
            sys.exit('refused: audits/quarantine/sepolia.json: the getValidationStatus blocks differ from readingBlock')
        q = (f"; quarantined: {who}. Each quarantine wrote an ERC-8004 Validation response of 0 on Ethereum Sepolia, "
             f"with this registry as the validator and the tag `{qrec['tag']}`, read back with `getValidationStatus` "
             f"at block {rb:,} ([audits/quarantine/sepolia.json](audits/quarantine/sepolia.json))")
    return (f"{ROW_REGISTRY} ✅ deployed at `{dep['address']}` ([deployments/sepolia.json](deployments/sepolia.json)) "
            f"under {dev_link('003')}; {len(bound)} agent{'' if len(bound) == 1 else 's'} bound under the pre-registered terms, each by its own key"
            + (f': {names}' if bound else '') + q + ' |')


def resolver_row(names=None, lk=None):
    """The resolver row from audits/g2/names.json (names_live.py verify) and audits/g2/lookup-<label>.json
    (lookup_evidence.py write). None until the names are verified."""
    nf = ROOT / 'audits' / 'g2' / 'names.json'
    names = names if names is not None else (json.loads(nf.read_text()) if nf.exists() else {})
    if not names.get('ok') or not names.get('names'):
        return None
    if lk is None:
        import lookup_evidence
        lk = lookup_evidence.load('kestrel')
    ns = ' and '.join(f"`{n['name']}`" for n in names['names'])
    out = (f"{ROW_RESOLVER} ✅ deployed at `{names['resolver']}` ([audits/g2/names.json](audits/g2/names.json)); "
           f"{ns} resolve to it through the ENS Universal Resolver, checked at block {names['verifiedAtBlock']:,}")
    if lk:
        out += (f"; read through the Universal Resolver at block {lk['block']:,}, `{lk['name']}`'s `warrant` record "
                f"is `{lk['records']['warrant']}` ([audits/g2/{'lookup-' + lk['label']}.json]"
                f"(audits/g2/lookup-{lk['label']}.json))")
    return out + ' |'


def hagents_row(rs=None, gh=None, now=None, end=None):
    """The Hedera agents row: each agent's run (with its time), its recorded transactions (audits/runs.json), and the
    statuses the fund's last recorded scheduled check emitted (audits/gf/gh.json, `Checked`)."""
    h = fleet()['hedera']
    rs = upto(rs if rs is not None else runs(), now, end)
    gf = ROOT / 'audits' / 'gf' / 'gh.json'
    gh = gh if gh is not None else (json.loads(gf.read_text()) if gf.exists() else {})
    ok = lambda purpose: [r for r in rs if r.get('purpose') == purpose and r.get('status') == 'ok']
    parts, kinds = [], set()
    for c in h['curators']:
        n, st = c['name'], last_start(c['name'])
        if st is None:
            parts.append(f"`{n}` (agent {c['agentId']}) not started"); kinds.add('built'); continue
        ph, k = life(n, st, now, end)
        t, hb = len(ok(f'{n} trade')), len(ok(f'{n} heartbeat'))
        tl = after_end(n, now, end)
        parts.append(f"{ph.replace(f'`{n}`', f'`{n}` (agent {c["agentId"]})', 1)}: {t} trade{'' if t == 1 else 's'} "
                     f"and {hb} heartbeat{'' if hb == 1 else 's'} recorded ([its log](audits/logs/{n}.jsonl))"
                     + (f'; {tl}' if tl else ''))
        kinds.add(k)
    a = h['allocator']['name']
    st = last_start(a)
    if st:
        ph, k = life(a, st, now, end)
        sw = ok(f'{a} setWeights')
        txs = ', '.join(f"`{r['tx'][:10]}…` ({'/'.join(str(x) for x in r.get('bps', []))} bps)" for r in sw)
        parts.append(f"{ph.replace(f'`{a}`', 'the allocator', 1)}: {len(sw)} `setWeights` transaction{'' if len(sw) == 1 else 's'}"
                     + (f' ({txs})' if sw else '') + f", each with its stated reason in [its log](audits/logs/{a}.jsonl)"
                     + (f'; {after_end(a, now, end)}' if after_end(a, now, end) else ''))
        kinds.add(k)
    runs_ = [r for r in gh.get('scheduledRuns') or [] if r.get('checkpointRan') and r.get('checked')]
    tail = ''
    if runs_:
        r = runs_[-1]
        nm = {c['agentId']: c['name'] for c in h['curators']}
        tail = ('; At the last recorded scheduled check (' + r['utc'] + f", block {r['block']:,}), the fund read "
                + ', '.join(f"`{nm.get(x['agentId'], x['agentId'])}` {STATUS[x['status']]}" for x in r['checked'])
                + ' ([audits/gf/gh.json](audits/gf/gh.json))')
    badge = '✅' if kinds & {'running', 'ended'} and any(ok(f"{c['name']} heartbeat") for c in h['curators']) else '🟨'
    return f"{ROW_HAGENTS} {badge} " + '<br>'.join(parts) + (f'<br>{tail[2:]}' if tail else '') + ' |'


def hfund_row(dep=None, gh=None, names=None, alloc_log=None):
    """The Hedera fund row from public records only: audits/gf/deploy.json (addresses, the first scheduled run) and
    audits/gf/gh.json (every scheduled run paid by the clock and the allocations, written by gh_evidence.py). None
    until the deploy is recorded (the README row is then left as it is)."""
    gf = ROOT / 'audits' / 'gf'
    dep = dep if dep is not None else (json.loads((gf / 'deploy.json').read_text()) if (gf / 'deploy.json').exists() else {})
    gh = gh if gh is not None else (json.loads((gf / 'gh.json').read_text()) if (gf / 'gh.json').exists() else {})
    names = names if names is not None else {c['agentId']: c['name'] for c in fleet()['hedera']['curators']}
    ad = dep.get('addresses') or {}
    if not all(ad.get(k) for k in ('fund', 'venue', 'clock')):
        return None
    head = (f"{ROW_HFUND} ✅ fund `{ad['fund']}`, venue `{ad['venue']}`, scheduled clock `{ad['clock']}` "
            f"([audits/gf/deploy.json](audits/gf/deploy.json))"
            + (f", the fund's immutable `END_TIME` {dep['inputs']['END_TIME_utc']}"
               if (dep.get('inputs') or {}).get('END_TIME_utc') else ''))
    runs_ = [r for r in gh.get('scheduledRuns') or [] if r.get('checkpointRan')]  # ghe-1: the fund's Checked
    if not runs_:
        cr = dep.get('clockRun') or {}
        if cr.get('result') != 'SUCCESS':
            return head + ' |'
        return head + (f"; the clock's first scheduled check ran on its own (Hedera transaction "
                       f"`{cr['transaction_id']}`, SUCCESS) |")
    n = len(runs_)
    out = head + (f"; {n} scheduled {'check' if n == 1 else 'checks'} ran on their own by {gh['utc']}, each paid by "
                  f"the clock ([audits/gf/gh.json](audits/gf/gh.json)), the first in tx `{runs_[0]['hash'][:10]}…`")
    al = [r for r in runs_ if r.get('allocated')]
    if al:
        r = al[0]
        usd = sum(x['usd'] for x in r['allocated'])
        w = r['basis']['weightsBps']
        ids = gh['agentIds']
        split = ', '.join(f"`{names.get(i, i)}` {x / 1e6:g}" for i, x in
                          ((x['agentId'], x['usd']) for x in r['allocated']))
        b = r['basis']
        capped = any(x['usd'] < b['base'] * b['weightsBps'][ids.index(x['agentId'])] // 10_000
                     for x in r['allocated'] if x['agentId'] in ids)
        of = f" of {b['base'] / 1e6:g} tUSD" + (f", each agent's share capped at {gh['cap'] / 1e6:g} tUSD" if capped else '')
        out += (f"; the first capital allocation, {usd / 1e6:g} tUSD{of}, by the weights of {allocator_id()} "
                f"({'/'.join(str(b) for b in w)} bps for {', '.join(f'`{names.get(i, i)}`' for i in ids)}, set in tx "
                f"`{r['basis']['weightsFrom']['tx'][:10]}…`), ran in the scheduled check of {r['utc']} "
                f"(tx `{r['hash'][:10]}…`, block {r['block']:,}): {split} tUSD")
        alloc_log = alloc_log if alloc_log is not None else log(fleet()['hedera']['allocator']['name'])
        why = next((e.get('statedReason') for e in alloc_log if e.get('kind') == 'ask'
                    and str(e.get('tx', '')).lower() == b['weightsFrom']['tx'].lower()), None)
        why = why.replace('|', '\\|') if why else why
        if why and max(w) - min(w) <= 1:  # g4 D1(h): an equal split (to 1 bp), in the allocator's own words
            out += f'. The weights are an equal split (to 1 bp); the allocator\'s stated reason: "{why}"'
        elif why:
            out += f'. The allocator\'s stated reason for these weights: "{why}"'
    return out + ' |'


def allocator_id(pre=None):
    """Spec §12: the allocator is named with its model id and prompt hash, from the pre-registration (never typed)."""
    pre = pre if pre is not None else prereg()
    h = pre['files_sha256']['agents/prompts/allocator.md']
    return (f"the Claude allocator (model `{pre['runtime']['model']}`, prompt sha256 `{h[:16]}…` in "
            f"[audits/preregistration.json](audits/preregistration.json))")


def alloc_row(pre=None):
    return (f"{ROW_ALLOC} {allocator_id(pre)[4:].replace('Claude allocator', 'A Claude agent', 1)} that splits new "
            f"capital among licensed agents. The contract refuses anything else | Capital decisions by an agent, within "
            f"limits set by the rule |")


def e1_phrase(e1=None):
    """g4 D1(c): E1's window, from eval/results/E1.json."""
    f = ROOT / 'eval' / 'results' / 'E1.json'
    e1 = e1 if e1 is not None else (json.loads(f.read_text()) if f.exists() else None)
    if not e1:
        return None
    w = e1['window']
    return (f"the pre-registered evaluation E1 checked the {e1['swaps']} swaps in its window, blocks "
            f"{w['fromBlock']:,} to {w['toBlock']:,} ({e1['withinThreshold']} within its threshold, {e1['foreign']} "
            f"from a foreign sender; [eval/results/E1.json](eval/results/E1.json)); later swaps are outside that window")


def clock_phrase(dep=None):
    """g4 D1(g): the clock's HBAR and the deploy commit, from audits/gf/deploy.json."""
    f = ROOT / 'audits' / 'gf' / 'deploy.json'
    dep = dep if dep is not None else (json.loads(f.read_text()) if f.exists() else None)
    if not dep or not dep.get('clockBudget'):
        return None
    cb = dep['clockBudget']
    out = (f"The Hedera scheduled clock (`{dep['addresses']['clock']}`) was funded with {cb['hbar']:.2f} HBAR to pay "
           f"for its own checks ([audits/gf/deploy.json](audits/gf/deploy.json)). ")
    if cb.get('unrecoverable'):
        out += "The clock has no withdraw function, so that HBAR cannot be recovered. "
    out += (f"Its scheduled checks continue past the fund's `END_TIME` ({dep['inputs']['END_TIME_utc']}) while the balance "
            f"lasts. The Hedera contracts were deployed from commit `{dep['commit'][:7]}`.")
    return out


def runend_line(now=None, end=None):
    """g4 D1(i): the run's end and what each status means afterwards; switches at END_TIME."""
    end = end or run_end()
    tail = ("on Hedera, an agent that is neither quarantined nor void reads LAPSED (reason: the run ended), and no new "
            "breach can be latched; a QUARANTINED or VOID licence stays as it is. On Ethereum, a QUARANTINED licence "
            "stays QUARANTINED.")
    if ended(now, end):
        return (f"**The run has ended.** Both runs ended at {end}: the Hedera fund's immutable `END_TIME` "
                f"([audits/gf/deploy.json](audits/gf/deploy.json)), which the pre-registration also sets as the end of "
                f"the Sepolia run. Since then, " + tail)
    return (f"**The run ends at {end}:** the Hedera fund's immutable `END_TIME` "
            f"([audits/gf/deploy.json](audits/gf/deploy.json)), which the pre-registration also sets as the end of the "
            f"Sepolia run. From then on, " + tail)


def lookup_block(lk=None, qrec=None, gh=None, now=None, end=None):
    """g4 D1(d): Example 1, the real kestrel.warrantine.eth lookup, and the live case for "try to quarantine". It
    switches at END_TIME, and says so when no agent is ACTIVE (d1-r1 M2); it never drops the paragraph."""
    if lk is None:
        import lookup_evidence
        lk = lookup_evidence.load('kestrel')
    if not lk:
        return None
    end = end or run_end()
    qrec = qrec if qrec is not None else qrecord()
    qa = next((a for a in (qrec or {}).get('agents', []) if a['agent'] == lk['label']), None)
    w = max(len(k) for k in lk['records'])
    lines = [f"**1. A quarantined agent.** `{lk['name']}` provided liquidity on a test ETH/USDC pair on Ethereum "
             f"Sepolia. Its record, read through the ENS Universal Resolver at block {lk['block']:,} "
             f"([audits/g2/lookup-{lk['label']}.json](audits/g2/lookup-{lk['label']}.json)):", '', '```',
             f"{lk['name']}    read at Sepolia block {lk['block']:,}"]
    lines += [f"  {k.ljust(w)}  {v}" for k, v in lk['records'].items()]
    lines += ['```', '']
    r = lk['records']
    nb, mx = r['warrant.breaches'].split('/')[:2]
    units = [f"`warrant.breaches` is the breaches counted against the limit ({nb} of {mx})"]
    if '/' in r.get('warrant.bond', ''):  # d1-r1 m8: the units, and each value against its limit, derived
        b, mb = (int(x) for x in r['warrant.bond'].split(';')[0].split('/')[:2])
        units.append(f"`warrant.bond` is the bond against its minimum, in vault-share wei "
                     f"({'at or above' if b >= mb else 'below'} the minimum)")
    if '/' in r.get('warrant.bondBurned', ''):  # d1-r2 m-a: a lower bound while lag > 0 (WarrantResolver)
        u, mu = (int(x) for x in r['warrant.bondBurned'].split(';')[0].split('/')[:2])
        lag = re.search(r'lag=(\d+)', r['warrant.bondBurned'])
        lag = int(lag.group(1)) if lag else 0
        if lag == 0:
            units.append(f"`warrant.bondBurned` is the bond burned against its maximum, in the same unit "
                         f"({'within' if u <= mu else 'past'} the maximum)")
        else:
            units.append(f"`warrant.bondBurned` is a lower bound on the bond burned, against its maximum, in the "
                         f"same unit: at least that much has burned (lag = {lag} unsynced epochs)"
                         + (", already past the maximum" if u > mu else ''))
    lines.append('; '.join(units) + '.')
    lines.append('')
    if qa:
        lines.append(f"The licence was pulled in block {qa['block']:,} (tx `{qa['tx']}`), on the vault's own breach "
                     f"record. The same transaction wrote the ERC-8004 Validation response of 0 "
                     f"([audits/quarantine/sepolia.json](audits/quarantine/sepolia.json)).")
        lines.append('')
    sep = {c['name'] for c in fleet()['sepolia']['curators']}
    qd = {a['agent'] for a in (qrec or {}).get('agents', [])}
    all_q = bool(sep) and sep <= qd
    if ended(now, end):
        lines.append((f"The run ended at {end}. No agent is ACTIVE: every Ethereum agent ("
                      + ', '.join(f'`{x}`' for x in sorted(sep)) + ") is QUARANTINED, and " if all_q
                      else f"The run ended at {end}. ")
                     + "on Hedera an agent with no latch that is not void reads LAPSED (the run ended); a "
                       "`quarantine` call on an agent with no latch reverts with `NotBreached`.")
        return '\n'.join(lines)
    if not all_q:
        lines.append("A `quarantine` call on an Ethereum agent with no proven breach reverts with `NotBreached`, and "
                     "the licence stands.")
        return '\n'.join(lines)
    f = ROOT / 'audits' / 'gf' / 'gh.json'
    gh = gh if gh is not None else (json.loads(f.read_text()) if f.exists() else {})
    rr = [x for x in gh.get('scheduledRuns') or [] if x.get('checkpointRan') and x.get('checked')]
    act = [x for x in (rr[-1]['checked'] if rr else []) if x['status'] == 1]
    if act:
        nm = {c['agentId']: c['name'] for c in fleet()['hedera']['curators']}
        a0 = act[0]
        lines.append(f"No Ethereum agent is ACTIVE, so the live case for \"try to quarantine\" is on Hedera: "
                     f"`{nm.get(a0['agentId'], a0['agentId'])}` (agent {a0['agentId']}) read ACTIVE at the "
                     f"scheduled check of {rr[-1]['utc']} ([audits/gf/gh.json](audits/gf/gh.json)). Before the run "
                     f"ends at {end}, a `quarantine` call on it reverts with `NotBreached` unless a check has latched "
                     f"a breach or its heartbeat is late, and the licence stands.")
    else:
        lines.append("No Ethereum agent is ACTIVE, and no Hedera agent read ACTIVE at the last recorded scheduled check"
                     + (f" ({rr[-1]['utc']}; [audits/gf/gh.json](audits/gf/gh.json))" if rr else '') + '.')
    return '\n'.join(lines)


def blocks(now=None):
    """The marked spans: `<!-- status:KEY -->`...`<!-- /status:KEY -->`, per file."""
    end = run_end()
    rd = {'runend': runend_line(now, end)}
    lb = lookup_block(now=now, end=end)
    if lb:
        rd['lookup'] = lb
    e1 = e1_phrase()
    if e1:
        rd['e1'] = e1
    ds = {}
    if e1:
        ds['e1'] = e1
    cp = clock_phrase()
    if cp:
        ds['clock'] = cp
    return {README: rd, DISCLOSURE: ds}


def apply_blocks(text, want, name='README.md'):
    for k, body in want.items():
        pat = re.compile(r'(<!-- status:%s -->)(.*?)(<!-- /status:%s -->)' % (re.escape(k), re.escape(k)), re.S)
        found = pat.findall(text)
        if len(found) != 1:
            sys.exit(f'refused: {name} has {len(found)} marked spans {k!r}')
        multi = '\n' in found[0][1]
        text = pat.sub(lambda m: m.group(1) + ('\n' + body + '\n' if multi else body) + m.group(3), text)
    return text


def rows(now=None):
    rs = runs()
    end, qrec = run_end(), qrecord()
    fin = ended(now, end)
    cells = [curator_cell(c, rs, now, qrec, end) for c in fleet()['sepolia']['curators']]
    kinds = {k for _, k in cells}
    badge = '✅' if 'tx' in kinds else '🟨' if kinds & {'running', 'built', 'ended'} else '🟦'
    cur = f'{ROW_CURATORS} {badge} ' + '<br>'.join(t for t, _ in cells) + ' |'
    rw = upto(rs, now, end)
    swaps = sum(1 for r in rw if r.get('purpose') == 'mirror swap' and r.get('status') == 'ok')
    keeper = sum(1 for r in rw if r.get('purpose', '').startswith('keeper ') and r.get('status') == 'ok')
    st = last_start('mirror')
    total = (f'{swaps} mirror swaps and {keeper} keeper calls '
             + ('in total, from its first record ' if fin else 'recorded in total ') + '(the keeper refreshes each vault hook\'s reference)')
    ph, k = life('mirror', st, now, end, '; counted up to the end time over the whole run') if st else ('stopped', 'built')
    tl = after_end('mirror', now, end)
    total += f'; {tl}' if tl else ''
    if k in ('running', 'ended'):
        mir = f'{ROW_MIRROR} {"✅" if swaps else "🟨"} {ph[len("`mirror` "):]}: {total} |'
    else:
        mir = f'{ROW_MIRROR} 🟨 stopped: {total} |'
    out = {ROW_MIRROR: mir, ROW_CURATORS: cur, ROW_HAGENTS: hagents_row(rs, None, now, end), ROW_ALLOC: alloc_row()}
    res = resolver_row()
    if res:
        out[ROW_RESOLVER] = res
    reg = registry_row(None, rs, qrec)
    if reg:
        out[ROW_REGISTRY] = reg
    hf = hfund_row()
    if hf:
        out[ROW_HFUND] = hf
    return out


def apply(text, want):
    lines = text.split('\n')
    for prefix, row in want.items():
        idx = [i for i, l in enumerate(lines) if l.startswith(prefix)]
        if len(idx) != 1:
            sys.exit(f'refused: README has {len(idx)} rows starting {prefix!r}')
        lines[idx[0]] = row
    return '\n'.join(lines)


def selftest_registry_row():
    d = {'address': '0xR', 'deploy_tx': '0xd', 'agents': {'kestrel': {'agentId': 7, 'bind_tx': '0xb1'},
                                                         'magpie': {'agentId': 8, 'bind_tx': '0xb2'}}}
    ok = lambda p, t: {'purpose': p, 'tx': t, 'status': 'ok'}
    assert registry_row(d, []) is None, 'no recorded deploy: no row'
    assert registry_row(None or {}, [ok('003 WarrantRegistry deploy', '0xd')]) is None
    r = registry_row(d, [ok('003 WarrantRegistry deploy', '0xd'), ok('003 kestrel bind', '0xb1'),
                         dict(ok('003 magpie bind', '0xb2'), status='pending')])
    assert '✅' in r and '1 agent bound' in r and 'kestrel' in r and 'magpie' not in r, r


def selftest_hfund_row():
    dep = {'addresses': {'fund': '0xF', 'venue': '0xV', 'clock': '0xC'},
           'clockRun': {'result': 'SUCCESS', 'transaction_id': '0.0.1-2-3'}}
    assert hfund_row({}, {}, {}) is None, 'no deploy: no row'
    assert 'first scheduled check ran on its own (Hedera transaction `0.0.1-2-3`' in hfund_row(dep, {}, {})
    run0 = {'hash': '0x' + 'a' * 64, 'allocated': [], 'utc': 'T0', 'block': 1, 'checkpointRan': True}
    run1 = {'hash': '0x' + 'b' * 64, 'utc': '2026-12-05T10:09:01Z', 'block': 43_958_198, 'checkpointRan': True,
            'allocated': [{'agentId': 320, 'usd': 10_000_000}, {'agentId': 321, 'usd': 9_999_000}],
            'basis': {'weightsBps': [3334, 3333, 3333], 'weightsFrom': {'tx': '0x' + 'c' * 64}, 'base': 30_000_000}}
    failed = {'hash': '0x' + 'd' * 64, 'allocated': [], 'utc': 'T', 'block': 0, 'checkpointRan': False}
    gh = {'agentIds': [320, 321, 322], 'cap': 10_000_000, 'utc': 'U1', 'scheduledRuns': [failed, run0, run1]}
    r = hfund_row(dep, gh, {320: 'heron', 321: 'plover'})
    assert '2 scheduled checks ran on their own by U1' in r and 'first in tx `0xaaaaaaaa…`' in r, r  # ghe-1, ghe-3
    assert "of 30 tUSD, each agent's share capped at 10 tUSD" in r, r  # ghe-2: heron's 10.002 capped at 10
    gh['cap'], run1['allocated'] = 20_000_000, [{'agentId': 320, 'usd': 10_002_000}]
    assert 'capped' not in hfund_row(dep, gh, {}), 'no cap clause when no share was capped'
    gh['cap'], run1['allocated'] = 10_000_000, [{'agentId': 320, 'usd': 10_000_000}, {'agentId': 321, 'usd': 9_999_000}]
    assert '19.999 tUSD' in r and '3334/3333/3333 bps' in r and '`heron` 10, `plover` 9.999 tUSD' in r, r
    assert 'block 43,958,198' in r and '`0xcccccccc…`' in r, r
    r = hfund_row(dep, {'agentIds': [320], 'utc': 'U', 'scheduledRuns': [run0]}, {})
    assert '1 scheduled check ran' in r and 'allocation' not in r, 'no allocation claimed without an Allocated event'


def selftest_d1():
    """g4 D1: each derived phrase, with a positive control beside each refusal or switch."""
    import subprocess
    # the vault error names are Touchstone's own selectors
    for sel, nm in VAULT_ERRORS.items():
        got = subprocess.run(['cast', 'sig', nm.strip('`') + '()'], capture_output=True, text=True).stdout.strip()
        assert got == sel, (nm, got)
    assert vault_error('reverted, data: "0x8d18b2bf"') == '`MaxCharge`'
    assert vault_error('reverted, data: "0x12345678"') == '`0x12345678`' and vault_error('timeout') == 'another error'
    # (e) the cause: only re-centres before the quarantine block; sent ones counted; errors kept
    ent = [{'kind': 'ask', 'block': 5, 'decision': {'action': 'setPositions'}, 'sent': False,
            'error': 'data: "0x8d18b2bf"'},
           {'kind': 'ask', 'block': 6, 'decision': {'action': 'setPositions'}, 'sent': False, 'error': 'data: "0xeb1967ad"'},
           {'kind': 'ask', 'block': 7, 'decision': {'action': 'noop'}},
           {'kind': 'ask', 'block': 20, 'decision': {'action': 'setPositions'}, 'sent': False, 'error': 'data: "0x8d18b2bf"'},
           {'kind': 'error'}, {'kind': 'error'}]
    t = cause('k', ent, 10, 0.5)
    assert 'chose 2 re-centres' in t and '1 with `MaxCharge` (the curator\'s pre-registered backstop: 0.5%' in t, t
    assert '1 with `BadMode`' in t and '; 0 sent' in t and '2 error entries (2 other errors (see the log))' in t, t
    assert "pre-registered backstop: 0.5% of the vault's NAV₀, which the vault enforces" in t, t
    ent[0]['sent'] = True
    t = cause('k', ent, 10, 0.5)
    assert '; 1 sent' in t and 'refused 1 with `BadMode`' in t and 'MaxCharge' not in t, t  # control: a sent one
    # (i) the run end: running before END_TIME carries its start time; from END_TIME it says ended
    end = '2026-12-06T10:00:00Z'
    st = {'utc': '2026-12-05T08:00:00Z', 'boundTo': '004'}
    assert runend_line(utc_ts(end) - 1, end).startswith('**The run ends at ' + end)
    assert runend_line(utc_ts(end), end).startswith('**The run has ended.**') and 'LAPSED' in runend_line(utc_ts(end), end)
    assert run_end() == end  # the deployed input equals both pre-registered ends
    # (j) the registry's quarantine clause only from a 0 response read back
    d = {'address': '0xR', 'deploy_tx': '0xd', 'agents': {'kestrel': {'agentId': 7, 'bind_tx': '0xb1'}}}
    rs = [{'purpose': '003 WarrantRegistry deploy', 'tx': '0xd', 'status': 'ok'},
          {'purpose': '003 kestrel bind', 'tx': '0xb1', 'status': 'ok'}]
    q = {'tag': 'warrant:v1', 'readingBlock': 12, 'agents': [{'agent': 'kestrel', 'block': 9, 'tx': '0x' + 'e' * 64,
                                         'status': {'response': 0, 'block': 12}}]}
    r = registry_row(d, rs, q)
    assert 'quarantined: `kestrel` in block 9' in r and 'on Ethereum Sepolia' in r and 'block 12' in r, r
    try:
        registry_row(d, rs, dict(q, readingBlock=13))
        raise AssertionError('m4: a status block that is not readingBlock must be refused')
    except SystemExit:
        pass
    q['agents'][0]['status']['response'] = 100
    assert 'quarantined' not in registry_row(d, rs, q) and 'Ethereum Sepolia' not in registry_row(d, rs, q)
    # (d), (e) the resolver row
    nm = {'ok': True, 'resolver': '0xS', 'verifiedAtBlock': 3, 'names': [{'name': 'kestrel.warrantine.eth'}]}
    lk = {'label': 'kestrel', 'name': 'kestrel.warrantine.eth', 'block': 4, 'records': {'warrant': 'QUARANTINED/BREACHES;since=9'}}
    r = resolver_row(nm, lk)
    assert '✅' in r and 'block 3' in r and '`QUARANTINED/BREACHES;since=9`' in r and 'block 4' in r, r
    assert resolver_row(dict(nm, ok=False), lk) is None, 'an unverified names record: no row'
    # (c) E1's window
    e = e1_phrase({'swaps': 4, 'withinThreshold': 4, 'foreign': 0, 'window': {'fromBlock': 1000, 'toBlock': 2000}})
    assert 'blocks 1,000 to 2,000' in e and '4 swaps' in e and 'outside that window' in e, e
    # (g) the clock: "cannot be recovered" only when the deploy record says so
    dep = {'addresses': {'clock': '0xC'}, 'commit': '7b6f0f9abc', 'inputs': {'END_TIME_utc': end},
           'clockBudget': {'hbar': 148.928, 'unrecoverable': True}}
    c = clock_phrase(dep)
    assert '148.93 HBAR' in c and 'cannot be recovered' in c and '`7b6f0f9`' in c and end in c, c
    dep['clockBudget']['unrecoverable'] = False
    assert 'cannot be recovered' not in clock_phrase(dep)
    # marked spans: exactly one per key; an inline span stays inline, a block span keeps its lines
    txt = 'a <!-- status:x -->old<!-- /status:x --> b\n<!-- status:y -->\nold\n<!-- /status:y -->\n'
    out = apply_blocks(txt, {'x': 'N', 'y': 'M'})
    assert out == 'a <!-- status:x -->N<!-- /status:x --> b\n<!-- status:y -->\nM\n<!-- /status:y -->\n', out
    for bad in ('no span', txt + txt):
        try:
            apply_blocks(bad, {'x': 'N'})
            raise AssertionError('a missing or doubled span must be refused')
        except SystemExit:
            pass
    # (h) the equal split is quoted from the allocator's ask that sent the weights
    dep2 = {'addresses': {'fund': '0xF', 'venue': '0xV', 'clock': '0xC'}}
    run1 = {'hash': '0x' + 'b' * 64, 'utc': 'U', 'block': 1, 'checkpointRan': True,
            'allocated': [{'agentId': 320, 'usd': 10_000_000}],
            'basis': {'weightsBps': [3334, 3333, 3333], 'weightsFrom': {'tx': '0xAB'}, 'base': 30_000_000}}
    gh = {'agentIds': [320, 321, 322], 'cap': 10_000_000, 'utc': 'U', 'scheduledRuns': [run1]}
    al = [{'kind': 'ask', 'tx': '0xab', 'statedReason': 'equal | split'}, {'kind': 'ask', 'tx': '0xcd', 'statedReason': 'no'}]
    r = hfund_row(dep2, gh, {}, al)
    assert 'equal split (to 1 bp); the allocator\'s stated reason: "equal \\| split"' in r, r
    run1['basis']['weightsBps'] = [0, 10000, 0]
    r = hfund_row(dep2, gh, {}, al)
    assert 'equal split' not in r and 'stated reason for these weights' in r, r
    assert 'stated reason' not in hfund_row(dep2, gh, {}, [al[1]]), 'no quote without the ask that sent the weights'
    # (d) Example 1: the "try to quarantine" case moves to Hedera only when no Ethereum agent is unquarantined
    lk = {'label': 'kestrel', 'name': 'kestrel.warrantine.eth', 'block': 4,
          'records': {'warrant': 'QUARANTINED/BREACHES;since=9', 'warrant.breaches': '23/2'}}
    qa = lambda n: {'agent': n, 'block': 9, 'tx': '0x' + 'e' * 64}
    ghx = {'scheduledRuns': [{'checkpointRan': True, 'utc': 'T9', 'block': 1, 'checked': [{'agentId': 320, 'status': 1}]}]}
    both = {'agents': [qa(c['name']) for c in fleet()['sepolia']['curators']]}
    b = lookup_block(lk, both, ghx)
    before, after = utc_ts(end) - 1, utc_ts(end)
    b = lookup_block(lk, both, ghx, before, end)
    assert 'No Ethereum agent is ACTIVE' in b and 'scheduled check of T9' in b and '(23 of 2)' in b, b
    assert 'Before the run ends at ' + end in b, b
    b = lookup_block(lk, {'agents': [qa('kestrel')]}, ghx, before, end)
    assert 'No Ethereum agent' not in b and 'with no proven breach reverts' in b, 'control: one still unquarantined'
    b = lookup_block(lk, both, ghx, after, end)  # d1-r1 M2: from END_TIME, says so; no live ACTIVE case
    assert 'The run ended at ' + end + '. No agent is ACTIVE: every Ethereum agent' in b and 'heron' not in b, b
    b = lookup_block(lk, {'agents': [qa('kestrel')]}, ghx, after, end)
    assert 'No agent is ACTIVE' not in b and 'The run ended at' in b, 'control: an unquarantined Ethereum agent'
    ghx['scheduledRuns'][0]['checked'][0]['status'] = 4
    b = lookup_block(lk, both, ghx, before, end)
    assert 'try to quarantine' not in b and 'no Hedera agent read ACTIVE at the last recorded scheduled check (T9' in b, b
    lk2 = dict(lk, records=dict(lk['records'], **{'warrant.bond': '5/10', 'warrant.bondBurned': '1/2;lag=0'}))
    b = lookup_block(lk2, both, ghx, before, end)
    assert 'vault-share wei (below the minimum)' in b and '(within the maximum)' in b, b  # m8
    lk2['records']['warrant.bond'], lk2['records']['warrant.bondBurned'] = '10/10', '3/2;lag=0'
    b = lookup_block(lk2, both, ghx, before, end)
    assert '(at or above the minimum)' in b and '(past the maximum)' in b, b
    # d1-r1 M1: from END_TIME, a stop before it is honoured, and a start counts only if its liveness reached it
    global LOGS, ALIVE_TS
    lg, at = LOGS, ALIVE_TS
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        LOGS = pathlib.Path(d)
        st0 = {'utc': '2026-12-05T08:00:00Z', 'kind': 'start', 'dry': False, 'boundTo': '004'}
        wr = lambda es: (LOGS / 'h.jsonl').write_text('\n'.join(json.dumps(e) for e in es) + '\n')
        wr([st0, {'utc': '2026-12-05T20:00:00Z', 'kind': 'stopped'}])
        ALIVE_TS = lambda n: after + 100  # noqa: E731
        t = life('h', st0, after, end)[0]
        assert 'until it stopped at 2026-12-05T20:00:00Z, before the run ended' in t, t
        wr([st0, {'utc': '2026-12-06T11:00:00Z', 'kind': 'stopped'}])  # a stop after END_TIME
        t = life('h', st0, after + 7200, end)[0]
        assert t.endswith('asked until the end time, ' + end) and 'stopped' not in t, t  # control
        assert after_end('h', after + 7200, end) == 'the process stopped at 2026-12-06T11:00:00Z', 'r1: the stop is named'
        ALIVE_TS = lambda n: utc_ts('2026-12-05T21:00:00Z')  # noqa: E731  died before END_TIME
        t = life('h', st0, after, end)[0]
        assert 'its last liveness record is from 2026-12-05T21:00:00Z, before the run ended' in t, t
        ALIVE_TS = lambda n: None  # noqa: E731
        assert 'last liveness record is from 2026-12-05T08:00:00Z' in life('h', st0, after, end)[0]
        wr([{'utc': '2026-12-06T11:00:00Z', 'kind': 'start', 'dry': False}])
        assert 'had not started when the run ended' in life('h', st0, after + 7200, end)[0]
    LOGS, ALIVE_TS = lg, at
    # d1-r2 m-a: bondBurned with lag > 0 is a lower bound; "within" only at lag 0
    lk3 = dict(lk, records=dict(lk['records'], **{'warrant.bond': '10/10', 'warrant.bondBurned': '1/2;lag=3'}))
    b = lookup_block(lk3, both, ghx, before, end)
    assert 'lower bound' in b and 'lag = 3 unsynced epochs' in b and 'within the maximum' not in b, b
    lk3['records']['warrant.bondBurned'] = '1/2;lag=0'
    assert '(within the maximum)' in lookup_block(lk3, both, ghx, before, end), 'control: lag 0'
    # d1-r2 m-b: after END_TIME, LAPSED only for an agent with no latch that is not void
    b = lookup_block(lk, both, ghx, after, end)
    assert 'no latch that is not void reads LAPSED' in b and 'no latch reads LAPSED' not in b, b
    # d1-r2 m-c: from END_TIME, the asks are counted from the start the sentence names
    with tempfile.TemporaryDirectory() as d:
        LOGS = pathlib.Path(d)
        es = [{'utc': '2026-12-05T08:00:00Z', 'kind': 'start', 'dry': False, 'boundTo': '003'},
              {'utc': '2026-12-05T09:00:00Z', 'kind': 'ask'}, {'utc': '2026-12-05T10:00:00Z', 'kind': 'ask'},
              {'utc': '2026-12-06T11:00:00Z', 'kind': 'start', 'dry': False, 'boundTo': '003'},
              {'utc': '2026-12-06T11:10:00Z', 'kind': 'ask'}]
        (LOGS / 'k.jsonl').write_text('\n'.join(json.dumps(e) for e in es) + '\n')
        ALIVE_TS = lambda n: None  # noqa: E731
        t = curator_cell({'name': 'k', 'vault': '0x1'}, [], after + 7200, None, end, 0.5)[0]
        assert 'started at 2026-12-05T08:00:00Z' in t and '2 asks from that start to the end time (2 in' in t, t
        t = curator_cell({'name': 'k', 'vault': '0x1'}, [], before - 100, None, end, 0.5)[0]
        assert '1 ask since that start (3 in' in t, 'control: before END_TIME the latest start'
    LOGS, ALIVE_TS = lg, at
    # r1 B1/B2: a record after END_TIME is not counted, and the row says the process kept running or when it stopped
    assert len(upto([{'utc': end}, {'utc': '2026-12-06T10:00:01Z'}, {}], after + 9, end)) == 2
    assert len(upto([{'utc': end}, {'utc': '2026-12-06T10:00:01Z'}], before, end)) == 2, 'control: before END_TIME'
    with tempfile.TemporaryDirectory() as d:
        LOGS = pathlib.Path(d)
        es = [{'utc': '2026-12-05T08:00:00Z', 'kind': 'start', 'dry': False, 'boundTo': '003'},
              {'utc': '2026-12-06T09:00:00Z', 'kind': 'ask'}, {'utc': end, 'kind': 'ask'},
              {'utc': '2026-12-06T10:30:00Z', 'kind': 'ask'}, {'utc': '2026-12-06T10:31:00Z', 'kind': 'error'}]
        wr = lambda es: (LOGS / 'k.jsonl').write_text('\n'.join(json.dumps(e) for e in es) + '\n')
        wr(es)
        ALIVE_TS = lambda n: after + 7000  # noqa: E731
        tx = [{'utc': '2026-12-06T10:30:00Z', 'purpose': 'k setPositions', 'status': 'ok'}]
        t = curator_cell({'name': 'k', 'vault': '0x1'}, tx, after + 7200, None, end, 0.5)[0]
        assert 'asked until the end time, ' + end in t and '2 asks from that start to the end time (2 in' in t, t
        assert '0 setPositions transactions' in t and 'the process kept running afterwards (its log has no `stopped` record after the end time); its later records are' in t, t
        wr(es + [{'utc': '2026-12-06T11:00:00Z', 'kind': 'stopped'}])
        t = curator_cell({'name': 'k', 'vault': '0x1'}, tx, after + 7200, None, end, 0.5)[0]
        assert 'the process stopped at 2026-12-06T11:00:00Z, and its records after the end time' in t, t
        wr(es[:3])
        ALIVE_TS = lambda n: after - 5  # noqa: E731
        t = curator_cell({'name': 'k', 'vault': '0x1'}, tx, after + 7200, None, end, 0.5)[0]
        assert 'kept running' not in t and 'stopped' not in t, 'control: nothing after END_TIME, no tail'
        t = curator_cell({'name': 'k', 'vault': '0x1'}, tx, before, None, end, 0.5)[0]
        assert '1 setPositions transaction' in t and 'since that start' in t, 'control: before END_TIME all counted'
    LOGS, ALIVE_TS = lg, at
    # spec §12: the allocator named with its model id and prompt hash, from the pre-registration
    pre = {'runtime': {'model': 'm-x'}, 'files_sha256': {'agents/prompts/allocator.md': 'ab' * 32}}
    a = allocator_id(pre)
    assert '`m-x`' in a and '`' + 'ab' * 8 + '…`' in a and 'preregistration.json' in a, a
    assert alloc_row(pre).startswith(ROW_ALLOC + ' A Claude agent (model `m-x`'), alloc_row(pre)
    assert allocator_id()  # the real record has both
    # m1: error classes
    assert error_class('cast block-number failed: x') == 'failed RPC reads' and error_class('model timeout') != 'failed RPC reads'
    t = cause('k', [{'kind': 'error', 'why': 'cast call failed'}, {'kind': 'error', 'why': 'claude exited 1'}], 10, 0.5)
    assert '2 error entries (1 failed RPC reads, 1 other errors (see the log))' in t, t
    # (i) the Hedera agents row: from END_TIME no agent is said to be running
    r = hagents_row([], ghx, utc_ts(end), end)
    assert 'running since' not in r and end in r, r
    r = hagents_row([], ghx, utc_ts(end) - 1, end)
    assert 'until the run ended' not in r and 'QUARANTINED' in r, r


def selftest():
    import tempfile
    selftest_registry_row()
    selftest_hfund_row()
    selftest_d1()
    global OUT, LOGS, PID_ALIVE
    o, l, pa = OUT, LOGS, PID_ALIVE
    PID_ALIVE = lambda a: True  # noqa: E731
    with tempfile.TemporaryDirectory() as d:
        OUT, LOGS = pathlib.Path(d) / 'out', pathlib.Path(d) / 'logs'
        OUT.mkdir(); LOGS.mkdir()
        # (e-m9) pid_alive: the pid in `.alive` is preferred over the pids file; malformed JSON falls back to the pids
        # file; a dead pid is not alive; the process must be this agent
        import os, subprocess
        me = subprocess.Popen(['sleep', '30'])  # a live process that is not an agent
        try:
            (OUT / 'pids').write_text(f'mirror {os.getpid()}\n')
            (OUT / 'mirror.alive').write_text(json.dumps({'ts': 1, 'pid': me.pid}))
            assert pid_alive('mirror') is False, 'the .alive pid wins over the pids file, and it is not the mirror'
            (OUT / 'mirror.alive').write_text('{"ts": 1, "pid"')  # truncated mid-write
            assert pid_alive('mirror') is False, 'falls back to the pids file (this python is not the mirror)'
            (OUT / 'mirror.alive').write_text(json.dumps({'ts': 1, 'pid': 'x'}))
            assert pid_alive('mirror') is False
        finally:
            me.kill(); me.wait()
        (OUT / 'mirror.alive').write_text(json.dumps({'ts': 1, 'pid': me.pid}))  # now dead
        assert pid_alive('mirror') is False
        fake = pathlib.Path(d) / 'agents' / 'mirror.py'  # a live process that IS the mirror, by its command line
        fake.parent.mkdir()
        fake.write_text('import time; time.sleep(30)')
        m = subprocess.Popen(['python3', str(fake)])
        try:
            (OUT / 'mirror.alive').write_text(json.dumps({'ts': 1, 'pid': m.pid}))
            assert pid_alive('mirror') is True, 'the pid in .alive runs agents/mirror.py'
            (OUT / 'mirror.alive').write_text('not json')
            (OUT / 'pids').write_text(f'mirror {m.pid}\n')
            assert pid_alive('mirror') is True, 'malformed .alive: the pids file is used'
        finally:
            m.kill(); m.wait()
        for f in ('mirror.alive', 'pids'):
            (OUT / f).unlink()
        now = utc_ts('2026-12-04T00:00:00Z')
        c = {'name': 'k', 'vault': '0x1'}
        # planned / deployed, never started
        assert curator_cell({'name': 'k', 'vault': None}, [], now)[1] == 'planned'
        assert curator_cell(c, [], now) == ('`k` vault deployed, not started', 'built')
        # a dry start does not count as a start
        (LOGS / 'k.jsonl').write_text(json.dumps({'utc': 'u0', 'kind': 'start', 'dry': True, 'boundTo': '001'}) + '\n')
        assert curator_cell(c, [], now)[1] == 'built'
        (LOGS / 'k.jsonl').write_text('\n'.join(json.dumps(e) for e in [
            {'utc': '2026-12-03T23:00:00Z', 'kind': 'start', 'dry': False, 'boundTo': '002'}, {'kind': 'ask'}, {'kind': 'ask'}]) + '\n')
        # fresh liveness -> running; stale -> stopped (status is never written from intent)
        (OUT / 'k.alive').write_text(json.dumps({'ts': now - 30}))
        t, k = curator_cell(c, [], now)
        assert k == 'running' and 'deviation 002' in t and '2 asks since' in t and '0 setPositions transactions' in t, t
        # a dry start after the real one, with a fresh liveness file: not running
        base = (LOGS / 'k.jsonl').read_text()
        (LOGS / 'k.jsonl').write_text(base + json.dumps({'utc': '2026-12-03T23:30:00Z', 'kind': 'start', 'dry': True}) + '\n')
        assert curator_cell(c, [], now)[1] == 'built', 'a dry run is not running'
        # a stop after the start, with a fresh liveness file: stopped
        (LOGS / 'k.jsonl').write_text(base + json.dumps({'utc': '2026-12-03T23:30:00Z', 'kind': 'stopped'}) + '\n')
        assert curator_cell(c, [], now)[1] == 'built', 'a stopped agent is not running'
        (LOGS / 'k.jsonl').write_text(base)
        # a liveness file older than the start (left from an earlier run): not running
        (OUT / 'k.alive').write_text(json.dumps({'ts': utc_ts('2026-12-03T22:59:00Z')}))
        assert curator_cell(c, [], utc_ts('2026-12-03T23:01:00Z'))[1] == 'built'
        # no live process (a --once run that exited): not running
        (OUT / 'k.alive').write_text(json.dumps({'ts': now - 30}))
        PID_ALIVE = lambda a: False  # noqa: E731
        assert curator_cell(c, [], now)[1] == 'built', 'no live pid: not running'
        PID_ALIVE = lambda a: True  # noqa: E731
        # asks before the latest start are counted in the log total, not since the start
        (LOGS / 'k.jsonl').write_text('\n'.join(json.dumps(e) for e in [{'kind': 'ask'},
            {'utc': '2026-12-03T23:00:00Z', 'kind': 'start', 'dry': False, 'boundTo': '002'}, {'kind': 'ask'}]) + '\n')
        t, k = curator_cell(c, [], now)
        assert '1 ask since that start (2 in' in t, t
        (OUT / 'k.alive').write_text(json.dumps({'ts': now - LIVE_S - 1}))
        assert curator_cell(c, [], now)[1] == 'built'
        # a FAILED transaction is not a curator transaction; an ok one makes the row ✅
        (OUT / 'k.alive').write_text(json.dumps({'ts': now}))
        assert curator_cell(c, [{'purpose': 'k setPositions', 'status': 'FAILED'}], now)[1] == 'running'
        assert curator_cell(c, [{'purpose': 'k setPositions', 'status': 'ok'}], now)[1] == 'tx'
        # the README rewrite touches exactly the named rows
        txt = 'a\n| Price mirror | x |\nb\n| Curator agents (Ethereum) | y |\nc'
        new = apply(txt, {ROW_MIRROR: '| Price mirror | X |', ROW_CURATORS: '| Curator agents (Ethereum) | Y |'})
        assert new == 'a\n| Price mirror | X |\nb\n| Curator agents (Ethereum) | Y |\nc', new
    OUT, LOGS, PID_ALIVE = o, l, pa
    print('status selftest OK')


def render(now=None):
    """{path: wanted text} for README.md and DISCLOSURE.md."""
    bl = blocks(now)
    out = {README: apply_blocks(apply(README.read_text(), rows(now)), bl[README], 'README.md')}
    if DISCLOSURE.exists():
        out[DISCLOSURE] = apply_blocks(DISCLOSURE.read_text(), bl[DISCLOSURE], 'DISCLOSURE.md')
    return out


if __name__ == '__main__':
    cmd = sys.argv[1:2]
    if cmd == ['publish']:
        print('published', publish())
    elif cmd == ['rows']:
        print('\n'.join(rows().values()))
        for p, b in blocks().items():
            for k, v in b.items():
                print(f'--- {p.name} {k}\n{v}')
    elif cmd == ['write']:
        publish()
        for p, t in render().items():
            p.write_text(t)
        print('\n'.join(rows().values()))
    elif cmd == ['check']:
        bad = [p.name for p, t in render().items() if t != p.read_text()]
        if bad:
            print(f'derived text differs from the derivation in {", ".join(bad)}:\n' + '\n'.join(rows().values()))
            sys.exit(1)
        print('status rows and blocks OK')
    elif cmd == ['--selftest']:
        selftest()
    else:
        print(__doc__)
