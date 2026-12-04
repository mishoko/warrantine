#!/usr/bin/env python3
"""Fills deviation 003 from the live tool's state (output/registry-live/), never by hand: the registry and the binds
into audits/deviations/003.json, and sepolia.registry, each curator's agentId and sepolia.keeper.quarantine = true into
agents/fleet.json, and the registry with the bound agents into deployments/sepolia.json; then recomputes the
record's file hashes (script/ops/deviation_hashes.py 003). Refuses unless the deploy and both binds passed their read-back checks (registry_live.py deploy verify / bind <name> verify), and on an
anchored record. Usage: fill_003.py
"""
import json, pathlib, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'agents'))
import wt  # noqa: E402

STATE = ROOT / 'output' / 'registry-live'
REC = ROOT / 'audits' / 'deviations' / '003.json'
FLEET = ROOT / 'agents' / 'fleet.json'
NAMES = ('kestrel', 'magpie')
STATUS = ['UNBOUND', 'ACTIVE', 'LAPSED', 'STALE', 'QUARANTINED', 'VOID']


def main():
    if REC.with_name('003.anchor.json').exists():
        wt.refuse('003 is anchored; publish a new record instead')
    dep = json.loads((STATE / 'deploy.json').read_text())
    if dep.get('checks') != 'ok':
        wt.refuse('the deploy has not passed `registry_live.py deploy verify`')
    binds = {n: json.loads((STATE / f'{n}.json').read_text()) for n in NAMES}
    for n, b in binds.items():
        if b.get('bindChecks') != 'ok' or b.get('registry') != dep['address']:
            wt.refuse(f'{n} has not passed `registry_live.py bind {n} verify` against this registry')
    d = json.loads(REC.read_text())
    p = dep['plan']
    d['the_registry'] = {
        'address': dep['address'], 'deploy_tx': dep['tx'], 'block': dep['block'], 'gasUsed': dep['gasUsed'],
        'source_commit': p['commit'], 'runtime_codehash': dep['codehash'],
        'codehash_equals_simulation': dep['codehash'].lower() == p['simCodehash'].lower(),
        'EPOCH_FLOOR': p['floor'], 'EPOCH': p['epoch'], 'GRID': p['grid'],
        'checked_by': 'script/ops/registry_live.py deploy verify: the live code hash equals the forge simulation of the '
                      'same commit, and every immutable and constant equals a literal or a value computed without the '
                      'registry'}
    d['the_binds'] = {n: {
        'agentId': b['agentId'], 'owner_and_wallet': b['owner'], 'register_tx': b['registerTx'],
        'request_salt': b['salt'], 'requestHash': b['requestHash'], 'policyHash': b['policyHash'],
        'validationRequest_tx': b['requestTx'], 'bind_tx': b['bindTx'], 'bind_block': b['bindBlock'],
        'simulated_status_before_bind': f"{STATUS[b['simulatedStatus'][0]]} (reason {b['simulatedStatus'][1]})",
        'status_after_bind': f"{STATUS[b['statusAfterBind'][0]]} (reason {b['statusAfterBind'][1]})",
        'checked_by': 'script/ops/registry_live.py bind verify: every stored warrant field against the pre-registered '
                      'terms as literals, the fleet file and the curator key'} for n, b in binds.items()}
    REC.write_text(json.dumps(d, indent=1, ensure_ascii=False) + '\n')
    dp = ROOT / 'deployments' / 'sepolia.json'
    dj = json.loads(dp.read_text())
    dj['registry'] = {
        'note': 'Deviation 003: WarrantRegistry and the two bound agents; values copied from the live tool\'s checked '
                'state (output/registry-live/) by script/ops/fill_003.py',
        'address': dep['address'], 'deploy_tx': dep['tx'], 'block': dep['block'], 'runtime_codehash': dep['codehash'],
        'source_commit': p['commit'], 'EPOCH_FLOOR': p['floor'],
        'agents': {n: {'agentId': b['agentId'], 'owner': b['owner'], 'register_tx': b['registerTx'],
                       'validationRequest_tx': b['requestTx'], 'bind_tx': b['bindTx'], 'bind_block': b['bindBlock']}
                   for n, b in binds.items()}}
    end = '\n' if dp.read_text().endswith('\n') else ''
    dp.write_text(json.dumps(dj, indent=1) + end)  # the file's own format (indent 1, ASCII escapes)
    f = json.loads(FLEET.read_text())
    s = f['sepolia']
    s['registry'] = dep['address']
    s['keeper'] = {'quarantine': True}
    for c in s['curators']:
        if c['name'] in binds:
            c['agentId'] = binds[c['name']]['agentId']
    FLEET.write_text(json.dumps(f, indent=1, ensure_ascii=False) + '\n')
    r = subprocess.run([sys.executable, 'script/ops/deviation_hashes.py', '003'], cwd=ROOT, capture_output=True,
                       text=True)
    print(r.stdout.strip() or r.stderr.strip())
    if r.returncode != 0:
        sys.exit(1)


if __name__ == '__main__':
    main()
