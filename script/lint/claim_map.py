#!/usr/bin/env python3
"""Claim-map lint (spec §9.4): ties each safety claim to the evidence that backs it.

For every row whose gate is reached (audits/claim-map.json):
  - it names attack cells, invariants and mutants, and each one exists;
  - every mutant is KILLED or EQUIVALENT, and a KILLED mutant is killed by a test of its own row
    (its kill pattern names a test that one of the row's cell patterns or invariants also names).
Across the map:
  - every mutant in audits/mutants.json belongs to at least one row;
  - every guard in src/ (an `if (...)`) has at least as many mutants as top-level clauses. A mutant counts for a
    guard if its find string (or an EQUIVALENT entry's anchor) covers that statement; an EQUIVALENT entry marked
    `"covers": "guard"` covers every clause (if dropping the whole guard changes nothing, dropping one clause
    changes nothing either).
Usage: claim_map.py [selftest]
"""
import json, os, re, sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REACHED = {'G1'}  # gates whose rows must be complete now; later rows stay "pending gate"
SRC = ['src/WarrantRegistry.sol', 'src/WarrantCore.sol']


def test_names(root=ROOT):
    names = set()
    for d, _, fs in os.walk(os.path.join(root, 'test')):
        for f in fs:
            if f.endswith('.sol'):
                names |= set(re.findall(r'function ((?:test|invariant|check_)\w*)\s*\(', open(os.path.join(d, f)).read()))
    return names


def clause_texts(cond):
    """The top-level ||/&& operands of a condition, whitespace-normalised."""
    parts, depth, start, i = [], 0, 0, 0
    while i < len(cond):
        c = cond[i]
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
        elif depth == 0 and cond[i:i + 2] in ('||', '&&'):
            parts.append(' '.join(cond[start:i].split()))
            start = i + 2
            i += 1
        i += 1
    parts.append(' '.join(cond[start:].split()))
    return parts


def clauses(cond):
    depth, n, i = 0, 1, 0
    while i < len(cond):
        c = cond[i]
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
        elif depth == 0 and cond[i:i + 2] in ('||', '&&'):
            n += 1
            i += 1
        i += 1
    return n


def guards(text):
    """(line number, statement, clause count) for every `if (` in code (comments skipped)."""
    out = []
    lines = text.split('\n')
    for i, line in enumerate(lines):
        s = line.strip()
        if s.startswith('//') or 'if (' not in s:
            continue
        # a condition over several lines is joined (comment lines dropped) until its parentheses balance
        k, stmt = i, s
        while True:
            rest = stmt[stmt.index('if (') + 4:]
            depth, j = 1, 0
            while j < len(rest) and depth:
                depth += {'(': 1, ')': -1}.get(rest[j], 0)
                j += 1
            if not depth or k + 1 >= len(lines):
                break
            k += 1
            nxt = lines[k].strip()
            if not nxt.startswith('//'):
                stmt = stmt + ' ' + nxt
        out.append((i + 1, stmt, clauses(rest[:j - 1]) if not depth else None, k + 1, rest[:j - 1] if not depth else ''))
    return out


def _guard_at(text, ln):
    for g in guards(text):
        if g[0] == ln:
            return g
    return None


def covering(muts, path, text, first, last, cond):
    """Which clauses of the guard on lines [first, last] some mutant changes. Each mutant is applied to the source
    (mutate.py --audit keeps every find string unique in its file, so it lands in one place) and the guard is read
    again: a clause whose text is gone is covered by that mutant. A mutant that turns the whole condition into a
    literal covers every clause only if it is EQUIVALENT with "covers": "guard" (if dropping the whole guard
    changes nothing, dropping one clause changes nothing either); a KILLED one covers a one-clause guard."""
    orig = clause_texts(cond)
    covered = {}
    for m in muts:
        spots = []
        if m.get('find') and m.get('replace') is not None:
            spots.append((m.get('file'), m['find'], m['replace']))
        for a in (m.get('anchors') or []):
            spots.append((a.get('file'), a.get('find') or '', None))
        for f, fd, rep in spots:
            if f != path or not fd or text.count(fd) != 1:
                continue
            a = text.count('\n', 0, text.index(fd)) + 1
            b = a + fd.rstrip('\n').count('\n')
            if not (a <= last and b >= first):
                continue
            if rep is None:  # an EQUIVALENT anchor: its reason speaks for the guard, or for the clauses it names
                want = m.get('covers')
                for i, c in enumerate(orig):
                    if want == 'guard' or (isinstance(want, list) and c in want):
                        covered.setdefault(i, set()).add(m['id'])
                continue
            mutated = text.replace(fd, rep, 1)
            shift = rep.count('\n') - fd.count('\n')
            g = _guard_at(mutated, first) or _guard_at(mutated, first + shift)
            if g and g[1] == _guard_at(text, first)[1]:
                continue  # the mutant does not touch this guard
            new = clause_texts(g[4]) if g and g[4] else []
            literal = len(new) == 1 and new[0] in ('true', 'false')
            gone = [i for i, c in enumerate(orig) if c not in new]
            if gone and not literal:
                for i in gone:
                    covered.setdefault(i, set()).add(m['id'])
                continue
            # the whole guard is neutralised (a literal condition, the guard deleted, its action or its condition
            # widened): that covers a one-clause guard, or any guard when the entry is an EQUIVALENT for the guard
            if len(orig) == 1 or (m.get('status') == 'EQUIVALENT' and m.get('covers') == 'guard'):
                for i in range(len(orig)):
                    covered.setdefault(i, set()).add(m['id'])
    return orig, covered


def lint(cmap, muts, names, sources):
    errs = []
    by_id = {m['id']: m for m in muts}
    inrow = set()
    for r in cmap['rows']:
        rid = r.get('id', '?')
        if r.get('gate') not in REACHED:
            if r.get('status') != 'pending gate':
                errs.append(f'{rid}: a row of an unreached gate must say "pending gate"')
            continue
        for col in ('cells', 'invariants', 'mutants'):
            if not r.get(col):
                errs.append(f'{rid}: no {col}')
        row_tests = set()
        for pat in r.get('cells', []):
            hit = {n for n in names if re.search(pat, n)}
            if not hit:
                errs.append(f'{rid}: cell pattern matches no test: {pat}')
            row_tests |= hit
        for inv in r.get('invariants', []):
            if f'invariant_{inv}' not in names:
                errs.append(f'{rid}: no invariant_{inv}')
            row_tests.add(f'invariant_{inv}')
        for chk in r.get('symbolic', []):
            if chk not in names:
                errs.append(f'{rid}: no symbolic check {chk}')
        for mid in r.get('mutants', []):
            m = by_id.get(mid)
            if not m:
                errs.append(f'{rid}: unknown mutant {mid}')
                continue
            inrow.add(mid)
            if m.get('status') not in ('KILLED', 'EQUIVALENT'):
                errs.append(f'{rid}: {mid} is {m.get("status")}')
            if m.get('status') == 'KILLED':
                killers = {n for n in names if re.search(m['kill'], n)}
                if not killers & row_tests:
                    errs.append(f'{rid}: {mid} is killed by no test of this row ({m["kill"]})')
    for m in muts:
        if m['id'] not in inrow:
            errs.append(f'mutant in no claim row: {m["id"]}')
    for path, text in sources.items():
        for ln, stmt, k, last, cond in guards(text):
            if k is None:
                errs.append(f'{path}:{ln} an unbalanced guard: {stmt[:90]}')
                continue
            orig, cov = covering(muts, path, text, ln, last, cond)
            for i, c in enumerate(orig):
                if i not in cov:
                    errs.append(f'{path}:{ln} clause {i + 1} of {len(orig)} has no mutant: {c[:70]}')
    return errs


def selftest():
    names = {'test_A_x', 'invariant_I'}
    src = {'s.sol': 'function f() {\n if (a || b) revert X();\n if (c) return;\n}'}
    muts = [{'id': 'MU-1', 'status': 'KILLED', 'kill': 'test_A_x', 'file': 's.sol', 'find': 'a || b', 'replace': 'false || b'},
            {'id': 'MU-2', 'status': 'KILLED', 'kill': 'test_A_x', 'file': 's.sol', 'find': 'b) revert X();', 'replace': 'false) revert X();'},
            {'id': 'MU-3', 'status': 'KILLED', 'kill': 'test_A_x', 'file': 's.sol', 'find': 'if (c) return;', 'replace': 'if (false) return;'}]
    row = {'id': 'R', 'gate': 'G1', 'cells': ['test_A_'], 'invariants': ['I'], 'mutants': ['MU-1', 'MU-2', 'MU-3']}
    assert lint({'rows': [row]}, muts, names, src) == [], lint({'rows': [row]}, muts, names, src)
    # one clause short
    e = lint({'rows': [dict(row, mutants=['MU-1', 'MU-3'])]}, muts[0:1] + muts[2:], names, src)
    assert any('clause 2 of 2 has no mutant' in x for x in e), e
    # an orphan mutant, a missing invariant, a killer outside the row, an unreached row not marked
    e = lint({'rows': [dict(row, mutants=['MU-1', 'MU-2'], invariants=['J'], cells=['test_Z']),
                       {'id': 'L', 'gate': 'G9'}]}, muts, {'test_A_x', 'test_Z'}, src)
    for want in ('mutant in no claim row: MU-3', 'no invariant_J', 'killed by no test of this row', 'pending gate'):
        assert any(want in x for x in e), (want, e)
    # a whole-guard EQUIVALENT covers every clause
    eqm = [{'id': 'MU-4', 'status': 'EQUIVALENT', 'covers': 'guard', 'anchors': [{'file': 's.sol', 'find': 'if (a || b) revert X();'}]}]
    e = lint({'rows': [dict(row, mutants=['MU-3', 'MU-4'])]}, muts[2:] + eqm, names, src)
    assert e == [], e
    src2 = {'s.sol': 'function f() {\n if (\n x != y\n // [MU-9]\n ) revert Z();\n}'}
    e = lint({'rows': []}, [], set(), src2)
    assert any('clause 1 of 1 has no mutant' in x for x in e), e
    m9 = [{'id': 'MU-9', 'status': 'KILLED', 'kill': 'test_A_x', 'file': 's.sol', 'find': 'x != y', 'replace': 'x == y'}]
    e = lint({'rows': [dict(row, mutants=['MU-9'])]}, m9, names, src2)
    assert e == [], e
    src3 = {'s.sol': 'function f() {\n // [MU-5]\n if (q) revert A();\n}\nfunction g() {\n if (q) revert A();\n}'}
    m5 = [{'id': 'MU-5', 'status': 'KILLED', 'kill': 'test_A_x', 'file': 's.sol', 'find': '// [MU-5]\n if (q) revert A();', 'replace': '// [MU-5]\n if (false) revert A();'}]
    e = lint({'rows': [dict(row, mutants=['MU-5'])]}, m5, names, src3)
    assert e == ['s.sol:6 clause 1 of 1 has no mutant: q'], e
    mw = [{'id': 'MU-6', 'status': 'KILLED', 'kill': 'test_A_x', 'file': 's.sol', 'find': 'if (a || b) revert X();', 'replace': 'if (false) revert X();'}]
    e = lint({'rows': [dict(row, mutants=['MU-3', 'MU-6'])]}, muts[2:] + mw, names, src)
    assert sorted(e) == ['s.sol:2 clause 1 of 2 has no mutant: a', 's.sol:2 clause 2 of 2 has no mutant: b'], e
    src4 = {'s.sol': 'function f() {\n if (a || b) revert X();\n if (n > K) n = K;\n if (q == 0) {\n }\n}'}
    m4 = [{'id': 'MU-7', 'status': 'EQUIVALENT', 'covers': ['b'], 'anchors': [{'file': 's.sol', 'find': 'if (a || b) revert X();'}]},
          {'id': 'MU-8', 'status': 'KILLED', 'kill': 'test_A_x', 'file': 's.sol', 'find': 'a || b', 'replace': 'false || b'},
          {'id': 'MU-10', 'status': 'KILLED', 'kill': 'test_A_x', 'file': 's.sol', 'find': 'n = K;', 'replace': 'n = n;'},
          {'id': 'MU-11', 'status': 'KILLED', 'kill': 'test_A_x', 'file': 's.sol', 'find': 'if (q == 0) {', 'replace': 'if (q == 0 && r == 0) {'}]
    e = lint({'rows': [dict(row, mutants=['MU-7', 'MU-8', 'MU-10', 'MU-11'])]}, m4, names, src4)
    assert e == [], e
    e = lint({'rows': [dict(row, mutants=['MU-8', 'MU-10', 'MU-11'])]}, m4[1:], names, src4)
    assert e == ['s.sol:2 clause 2 of 2 has no mutant: b'], e
    print('claim-map selftest OK')


if __name__ == '__main__':
    if sys.argv[1:] == ['selftest']:
        selftest()
        sys.exit(0)
    cmap = json.load(open(os.path.join(ROOT, 'audits/claim-map.json')))
    muts = json.load(open(os.path.join(ROOT, 'audits/mutants.json')))['mutants']
    srcs = {p: open(os.path.join(ROOT, p)).read() for p in SRC}
    errs = lint(cmap, muts, test_names(), srcs)
    for e in errs:
        print(e)
    gated = sum(1 for r in cmap['rows'] if r.get('gate') in REACHED)
    print(f'claim-map lint: {len(errs)} error(s); {gated} rows checked, '
          f'{len(cmap["rows"]) - gated} pending a later gate; {len(muts)} mutants')
    sys.exit(1 if errs else 0)
