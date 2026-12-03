#!/usr/bin/env python3
"""Recomputes a deviation record's file hashes from the working tree, against the record in force before it (the
pre-registration and every earlier anchored deviation). Refuses on an anchored record. Usage: deviation_hashes.py NNN"""
import hashlib, json, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / 'agents'))
import wt  # noqa: E402

n = sys.argv[1]
p = wt.DEVIATIONS / f'{n}.json'
if p.with_name(f'{n}.anchor.json').exists():
    wt.refuse(f'{n} is anchored; publish a new record instead')
before, applied = wt.bound_hashes()
if applied[-1] >= n and applied[-1] != 'preregistration':
    wt.refuse('records are out of order')
now = {f: wt.sha256(wt.ROOT / f) for f in before}
d = json.loads(p.read_text())
d['files_sha256_before'] = {f: before[f] for f in before if before[f] != now[f]}
d['files_sha256_after'] = {f: now[f] for f in before if before[f] != now[f]}
d['mirror_code_sha256_after'] = hashlib.sha256((wt.ROOT / 'agents/mirror.py').read_bytes() + (wt.ROOT / 'agents/wt.py').read_bytes()).hexdigest()
p.write_text(json.dumps(d, indent=1, ensure_ascii=False) + '\n')
print(n, sorted(d['files_sha256_after']))
