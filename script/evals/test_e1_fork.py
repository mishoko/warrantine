#!/usr/bin/env python3
"""E1 attack test on an anvil fork of Sepolia (nothing is sent to Sepolia itself).

Positive control: over a window of the fork that holds real recorded mirror swaps, `e1.py run` passes.
Attack: on the same fork, two swaps the record does not list are made on the reference pool:
  A. our own relayer's RefDriver, called directly (an unrecorded relayer swap);
  B. a different RefDriver (the G0 one, owned by the deployer), funded by the token minter (a foreign swapper).
Then `e1.py run` over the same window must FAIL, name exactly A and B as foreign, and still pass every real swap.

The fork's RPC is the foundry.toml alias `sepolia`, so the provider URL never appears on a command line.
C. a relayer swap recorded like a mirror swap, but to the price of a mainnet block hours old (a stale-price replay):
   the pre-registered rule cannot see it; the declared freshness check must flag exactly it.
Writes output/e1/attacktest.json, and with --publish eval/results/E1-attacktest.json (fork transaction hashes are local
to the fork). Exit 0 = every attack is caught and the positive control passes.
"""
import json, os, pathlib, subprocess, sys, time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
sys.path.insert(0, str(ROOT / 'script' / 'evals'))
import wt  # noqa: E402
import e1  # noqa: E402

PORT = 8548
FORK = f'http://127.0.0.1:{PORT}'
G0_DRIVER = '0x5575C2ac8519faedBD7d5387E7a133Ca1020735f'  # owner = deployer (immutable)
MWETH = '0xE47C05E3c8013221508eAe78628DfCf623DC93fb'


def c(*a):
    r = subprocess.run(['cast', *a, '--rpc-url', FORK], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f'cast {a[0]}: {r.stderr.strip()[-300:]}')
    return r.stdout.strip()


def send_unlocked(frm, to, sig, *args):
    c('rpc', 'anvil_impersonateAccount', frm)
    c('rpc', 'anvil_setBalance', frm, '0x56BC75E2D63100000')
    out = json.loads(c('send', '--unlocked', '--from', frm, '--json', '--gas-limit', '3000000', to, sig, *args))
    assert int(out['status'], 16) == 1, out
    return out['transactionHash'].lower()


def e1_run(frm, to, out, runs=None):
    extra = ['--runs', str(runs)] if runs else []
    r = subprocess.run([sys.executable, str(ROOT / 'script' / 'evals' / 'e1.py'), 'run', '--rpc', FORK, '--from', str(frm),
                        '--to', str(to), '--out', str(out), *extra], capture_output=True, text=True, cwd=ROOT)
    return r.returncode, json.loads(out.read_text())


def main():
    wt.load_env()
    if subprocess.run(['pgrep', '-f', f'anvil.*--port {PORT}'], capture_output=True).returncode == 0:
        wt.refuse(f'an anvil already listens on {PORT}')
    env = {**os.environ}
    a = subprocess.Popen(['anvil', '-f', 'sepolia', '--port', str(PORT), '--silent', '--chain-id', '11155111'],
                         cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    tmp = ROOT / 'output' / 'e1'
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        for _ in range(60):
            try:
                fb = int(c('block-number'))
                break
            except RuntimeError:
                time.sleep(1)
        else:
            wt.refuse('the fork did not come up')
        runs = json.loads((ROOT / 'audits' / 'runs.json').read_text())
        mirror = sorted(r['block'] for r in runs if r.get('purpose') == 'mirror swap' and r.get('status') == 'ok'
                        and r.get('block', 10**9) <= fb)
        frm = mirror[-3] - 1  # a window with at least three real recorded mirror swaps
        # positive control
        rc, pc = e1_run(frm, fb, tmp / 'fork-pc.json')
        assert rc == 0 and pc['pass'] and pc['swaps'] >= 3 and pc['foreign'] == 0, ('positive control failed', pc)
        assert pc['extraCheck']['pass'], ('the freshness check flags real fresh swaps', pc['extraCheck'])
        # attack A: our relayer's driver, called outside the mirror (no record)
        tx_a = send_unlocked(e1.RELAYER, e1.DRIVER, 'swap(bool,uint256,uint160)', 'false', str(10**17), '0')
        # attack B: another driver on the same pool, funded by the minter
        send_unlocked(wt.DEPLOYER, MWETH, 'mint(address,uint256)', G0_DRIVER, str(10**18))
        tx_b = send_unlocked(wt.DEPLOYER, G0_DRIVER, 'swap(bool,uint256,uint160)', 'false', str(10**17), '0')
        head = int(c('block-number'))
        rc, at = e1_run(frm, head, tmp / 'fork-attack.json')
        real = [r for r in at['rows'] if r['recorded']]
        assert rc == 1 and not at['pass'], ('attack not caught', at)
        assert sorted(at['foreignTxs']) == sorted([tx_a, tx_b]), ('wrong foreign set', at['foreignTxs'], tx_a, tx_b)
        assert real and all(r['pass'] for r in real) and len(real) == pc['swaps'], ('real swaps changed verdict', real)
        # attack C: a stale-price replay, recorded like a mirror swap (a copy of the record plus one forged entry)
        main_url = os.environ['MAINNET_RPC_URL']
        latest_mb = max(r['mainnetBlock'] for r in runs if r.get('purpose') == 'mirror swap' and r.get('mainnetBlock'))
        old_mb = latest_mb - 600  # about two hours earlier
        out = e1.rpc_call(main_url, 'eth_call', [{'to': e1.STATE_VIEW, 'data': '0xc815641c' + e1.MAINNET_POOL_ID[2:]}, hex(old_mb)])
        target_sqrt = e1.Q192 // int(out[2:66], 16)
        (s0, cur) = [int(x, 0) if isinstance(x, str) else x for x in json.loads(c('call', '--json', e1.REF_POOL, 'slot0()(uint160,int24,uint16,uint16,uint16,uint8,bool)'))[:2]]
        up = target_sqrt > s0
        tx_c = send_unlocked(e1.RELAYER, e1.DRIVER, 'swap(bool,uint256,uint160)', 'false' if up else 'true',
                             str(1000 * 10**18 if up else 2_000_000 * 10**6), str(target_sqrt))
        blk_c = int(json.loads(c('receipt', '--json', tx_c))['blockNumber'], 16)
        forged = runs + [{'chain': 'sepolia', 'purpose': 'mirror swap', 'status': 'ok', 'tx': tx_c, 'block': blk_c,
                          'mainnetBlock': old_mb, 'targetTick': wt.tick_at(target_sqrt)}]
        (tmp / 'fork-runs.json').write_text(json.dumps(forged))
        rc, st = e1_run(blk_c, blk_c, tmp / 'fork-stale.json', runs=tmp / 'fork-runs.json')
        assert st['swaps'] == 1 and st['pass'], ('the pre-registered rule should not see a stale replay', st)
        assert [f['tx'] for f in st['extraCheck']['flagged']] == [tx_c], ('stale replay not flagged', st['extraCheck'])
        result = {
            'test': 'E1 attack test on an anvil fork of Sepolia (fork transactions are local to the fork, not on Sepolia)',
            'forkBlock': fb, 'window': [frm, head],
            'positiveControl': {'pass': pc['pass'], 'swaps': pc['swaps'], 'foreign': pc['foreign']},
            'attack': {'unrecordedRelayerSwap': tx_a, 'foreignDriverSwap': tx_b, 'caught': sorted(at['foreignTxs']),
                       'verdict': 'FAIL (as required)', 'realSwapsStillPass': len(real)},
            'staleReplay': {'tx': tx_c, 'mainnetBlock': old_mb, 'preRegisteredRule': 'passes (it cannot see time)',
                            'declaredFreshnessCheck': 'flags it', 'lagS': st['rows'][0].get('mainnetLagS')},
            'utc': wt.now_utc(),
        }
        (tmp / 'attacktest.json').write_text(json.dumps(result, indent=1) + '\n')
        if '--publish' in sys.argv:
            (ROOT / 'eval' / 'results' / 'E1-attacktest.json').write_text(json.dumps(result, indent=1) + '\n')
        print(json.dumps(result, indent=1))
        print('e1 fork attack test OK: the attack is caught, the positive control passes')
    finally:
        a.terminate()
        a.wait(timeout=20)


if __name__ == '__main__':
    main()
