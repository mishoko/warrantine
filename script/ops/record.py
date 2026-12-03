#!/usr/bin/env python3
"""Append one on-chain action to audits/runs.json (W-04: tx hashes recorded by script, never typed by hand), through
the same locked, atomic writer the agents use (agents/wt.py), so concurrent writers never lose an entry.
Usage: record.py <chain> <purpose> <tx_hash> [key=value ...]"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / 'agents'))
import wt  # noqa: E402

chain, purpose, tx = sys.argv[1:4]
wt.record(chain, purpose, tx, **dict(a.split('=', 1) for a in sys.argv[4:]))
print(f'recorded {chain} {purpose} {tx}')
