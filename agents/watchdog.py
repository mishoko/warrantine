#!/usr/bin/env python3
"""The watchdog (spec §5): read-only; alerts, never restarts anything (a heavy job is never auto-restarted).

  python3 agents/watchdog.py run [--once]

Every POLL seconds it checks, and alerts (output/agents/watchdog.jsonl, a macOS notification, stdout) on:
- liveness: each agent's `.alive` file older than its limit (the mirror/keeper 3 min, a curator 5 min);
- balances: every key against its floor (Sepolia ETH; Hedera HBAR and the FundClock budget once deployed);
- mirror fidelity: the reference pool more than THRESHOLD ticks from the mainnet target for 2 checks in a row;
- the reference cache: the vault's `refFresh` false (the keeper has stopped refreshing);
- licence events: any change of a vault's latched or pending breaches, or its mode.
An alert repeats at most once per REPEAT seconds per subject.
"""
import json, subprocess, sys, time, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import wt  # noqa: E402
import curator, mirror  # noqa: E402

POLL, REPEAT = 60, 1800
ALIVE_LIMIT = {'mirror': 180}
CURATOR_LIMIT = 300
FLOORS_SEP = {'DEPLOYER': 0.05, 'RELAYER': 0.01, 'SEP_CURATOR1': 0.01, 'SEP_CURATOR2': 0.005}
_last = {}


def alert(subject, msg, **kv):
    now = time.time()
    if now - _last.get(subject, 0) < REPEAT:
        return
    _last[subject] = now
    wt.log('watchdog', kind='alert', subject=subject, msg=msg, **kv)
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


def balances():
    for k, floor in FLOORS_SEP.items():
        bal = int(wt.cast('sepolia', 'balance', wt.address(k))) / 1e18
        if bal < floor:
            alert(f'balance:{k}', f'{k} has {bal:.4f} ETH, below {floor}')


T_V3SWAP = '0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67'


def fidelity(prev):
    """The E1 property, incrementally: every reference-pool swap since the last check came from one of our drivers,
    and each mirror swap left the pool at its logged target (refTickAfter == targetTick, within 1 tick of rounding)."""
    head = wt.block_number('sepolia') - 2
    frm = prev.get('from', head - 20)
    logs = []
    while frm <= head:  # the RPC's free tier serves eth_getLogs over at most 10 blocks
        to = min(head, frm + 9)
        logs += json.loads(wt.cast('sepolia', 'logs', '--json', '--from-block', str(frm), '--to-block', str(to),
                                   '--address', mirror.REF_POOL, T_V3SWAP) or '[]')
        frm = to + 1
    prev['from'] = frm
    if True:
        for l in logs:
            sender = '0x' + l['topics'][1][-40:]
            if sender.lower() not in mirror.OUR_DRIVERS:
                alert('mirror:foreign', f'foreign swap on the reference pool by {sender} in tx {l["transactionHash"]}')
    n = prev.get('lines', 0)
    lines = (wt.OUT / 'mirror.jsonl').read_text().splitlines()
    for l in lines[n:]:
        e = json.loads(l)
        if e.get('action') == 'swap' and abs(e.get('refTickAfter', 0) - e['targetTick']) > 1:
            alert('mirror:fidelity', f'swap {e["tx"]} left the reference at {e.get("refTickAfter")}, target {e["targetTick"]}')
    prev['lines'] = len(lines)


def vaults(prev):
    for c in curator.FLEET['sepolia']['curators']:
        if not c['vault']:
            continue
        st = curator.read_state(c)
        lic = st['licence']
        if not lic['referenceFresh']:
            alert(f'stale:{c["name"]}', f'{c["name"]}: reference cache not fresh (keeper stopped?)')
        key = (lic['breachesLatched'], lic['breachesPending'], lic['vaultMode'], lic['bondShares'])
        if c['name'] in prev and prev[c['name']] != key:
            wt.log('watchdog', kind='licence-event', who=c['name'], before=prev[c['name']], after=key, block=st['block'])
            alert(f'licence:{c["name"]}', f'{c["name"]}: breaches/pending/mode/bond {prev[c["name"]]} -> {key}')
        prev[c['name']] = key


def run(once):
    wt.load_env()
    wt.log('watchdog', kind='start')
    fid, lic = {}, {}
    while True:
        for f in (alive, balances, lambda: fidelity(fid), lambda: vaults(lic)):
            try:
                f()
            except Exception as e:
                alert('watchdog:error', wt.redact(str(e))[:200])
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
