#!/usr/bin/env python3
"""Append one on-chain action to audits/runs.json (W-04: tx hashes recorded by script, never typed by hand).
Usage: record.py <chain> <purpose> <tx_hash> [key=value ...]"""
import json, sys, time, pathlib
p = pathlib.Path(__file__).resolve().parents[2] / 'audits' / 'runs.json'
runs = json.loads(p.read_text()) if p.exists() else []
chain, purpose, tx = sys.argv[1:4]
extra = dict(a.split('=', 1) for a in sys.argv[4:])
runs.append({'utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'chain': chain, 'purpose': purpose, 'tx': tx, **extra})
p.write_text(json.dumps(runs, indent=1) + '\n')
print(f'recorded {chain} {purpose} {tx}')
