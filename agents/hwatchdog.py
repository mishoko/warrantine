#!/usr/bin/env python3
"""The Hedera watchdog (spec §5 watchdog, the 296 half): read-only; alerts, never restarts anything. A separate
process from `watchdog.py`, so the Sepolia watchdog stays byte-identical to its anchored hash.

  python3 agents/hwatchdog.py run [--once]

Every POLL seconds it checks, and alerts (output/agents/hwatchdog.jsonl, a macOS notification, stdout) on:
- liveness: each Hedera agent's `.alive` file older than LIVE_LIMIT;
- deciding: an `offline`, `skip` or `error` entry, an ask that did not complete, a heartbeat that was not sent, or no
  completed decision for longer than the agent's periodic interval plus one hour;
- heartbeat due: a book whose last heartbeat (or bind) is older than HEARTBEAT minus HEARTBEAT_WARN (before the
  fund's own lateness latch can fire);
- balances: every Hedera key against its floor (fleet.json `hedera.watch.floorsHbar`);
- the FundClock: its HBAR below the reserve for the next run (gasLimit x the live gas price: HSS prepays the full
  limit and refunds the rest) plus `budgetTicks` runs at `clockPerTickGas` x the live gas price (billing is gas
  used), and `nextCheck()`
  missed by more than NEXT_CHECK_GRACE (a 0 balance or a too-low limit stops the loop silently);
- licence events: any change of an agent's status or rule (the first sample is logged).
An alert notifies at most once per REPEAT seconds per subject; every occurrence is logged.
"""
import json, subprocess, sys, time, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import wt  # noqa: E402
import hfund  # noqa: E402
import hcurator  # noqa: E402

NAME = 'hwatchdog'
POLL, REPEAT = 60, 1800
LIVE_LIMIT = 1500  # one ask (300 s timeout), a trade and a heartbeat with their receipt waits, the 4-ask start check
HEARTBEAT_WARN = 3600
NEXT_CHECK_GRACE = 300
FILES = ('agents/hwatchdog.py', 'agents/hcurator.py', 'agents/hfund.py')
STATE = wt.OUT / f'{NAME}.state.json'
_last = {}


def alert(subject, msg, **kv):
    now = time.time()
    if now - _last.get(subject, 0) < REPEAT:
        wt.log(NAME, kind='alert', subject=subject, msg=msg, notified=False, **kv)
        return
    _last[subject] = now
    wt.log(NAME, kind='alert', subject=subject, msg=msg, notified=True, **kv)
    print(f'ALERT {subject}: {msg}', flush=True)
    safe = msg[:120].replace('"', "'").replace('\\', '/')
    subprocess.run(['osascript', '-e', f'display notification "{safe}" with title "Warrantine 296: {subject}"'],
                   capture_output=True)


# ------------------------------------------------------------------ pure rules (tested offline)

def clock_rules(balance_hbar, gas_limit, per_tick_gas, gas_price_tinybar, next_check, now, budget_ticks):
    """[(subject, message)] for the FundClock: below the reserve (HSS prepays the full gas limit of the next run and
    refunds the rest) plus budgetTicks runs at the measured gas per run (billing is gas used), or nextCheck missed."""
    out = []
    reserve, per_run = gas_limit * gas_price_tinybar / 1e8, per_tick_gas * gas_price_tinybar / 1e8
    if balance_hbar < reserve + per_run * budget_ticks:
        out.append(('clock:budget', f'FundClock holds {balance_hbar:.2f} HBAR, below the reserve {reserve:.2f} HBAR '
                                    f'(gasLimit {gas_limit}) + {budget_ticks} runs at {per_run:.2f} HBAR each '
                                    f'({per_tick_gas} gas x {gas_price_tinybar} tinybar)'))
    if next_check and now > next_check + NEXT_CHECK_GRACE:
        out.append(('clock:nextCheck', f'nextCheck {hfund.utc(next_check)} missed by {int(now - next_check)} s: '
                                       f'the scheduled loop has stopped'))
    return out


def balance_rules(balances, floors):
    return [(f'balance:{k}', f'{k} has {b:.3f} HBAR, below {floors[k]}') for k, b in balances.items() if b < floors[k]]


def heartbeat_rules(books, bind_times, heartbeat_s, now, end_time):
    """A book with shares whose heartbeat reference is older than HEARTBEAT - HEARTBEAT_WARN, before END_TIME."""
    out = []
    if now >= end_time:
        return out
    for aid, b in books.items():
        ref = max(b['lastHeartbeat'], bind_times.get(aid, 0))
        if b['shares'] and not (b['qBlock'] or b['voidAt']) and now - ref > heartbeat_s - HEARTBEAT_WARN:
            out.append((f'heartbeat:{aid}', f'agent {aid}: last heartbeat {int((now - ref) // 60)} min ago; '
                                            f'the latch fires after {heartbeat_s // 60} min'))
    return out


def status_rules(prev, cur):
    """(events, alerts): a baseline for a new agent, an alert for any change of (status, rule)."""
    ev, al = [], []
    for aid, v in cur.items():
        k = str(aid)
        if k not in prev:
            ev.append({'kind': 'licence-baseline', 'agentId': aid, 'value': v})
        elif prev[k] != v:
            ev.append({'kind': 'licence-event', 'agentId': aid, 'before': prev[k], 'after': v})
            al.append((f'licence:{aid}', f'agent {aid}: {prev[k]} -> {v}'))
        prev[k] = v
    return ev, al


def log_rules(name, lines, limit_s, alive, now):
    """The deciding checks over an agent's new log lines and its liveness file."""
    out = []
    for l in lines:
        e = json.loads(l)
        if e.get('kind') in ('offline', 'skip', 'error'):
            out.append((f'deciding:{name}:{e["kind"]}', f'{name}: {e["kind"]}: {str(e.get("why", ""))[:150]}'))
        elif e.get('kind') == 'ask':
            if not e.get('completed', True):
                out.append((f'deciding:{name}:incomplete', f'{name}: ask did not complete '
                                                           f'({str(e.get("guardrail") or e.get("error", ""))[:100]})'))
            hb = e.get('heartbeat')
            if hb is not None and not hb.get('sent') and hb.get('error'):
                out.append((f'heartbeat:{name}:unsent', f'{name}: heartbeat not sent: {hb["error"][:120]}'))
    if alive:
        last = alive.get('lastDecisionUtc')
        if last and now - wt_ts(last) > limit_s:
            out.append((f'deciding:{name}:stale', f'{name}: no completed decision for {int((now - wt_ts(last)) // 60)} min'))
    return out


def wt_ts(s):
    import datetime as dt
    return dt.datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc).timestamp()


# ------------------------------------------------------------------ the loop

def agents(h):
    p = h['params']
    out = {c['name']: (p['periodicHours'] + 1) * 3600 for c in h['curators']}
    out[h['allocator']['name']] = (p['allocatorPeriodicHours'] + 1) * 3600
    return out


def tick(h, a, prev):
    now, r = time.time(), hfund.Reader()
    w = h['watch']
    for n, lim in agents(h).items():
        f, al = wt.OUT / f'{n}.alive', None
        if not f.exists():
            alert(f'alive:{n}', f'{n} has never reported')
        else:
            al = json.loads(f.read_text())
            if now - al['ts'] > LIVE_LIMIT:
                alert(f'alive:{n}', f'{n} silent for {int(now - al["ts"])} s')
        lf = wt.OUT / f'{n}.jsonl'
        lines = lf.read_text().splitlines() if lf.exists() else []
        for s, m in log_rules(n, lines[prev['lines'].get(n, 0):], lim, al, now):
            alert(s, m)
        prev['lines'][n] = len(lines)
    bals = {k: r.balance_hbar(wt.address(k)) for k in w['floorsHbar']}
    for s, m in balance_rules(bals, w['floorsHbar']):
        alert(s, m)
    clock = h['clock']
    gp = int(wt.cast(hfund.CHAIN, 'gas-price')) // 10**10  # weibar -> tinybar per gas
    nc = wt.to_int(r.call(clock, 'nextCheck()(uint256)')[0])
    for s, m in clock_rules(r.balance_hbar(clock), h['clockGasLimit'], h['clockPerTickGas'], gp, nc, now, w['budgetTicks']):
        alert(s, m)
    books = {aid: hfund.read_book(r, a['fund'], aid) for aid in a['agentIds']}
    binds = {aid: wt.to_int(hfund._tuple(r.call(a['warrant'], TERMS, str(aid)))[1]) for aid in a['agentIds']}
    for s, m in heartbeat_rules(books, binds, h['params']['heartbeatHours'] * 3600, now, a['endTime']):
        alert(s, m)
    cur = {aid: [(x := hfund.read_status(r, a['warrant'], aid))['status'], x['rule']] for aid in a['agentIds']}
    ev, al = status_rules(prev['licence'], cur)
    for e in ev:
        wt.log(NAME, block=r.block, **e)
    for s, m in al:
        alert(s, m)


TERMS = 'terms(uint256)((address,uint64,uint32,address,uint64,uint16,uint32,uint64,uint32,bytes32,bytes32))'


def run(once):
    wt.load_env()
    h = hcurator.FLEET['hedera']
    if not h.get('fund') or not h.get('clock') or not h.get('clockGasLimit') or not h.get('clockPerTickGas') or not h.get('watch'):
        wt.refuse('hedera.fund, clock, clockGasLimit, clockPerTickGas or watch is not in fleet.json yet (deviation 004 fill)')
    hcurator.require_bound(FILES)
    bound = wt.check_binding()
    a = hfund.addresses(hfund.Reader(), h['fund'])
    prev = json.loads(STATE.read_text()) if STATE.exists() else {}
    prev.setdefault('lines', {})
    prev.setdefault('licence', {})
    wt.log(NAME, kind='start', boundTo=bound, fund=a['fund'], clock=h['clock'], resumedFrom=prev['lines'])
    while True:
        try:
            tick(h, a, prev)
        except (Exception, wt.Refused) as e:  # Refused is a SystemExit: caught, so one failed read never stops it
            alert('hwatchdog:error', wt.redact(str(e))[:200])
        tmp = STATE.with_suffix('.tmp')
        tmp.write_text(json.dumps(prev))
        tmp.replace(STATE)
        wt.beat(NAME)
        if once:
            return
        time.sleep(POLL)


if __name__ == '__main__':
    argv = sys.argv[1:]
    if argv[:1] == ['run']:
        run('--once' in argv)
    else:
        print(__doc__)
