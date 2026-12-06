#!/usr/bin/env python3
"""The committed test record: parses one `forge test` log into totals, per-kind and per-suite counts, adds the mutation
record's counts (audits/mutants.json), and writes audits/tests.json. Nothing in the record is typed by hand.

  test_record.py write [LOG] [--run-id ID] [--commit SHA]   default LOG output/s13/full-suite.log
  test_record.py --selftest                                 offline: the parser and its refusals, with controls

Kinds, as forge reports each passing test:
  invariant  `(runs: R, calls: C, reverts: V)`
  fuzz       `(runs: R, μ: …, ~: …)`
  unit       `(gas: G)`, split by the suite's directory into attack (test/**/attack/), fork (test/fork/) and other.
The run id is read from the `.runlog` next to the log (`[runlog <id>]`) unless given; the commit is the last commit
made before the run id's local time (runlog.py stamps local time), unless given.
Refuses when: any test failed or was skipped, a suite's `Ran N tests` differs from its parsed rows or its `Suite
result`, the final `N tests passed` line differs from the parsed total, a row has no kind, or the log has no final line.
"""
import datetime as dt, hashlib, json, pathlib, re, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
LOG = ROOT / 'output' / 's13' / 'full-suite.log'
MUTANTS = ROOT / 'audits' / 'mutants.json'
OUT = ROOT / 'audits' / 'tests.json'

RAN = re.compile(r'^Ran (\d+) tests? for (\S+):(\w+)\s*$')
ROW = re.compile(r'^\[(PASS|FAIL[^\]]*|SKIP[^\]]*)\]\s+(\w+)\((.*?)\)\s+\((.*)\)\s*$')
SUITE = re.compile(r'^Suite result: (\w+)\. (\d+) passed; (\d+) failed; (\d+) skipped')
FINAL = re.compile(r'^Ran (\d+) test suites? in .*?: (\d+) tests passed, (\d+) failed, (\d+) skipped \((\d+) total tests\)')
RUNID = re.compile(r'\[runlog (\d{8}T\d{6}-\d+m?)\]')


class Refused(Exception):
    pass


def kind_of(meta):
    if re.match(r'runs: \d+, calls: \d+', meta):
        return 'invariant'
    if re.match(r'runs: \d+, μ: ', meta):
        return 'fuzz'
    if re.match(r'gas: \d+$', meta):
        return 'unit'
    return None


def unit_group(path):
    if '/attack/' in path:
        return 'attack'
    if path.startswith('test/fork/'):
        return 'fork'
    return 'other'


def parse(text):
    suites, cur, final = [], None, None
    for line in text.splitlines():
        m = RAN.match(line)
        if m:
            cur = {'path': m.group(2), 'contract': m.group(3), 'ran': int(m.group(1)), 'tests': []}
            suites.append(cur)
            continue
        m = ROW.match(line)
        if m:
            if cur is None:
                raise Refused(f'a test row outside a suite: {line[:80]}')
            k = kind_of(m.group(4))
            if k is None:
                raise Refused(f'no kind for {m.group(2)}: ({m.group(4)[:60]})')
            row = {'name': m.group(2), 'result': m.group(1), 'kind': k}
            if k == 'invariant':
                r = re.match(r'runs: (\d+), calls: (\d+)', m.group(4))
                row['runs'], row['calls'] = int(r.group(1)), int(r.group(2))
            if k == 'fuzz':
                row['runs'] = int(re.match(r'runs: (\d+)', m.group(4)).group(1))
            cur['tests'].append(row)
            continue
        m = SUITE.match(line)
        if m:
            if cur is None:
                raise Refused('a suite result outside a suite')
            cur['result'] = {'ok': m.group(1) == 'ok', 'passed': int(m.group(2)), 'failed': int(m.group(3)),
                             'skipped': int(m.group(4))}
            continue
        m = FINAL.match(line)
        if m:
            final = {'suites': int(m.group(1)), 'passed': int(m.group(2)), 'failed': int(m.group(3)),
                     'skipped': int(m.group(4)), 'total': int(m.group(5))}
    if final is None:
        raise Refused('the log has no final "Ran N test suites" line')
    errs = []
    for s in suites:
        n = len(s['tests'])
        r = s.get('result')
        if r is None:
            errs.append(f'{s["path"]}: no Suite result line')
            continue
        if n != s['ran'] or r['passed'] + r['failed'] + r['skipped'] != n:
            errs.append(f'{s["path"]}: Ran {s["ran"]}, {n} rows, Suite result {r}')
        if r['failed'] or r['skipped'] or not r['ok']:
            errs.append(f'{s["path"]}: {r["failed"]} failed, {r["skipped"]} skipped')
        bad = [t['name'] for t in s['tests'] if t['result'] != 'PASS']
        if bad:
            errs.append(f'{s["path"]}: not passed: {", ".join(bad[:5])}')
    rows = [t for s in suites for t in s['tests']]
    if final['failed'] or final['skipped']:
        errs.append(f'final line: {final["failed"]} failed, {final["skipped"]} skipped')
    if final['passed'] != len(rows) or final['total'] != len(rows) or final['suites'] != len(suites):
        errs.append(f'final line {final} vs {len(rows)} parsed rows in {len(suites)} suites')
    if errs:
        raise Refused('; '.join(errs))
    by_kind = {k: sum(1 for t in rows if t['kind'] == k) for k in ('unit', 'fuzz', 'invariant')}
    unit_by_group = {g: sum(1 for s in suites for t in s['tests'] if t['kind'] == 'unit' and unit_group(s['path']) == g)
                     for g in ('attack', 'fork', 'other')}
    inv = sorted({(t['runs'], t['calls']) for t in rows if t['kind'] == 'invariant'})
    fz = sorted({t['runs'] for t in rows if t['kind'] == 'fuzz'})
    return {
        'totals': {'suites': len(suites), 'passed': len(rows), 'failed': 0, 'skipped': 0},
        'byKind': by_kind,
        'unitByDirectory': unit_by_group,
        'forkSuites': sum(1 for s in suites if s['path'].startswith('test/fork/')),
        'forkTests': sum(len(s['tests']) for s in suites if s['path'].startswith('test/fork/')),
        'invariantRunsCalls': [{'runs': r, 'calls': c} for r, c in inv],
        'fuzzRuns': fz,
        'suites': [{'path': s['path'], 'contract': s['contract'], 'passed': len(s['tests']),
                    'byKind': {k: sum(1 for t in s['tests'] if t['kind'] == k) for k in ('unit', 'fuzz', 'invariant')
                               if any(t['kind'] == k for t in s['tests'])}} for s in suites],
    }


def mutants(m):
    L = m['mutants']
    killed = sum(1 for x in L if x['status'] == 'KILLED')
    equivalent = sum(1 for x in L if x['status'] == 'EQUIVALENT')
    wired = sum(1 for x in L if x.get('kill') and x['status'] != 'EQUIVALENT')
    other = len(L) - killed - equivalent
    if other:
        raise Refused(f'{other} mutants are neither KILLED nor EQUIVALENT')
    if wired != killed:
        raise Refused(f'{wired} wired mutants but {killed} killed')
    return {'total': len(L), 'wired': wired, 'killed': killed, 'equivalent': equivalent,
            'byArea': {a: sum(1 for x in L if x.get('area') == a) for a in sorted({x.get('area') for x in L})}}


def run_id_of(log):
    rl = log.with_suffix('.runlog')
    if not rl.exists():
        raise Refused(f'no {rl.name} next to the log: pass --run-id')
    m = RUNID.search(rl.read_text())
    if not m:
        raise Refused(f'{rl.name} has no [runlog <id>]')
    if not re.search(r'exit 0 after', rl.read_text()):
        raise Refused(f'{rl.name} does not record exit 0')
    return m.group(1)


def commit_before(run_id):
    t = dt.datetime.strptime(run_id.split('-')[0], '%Y%m%dT%H%M%S').astimezone()  # runlog.py stamps local time
    sha = subprocess.run(['git', '-C', str(ROOT), 'rev-list', '-1', f'--before={t.isoformat()}', 'HEAD'],
                         capture_output=True, text=True, check=True).stdout.strip()
    if not sha:
        raise Refused(f'no commit before {t.isoformat()}')
    return sha


def write(argv):
    args = [a for a in argv if not a.startswith('--')]
    opt = {argv[i]: argv[i + 1] for i in range(len(argv) - 1) if argv[i] in ('--run-id', '--commit')}
    log = pathlib.Path(args[0]).resolve() if args else LOG
    text = log.read_text()
    rec = parse(text)
    run_id = opt.get('--run-id') or run_id_of(log)
    commit = opt.get('--commit') or commit_before(run_id)
    out = {'_doc': 'Written by script/ops/test_record.py from one forge test log and audits/mutants.json; never typed. '
                   'Kinds as forge reports them: invariant (runs, calls), fuzz (runs, μ), unit (gas); unit tests split '
                   'by directory (attack, fork, other).',
           'runId': run_id, 'commit': commit,
           'log': {'path': str(log.relative_to(ROOT)) if log.is_relative_to(ROOT) else log.name,
                   'sha256': hashlib.sha256(text.encode()).hexdigest()},
           **rec, 'mutants': mutants(json.loads(MUTANTS.read_text()))}
    OUT.write_text(json.dumps(out, indent=1, ensure_ascii=False) + '\n')
    t, k, m = out['totals'], out['byKind'], out['mutants']
    print(f'{t["passed"]} passed over {t["suites"]} suites (unit {k["unit"]}, fuzz {k["fuzz"]}, invariant '
          f'{k["invariant"]}); mutants {m["killed"]}/{m["wired"]} killed, {m["equivalent"]} equivalent; run {run_id} '
          f'at {commit[:7]} -> {OUT.relative_to(ROOT)}')


def selftest():
    fails = []
    good = '\n'.join([
        'Compiling 2 files', '',
        'Ran 3 tests for test/attack/X.t.sol:XTest',
        '[PASS] test_a() (gas: 100)',
        '[PASS] testFuzz_b(uint256) (runs: 256, μ: 5, ~: 5)',
        '[PASS] invariant_c() (runs: 64, calls: 4096, reverts: 0)',
        'Suite result: ok. 3 passed; 0 failed; 0 skipped; finished in 1s', '',
        'Ran 1 test for test/fork/ens/Y.t.sol:YTest',
        '[PASS] test_d() (gas: 7)',
        'Suite result: ok. 1 passed; 0 failed; 0 skipped; finished in 1s',
        'Ran 2 test suites in 2s (2s CPU time): 4 tests passed, 0 failed, 0 skipped (4 total tests)'])
    try:
        r = parse(good)
        if r['byKind'] != {'unit': 2, 'fuzz': 1, 'invariant': 1} or r['unitByDirectory'] != {'attack': 1, 'fork': 1, 'other': 0}:
            fails.append(f'kinds: {r["byKind"]} {r["unitByDirectory"]}')
        if r['totals']['passed'] != 4 or r['forkTests'] != 1 or r['invariantRunsCalls'] != [{'runs': 64, 'calls': 4096}]:
            fails.append(f'totals: {r["totals"]}')
    except Refused as e:
        fails.append(f'positive control refused: {e}')
    bad = {
        'a failed test': good.replace('[PASS] test_d()', '[FAIL: boom] test_d()').replace(
            '1 passed; 0 failed', '0 passed; 1 failed'),
        'final total off by one': good.replace('4 tests passed', '5 tests passed').replace('(4 total', '(5 total'),
        'a row missing from a suite': good.replace('[PASS] test_a() (gas: 100)\n', ''),
        'no final line': good.rsplit('\n', 1)[0],
        'a row with no kind': good.replace('(gas: 100)', '(weird: 1)'),
        'a skipped suite': good.replace('1 passed; 0 failed; 0 skipped', '0 passed; 0 failed; 1 skipped'),
    }
    for why, text in bad.items():
        try:
            parse(text)
            fails.append(f'not refused: {why}')
        except Refused:
            pass
    mk = lambda st, kill: {'status': st, 'kill': kill, 'area': 'bind'}
    try:
        m = mutants({'mutants': [mk('KILLED', 't'), mk('EQUIVALENT', None), mk('EQUIVALENT', 't')]})
        if (m['total'], m['wired'], m['killed'], m['equivalent']) != (3, 1, 1, 2):
            fails.append(f'mutants: {m}')
    except Refused as e:
        fails.append(f'mutants positive control refused: {e}')
    for why, L in (('a SURVIVED mutant', [mk('KILLED', 't'), mk('SURVIVED', 't')]),
                   ('a wired mutant not killed', [mk('KILLED', 't'), mk('KILLED', None)])):
        try:
            mutants({'mutants': L})
            fails.append(f'not refused: {why}')
        except Refused:
            pass
    if RUNID.search('[runlog 20261206T085021-77828] exit 0').group(1) != '20261206T085021-77828':
        fails.append('run id regex')
    if fails:
        print('test_record selftest FAILED:\n  ' + '\n  '.join(fails))
        sys.exit(1)
    print('test_record selftest OK')


if __name__ == '__main__':
    a = sys.argv[1:]
    if a[:1] == ['--selftest'] or a[:1] == ['selftest']:
        selftest()
    elif a[:1] == ['write']:
        try:
            write(a[1:])
        except Refused as e:
            sys.exit(f'refused: {e}')
    else:
        sys.exit(__doc__)
