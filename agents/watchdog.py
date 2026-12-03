#!/usr/bin/env python3
"""The watchdog: read-only; alerts, never restarts anything (a heavy job is never auto-restarted).

  python3 agents/watchdog.py run [--once]

Every POLL seconds it checks, and alerts (output/agents/watchdog.jsonl, a macOS notification, stdout) on:
- liveness: each agent's `.alive` file older than its limit (the mirror/keeper 3 min, a curator 5 min);
- a curator alive but not deciding: an `offline`, `skip` or `error` entry, an ask that did not complete, or no
  completed decision for longer than `periodicHours` plus one hour;
- balances: every key against its floor (Sepolia ETH; Hedera HBAR and the FundClock budget once deployed);
- the E1 property, live: every swap on the reference pool is a recorded mirror swap (audits/runs.json), and each
  mirror swap left the pool at its logged target; the mirror's mainnet read keeps advancing; keeper and mirror
  errors in its log;
- the reference cache: the vault's `refFresh` false (the keeper has stopped refreshing);
- licence events: any change of a vault's latched or pending breaches, mode or bond (the first sample is logged).
An alert notifies at most once per REPEAT seconds per subject; every occurrence is logged.
"""
import json, subprocess, sys, time, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import wt  # noqa: E402
import curator, mirror  # noqa: E402

POLL, REPEAT = 60, 1800
ALIVE_LIMIT = {'mirror': 180}
CURATOR_LIMIT = 1500  # longer than one ask (300 s timeout) plus a receipt wait, and than the 4-ask start check
OUTSIDE_NO_ASK = 600  # reference outside the range this long with no ask: alert (a breach latches after ~46 min)
MAINNET_STALE = 300  # the mirror reads mainnet every 5 Sepolia blocks (~1 min); 5 min without a new block alerts
STATE = wt.OUT / 'watchdog.state.json'  # cursors survive a restart, so no gap between runs goes unchecked
FIRST_BLOCK = 12265813  # the pre-registration's anchor block: every reference-pool swap since is checked
FLOORS_SEP = {'DEPLOYER': 0.05, 'RELAYER': 0.01, 'SEP_CURATOR1': 0.01, 'SEP_CURATOR2': 0.005}
_last = {}


def alert(subject, msg, **kv):
    now = time.time()
    if now - _last.get(subject, 0) < REPEAT:
        wt.log('watchdog', kind='alert', subject=subject, msg=msg, notified=False, **kv)
        return
    _last[subject] = now
    wt.log('watchdog', kind='alert', subject=subject, msg=msg, notified=True, **kv)
    print(f'ALERT {subject}: {msg}', flush=True)
    safe = msg[:120].replace('"', "'").replace('\\', '/')
    subprocess.run(['osascript', '-e', f'display notification "{safe}" with title "Warrantine: {subject}"'],
                   capture_output=True)


def alive():
    names = dict(ALIVE_LIMIT)
    for c in curator.FLEET['sepolia']['curators']:
        if c['vault']:
            names[c['name']] = CURATOR_LIMIT
    for n, lim in names.items():
        f = wt.OUT / f'{n}.alive'
        if not f.exists():
            alert(f'alive:{n}', f'{n} has never reported')
            continue
        age = time.time() - json.loads(f.read_text())['ts']
        if age > lim:
            alert(f'alive:{n}', f'{n} silent for {int(age)} s')


def deciding(prev):
    """A curator that beats but cannot act: alerts on its log's offline/skip/error entries and incomplete asks, and
    on no completed decision for periodicHours + 1 h."""
    limit = (curator.FLEET['sepolia']['params']['periodicHours'] + 1) * 3600
    for c in curator.FLEET['sepolia']['curators']:
        if not c['vault']:
            continue
        n, f = c['name'], wt.OUT / f'{c["name"]}.jsonl'
        lines = f.read_text().splitlines() if f.exists() else []
        for l in lines[prev.get(n, 0):]:
            e = json.loads(l)
            if e.get('kind') in ('offline', 'skip', 'error'):
                alert(f'deciding:{n}:{e["kind"]}', f'{n}: {e["kind"]}: {e.get("why", "")[:150]}')
            elif e.get('kind') == 'ask' and not e.get('completed', True):
                alert(f'deciding:{n}:incomplete', f'{n}: ask did not complete ({e.get("guardrail") or e.get("error", "")[:100]})')
        prev[n] = len(lines)
        a = wt.OUT / f'{n}.alive'
        if a.exists():
            al = json.loads(a.read_text())
            starts = [json.loads(l)['utc'] for l in lines if '"kind": "start"' in l]
            last = al.get('lastDecisionUtc') or (starts[-1] if starts else None)  # never decided: since its start
            if last:
                age = time.time() - utc_ts(last)
                if age > limit:
                    alert(f'deciding:{n}:stale', f'{n}: no completed decision for {int(age // 60)} min')
            r = al.get('range') or [0, 0]
            if 'ref' in al and not (r[0] <= al['ref'] < r[1]) and time.time() - (al.get('lastAskTs') or 0) > OUTSIDE_NO_ASK:
                alert(f'deciding:{n}:outside', f'{n}: reference outside the range with no ask for over {OUTSIDE_NO_ASK // 60} min')


def utc_ts(s):
    import datetime as dt
    return dt.datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.timezone.utc).timestamp()


def balances():
    for k, floor in FLOORS_SEP.items():
        bal = int(wt.cast('sepolia', 'balance', wt.address(k))) / 1e18
        if bal < floor:
            alert(f'balance:{k}', f'{k} has {bal:.4f} ETH, below {floor}')


def mirror_txs():
    return {r['tx'].lower() for r in json.loads(wt.RUNS.read_text()) if r.get('purpose') == 'mirror swap'}


T_V3SWAP = '0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67'


def fidelity(prev):
    """The E1 property, incrementally: every reference-pool swap since the last check came from one of our drivers,
    and each mirror swap left the pool at its logged target (refTickAfter == targetTick, within 1 tick of rounding)."""
    head = wt.block_number('sepolia') - 2
    frm = prev.get('from', FIRST_BLOCK)
    known = mirror_txs()
    while frm <= head:  # the RPC's free tier serves eth_getLogs over at most 10 blocks
        to = min(head, frm + 9)
        logs = json.loads(wt.cast('sepolia', 'logs', '--json', '--from-block', str(frm), '--to-block', str(to),
                                  '--address', mirror.REF_POOL, T_V3SWAP) or '[]')
        for l in logs:
            if l['transactionHash'].lower() not in known:
                sender = '0x' + l['topics'][1][-40:]
                alert('mirror:foreign', f'a swap on the reference pool that is not a recorded mirror swap: '
                      f'{l["transactionHash"]} (via {sender})')
        frm = prev['from'] = to + 1  # advance per chunk: a failed call resumes here, not from the start
    n = prev.get('lines', 0)  # 0 on the first run: every logged mirror swap is checked
    lines = (wt.OUT / 'mirror.jsonl').read_text().splitlines()
    for l in lines[n:]:
        e = json.loads(l)
        if e.get('action') == 'swap' and abs(e.get('refTickAfter', 0) - e['targetTick']) > 1:
            alert('mirror:fidelity', f'swap {e["tx"]} left the reference at {e.get("refTickAfter")}, target {e["targetTick"]}')
        if e.get('kind') == 'keeper' and e.get('errors'):
            alert('keeper:errors', f'keeper calls failed: {json.dumps(e["errors"])[:150]}')
        if e.get('kind') in ('error', 'refused', 'keeper-error'):
            alert(f'mirror:{e["kind"]}', str(e.get('why', ''))[:150])
        if e.get('kind') == 'mirror' and e.get('mainnetBlock'):
            if e['mainnetBlock'] != prev.get('mainnetBlock'):
                prev['mainnetBlock'], prev['mainnetSeen'] = e['mainnetBlock'], utc_ts(e['utc'])
    prev['lines'] = len(lines)
    # the mirror's mainnet read must advance (a frozen read would log 'none' while mainnet moves)
    if prev.get('mainnetSeen') and time.time() - prev['mainnetSeen'] > MAINNET_STALE:
        alert('mirror:mainnet-stale', f'the mirror\'s mainnet block has not advanced for {int((time.time() - prev["mainnetSeen"]) // 60)} min')


def vaults(prev):
    for c in curator.FLEET['sepolia']['curators']:
        if not c['vault']:
            continue
        st = curator.read_state(c)
        lic = st['licence']
        if not lic['referenceFresh']:
            alert(f'stale:{c["name"]}', f'{c["name"]}: reference cache not fresh (keeper stopped?)')
        key = (lic['breachesLatched'], lic['breachesPending'], lic['vaultMode'], lic['bondShares'])
        if c['name'] not in prev:
            wt.log('watchdog', kind='licence-baseline', who=c['name'], value=key, block=st['block'])
        elif prev[c['name']] != key:
            wt.log('watchdog', kind='licence-event', who=c['name'], before=prev[c['name']], after=key, block=st['block'])
            alert(f'licence:{c["name"]}', f'{c["name"]}: breaches/pending/mode/bond {prev[c["name"]]} -> {key}')
        prev[c['name']] = key


def run(once):
    wt.load_env()
    bound = wt.check_binding()
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    fid, lic, dec = st.get('fidelity', {}), st.get('licence', {}), st.get('deciding', {})
    lic = {k: tuple(v) for k, v in lic.items()}
    wt.log('watchdog', kind='start', boundTo=bound, resumedFrom={'block': fid.get('from'), 'mirrorLines': fid.get('lines')})
    checks = {'alive': alive, 'deciding': lambda: deciding(dec), 'balances': balances,
              'fidelity': lambda: fidelity(fid), 'vaults': lambda: vaults(lic)}
    while True:
        for name, f in checks.items():
            try:
                f()
            except (Exception, wt.Refused) as e:  # Refused is a SystemExit: caught too, so one check never stops the rest
                alert(f'watchdog:error:{name}', wt.redact(str(e))[:200])
        tmp = STATE.with_suffix('.tmp')
        tmp.write_text(json.dumps({'fidelity': fid, 'licence': lic, 'deciding': dec}))
        tmp.replace(STATE)
        wt.beat('watchdog')
        if once:
            return
        time.sleep(POLL)


if __name__ == '__main__':
    a = sys.argv[1:]
    if a[:1] == ['run']:
        run('--once' in a)
    else:
        print(__doc__)
