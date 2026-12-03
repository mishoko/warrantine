#!/usr/bin/env python3
"""Samples the Chainlink HBAR/USD feed on Hedera testnet (chain 296) and writes its round history, the evidence for
the pre-registered maxPriceAge and spread (audits/g0/chainlink-hbar-usd-rounds.json).

  python3 script/ops/chainlink_rounds.py N OUT.json [--last-round ID]   N rounds ending at ID (default: the latest)

Each row is (roundId, answer, updatedAt); each diff is the gap in seconds and the move in bps between two rounds."""
import json, subprocess, sys
RPC, FEED = 'https://testnet.hashio.io/api', '0x59bC155EB6c6C415fE43255aF66EcF0523c92B4a'
SIG = '(uint80,int256,uint256,uint256,uint80)'


def c(fn, *a):
    o = subprocess.run(['cast', 'call', '--json', '--rpc-url', RPC, FEED, fn + SIG, *a], capture_output=True, text=True).stdout
    return json.loads(o) if o.strip() else []


def main(n, out, last=None):
    rid = int(last) if last else int(c('latestRoundData()')[0])
    rows = []
    for k in range(n):
        o = c('getRoundData(uint80)', str(rid - k))
        if len(o) < 4:
            break
        rows.append((rid - k, int(o[1]), int(o[3])))
    rows.sort()
    diffs = [{'gap': b[2] - a[2], 'dbps': round(abs(b[1] - a[1]) * 1e4 / a[1], 1)} for a, b in zip(rows, rows[1:])]
    json.dump({'feed': FEED, 'chainId': 296, 'rpc': RPC, 'description': 'HBAR / USD, 8 decimals',
               'generator': 'script/ops/chainlink_rounds.py', 'latestRoundId': str(rid), 'rows': rows, 'diffs': diffs},
              open(out, 'w'))


if __name__ == '__main__':
    a = sys.argv[1:]
    main(int(a[0]), a[1], a[a.index('--last-round') + 1] if '--last-round' in a else None)
