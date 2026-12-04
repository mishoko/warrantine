#!/usr/bin/env python3
"""Settles every `pending` entry of audits/runs.json from its receipt (status, block, gasUsed), by script. Run after an
agent is stopped (a stop during a receipt wait leaves its last send pending). Entries recorded as `unknown:<signer>:nonce<n>`
(a send error) are listed for the operator, never guessed. Usage: reconcile_pending.py"""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / 'agents'))
import wt  # noqa: E402

wt.load_env()
for r in json.loads(wt.RUNS.read_text()):
    if str(r.get('tx', '')).startswith('unknown:'):
        print('needs the operator:', r['tx'], r.get('purpose'))
    elif r.get('status') == 'pending':
        rc = wt.receipt(r.get('chain', 'sepolia'), r['tx'], tries=5)
        if rc is None:
            print('still no receipt:', r['tx'])
            continue
        ok = int(rc['status'], 16) == 1
        wt.record_update(r['tx'], status='ok' if ok else 'FAILED', block=int(rc['blockNumber'], 16),
                         gasUsed=int(rc['gasUsed'], 16), settledBy='script/ops/reconcile_pending.py')
        print('settled', r['tx'], 'ok' if ok else 'FAILED')
