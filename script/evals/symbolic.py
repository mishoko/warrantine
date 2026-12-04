#!/usr/bin/env python3
"""Runs the Halmos checks in test/halmos/ and records them in audits/g1/symbolic.json, with provenance and scope.

  python3 script/evals/symbolic.py            # build (with ASTs, into out-halmos/), run, write the record
  python3 script/evals/symbolic.py --check    # the record names the current sources (exit 1 if not)

The record names the commit, whether src/ or test/halmos/ were dirty, and the sha256 of every file the checks
depend on, so a reader can tell which code was proven. One heavy job: run it alone (spec memory rule).
"""
import hashlib, json, pathlib, re, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / 'audits' / 'g1' / 'symbolic.json'
TEST = 'test/halmos/WarrantSymbolic.t.sol'
DEPS = ['src/WarrantRegistry.sol', 'src/WarrantCore.sol', TEST]
BUILD = ['forge', 'build', '--ast', '--out', 'out-halmos', '--cache-path', 'cache-halmos', TEST]
RUN = ['halmos', '--contract', 'WarrantSymbolicTest', '--loop', '4', '--forge-build-out', 'out-halmos']
SCOPE = {
    'model': 'keccak256 is modelled as injective, so a hash check proves that the encoding keeps every field '
             '(nothing dropped, nothing ambiguous); it says nothing about collisions',
    'requestHash': 'check_requestHash_keeps_every_field calls the src function (WarrantCore.requestHash) and varies its 5 '
                   'arguments; the chain id, the registry address and the domain tag are fixed in the check (they are '
                   'pinned by mutants MU-041, MU-052 and MU-053)',
    'policyHash': 'check_policyHash_keeps_every_field runs on a COPY of the src expression (WarrantRegistry.bind '
                  'computes it inline, with no entry point): the claim-map lint keeps the copy textually equal to src; '
                  'it is not row evidence in the claim map',
    'status': 'check_status_order_lag0..2 call the real WarrantRegistry.status() (a harness adds only a test writer '
              'for the stored warrant) over mocks: the vault mock holds only the 3 slots the registry reads (epoch, '
              'bond, mode; every packed neighbour is zero; mode is 0 or 2) and records for 3 epochs; the hook mock '
              'returns breachSeq and refFresh; the identity mock returns a clean address or a bare revert. At lags '
              '0 to 2 the STALE/lag rung (lag > K) is unreachable: the order is proven without it (mutant MU-036 '
              'passes these checks); the K window and the lag rung are covered by the status fuzz and the fork cells',
}


def sh(*a, **k):
    return subprocess.run(list(a), cwd=ROOT, capture_output=True, text=True, **k)


def provenance():
    return {
        'commit': sh('git', 'rev-parse', '--short', 'HEAD').stdout.strip(),
        'dirty': bool(sh('git', 'status', '--porcelain', 'src', 'test/halmos').stdout.strip()),
        'sha256': {f: hashlib.sha256((ROOT / f).read_bytes()).hexdigest() for f in DEPS},
    }


def run():
    b = sh(*BUILD)
    if b.returncode != 0:
        sys.exit(f'build failed:\n{b.stderr[-2000:]}')
    r = sh(*RUN)
    txt = re.sub(r'\x1b\[[0-9;]*m', '', r.stdout + r.stderr)
    res = [{'check': m.group(2), 'result': m.group(1)}
           for m in re.finditer(r'\[(PASS|FAIL|ERROR|TIMEOUT)\]\s+(check_\w+)', txt)]
    if not res:
        sys.exit('no Halmos result parsed:\n' + txt[-2000:])
    rec = {'tool': sh('halmos', '--version').stdout.strip() or 'halmos', 'command': ' '.join(BUILD) + ' && ' + ' '.join(RUN),
           **provenance(), 'results': res, 'scope': SCOPE,
           'not_vacuous': 'with mutant MU-035 applied (a stale reference shown as warranted), check_status_order_lag0 '
                          'FAILS with a counterexample (s2, by hand; the source was restored and checked with git diff)'}
    OUT.write_text(json.dumps(rec, indent=1) + '\n')
    print(f"{sum(1 for x in res if x['result'] == 'PASS')} of {len(res)} PASS; written {OUT.relative_to(ROOT)}")
    return 0 if all(x['result'] == 'PASS' for x in res) else 1


def check():
    rec = json.loads(OUT.read_text())
    now = provenance()['sha256']
    bad = [f for f in DEPS if rec.get('sha256', {}).get(f) != now[f]]
    if bad or rec.get('dirty'):
        print('symbolic record is stale for: ' + ', '.join(bad or ['(recorded on a dirty tree)']))
        return 1
    print('symbolic record matches the current sources')
    return 0


if __name__ == '__main__':
    sys.exit(check() if sys.argv[1:] == ['--check'] else run())
