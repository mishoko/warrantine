#!/usr/bin/env python3
"""Planned stop of the Hedera processes (F-043), with the same quiet-point halt and `stopped` record as
`registry_live.py stop` for the Sepolia ones: SIGTERM only when the process has no child (no ask, no send) and its
signer has no pending entry in audits/runs.json; then a `stopped` entry (planned) in output/agents/<agent>.jsonl.
Nothing is restarted.

  python3 script/ops/hstop.py plan                 # print each Hedera agent's matching process (exactly one expected)
  python3 script/ops/hstop.py stop <agent> <why>   # agent: hwatchdog | allocator | heron | plover | wren
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import registry_live as rl  # noqa: E402

HEDERA = {'hwatchdog': (['agents/hwatchdog.py', 'run'], None),
          'allocator': (['agents/allocator.py', 'run'], 'HED_ALLOCATOR'),
          'heron': (['agents/hcurator.py', 'run', 'heron'], 'HED_CURATOR1'),
          'plover': (['agents/hcurator.py', 'run', 'plover'], 'HED_CURATOR2'),
          'wren': (['agents/hcurator.py', 'run', 'wren'], 'HED_CURATOR3')}

for _a, (_cmd, _key) in HEDERA.items():  # registry_live's stop() reads these maps; its pids file holds no Hedera agent
    rl.AGENTS[_a] = _cmd
    rl.SIGNERS[_a] = _key
# stop() and halt() read registry_live's module maps at call time; refuse if a later edit binds them elsewhere (hstop r1 m2)
assert all(rl.AGENTS[a] == c and rl.SIGNERS[a] == k for a, (c, k) in HEDERA.items()), 'registry_live maps not patched'

if __name__ == '__main__':
    a = sys.argv[1:]
    if a == ['plan']:
        for n in HEDERA:
            print(n, 'pids', rl.procs(n), 'signer checked for a pending send:', rl.SIGNERS[n])
    elif a[:1] == ['stop'] and len(a) >= 3 and a[1] in HEDERA:
        rl.wt.load_env()
        rl.stop(a[1], ' '.join(a[2:]))
        print(f'{a[1]}: stopped')
    else:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
