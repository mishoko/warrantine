#!/usr/bin/env python3
"""Claim-map lint (spec §9.4): ties each safety claim to the evidence that backs it.

For every row whose gate is reached (audits/claim-map.json):
  - it names attack cells, invariants and mutants, and each one exists;
  - every mutant is KILLED or EQUIVALENT, and a KILLED mutant is killed by a test of its own row
    (its kill pattern names a test that one of the row's cell patterns or invariants also names).
Across the map:
  - every mutant in audits/mutants.json belongs to at least one row;
  - a row's `named` attack cells ({cell: [test IDs]}) each name a test that exists and that one of the row's cell
    patterns matches; a row's `selftests` ({cell: "script args"}) each run and exit 0 (spec §9.4 C4/C12, g4 D4);
  - a row with status "out of scope" cites its `ruling` and names no evidence (g4 D4: A13, spec §14 row 43); the
    ruling names a spec §14 row ("spec §14 row <n>") and that row exists (internal/tools/spec-section.py 14:<n>;
    in a tree without internal/ the row's existence is not checked and the lint says so; tools r1-m6);
  - every row names a known gate; every Hedera mutant (its file or an EQUIVALENT anchor under src/hedera/) belongs to
    a row of a Hedera gate, and every Hedera cell (a test in test/hedera/) is named by a row of a Hedera gate (spec
    §4.3 item 14: h3-m2, h2-m3);
  - every guard in src/ (an `if (...)`) has at least as many mutants as top-level clauses. A mutant counts for a
    guard if its find string (or an EQUIVALENT entry's anchor) covers that statement; an EQUIVALENT entry marked
    `"covers": "guard"` covers every clause (if dropping the whole guard changes nothing, dropping one clause
    changes nothing either).
Usage: claim_map.py [selftest | --selftest]   (any other argument: usage, exit 2)
"""
import json, os, re, subprocess, sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REACHED = {'G1', 'GH1', 'G2', 'GF', 'M4'}  # gates whose rows must be complete now; later rows stay "pending gate" (M4: C20, s14)
GATES = {'G1', 'G2', 'G3', 'G4', 'GH1', 'GF', 'GH', 'M4'}  # spec §8 (M4: C20, owner ruling s12 on g4 D5)
HEDERA_GATES = {'GH1', 'GF', 'GH'}
SRC = ['src/WarrantRegistry.sol', 'src/WarrantCore.sol', 'src/WarrantResolver.sol', 'src/hedera/HederaWarrant.sol', 'src/hedera/WarrantFund.sol',
       'src/hedera/OracleSwap.sol', 'src/hedera/PriceRead.sol', 'src/hedera/IHedera.sol', 'src/hedera/TUSD.sol',
       'src/hedera/FundClock.sol']
# symbolic checks that run on a COPY of a src expression (no src entry point exposes it): the copy must stay
# textually equal to the src expression, or the check proves nothing about src (g1-evidence e-M2)
COPIES = [('check_policyHash_keeps_every_field', 'src/WarrantRegistry.sol', 'test/halmos/WarrantSymbolic.t.sol',
           'keccak256(abi.encode(POLICY_TYPEHASH, p))')]


def test_names(root=ROOT, sub='test'):
    names = set()
    for d, _, fs in os.walk(os.path.join(root, sub)):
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


def asm_clauses(cond):
    """The operands of an assembly condition: `and(a, b)` and `or(a, b)` split (recursively) into their operands;
    anything else is one clause (g1-evidence r2 e-m6)."""
    c = ' '.join(cond.split())
    n = re.match(r'iszero\s*\(', c)
    if n and _balanced(c, n.end() - 1) == len(c):  # iszero(x): x's clauses (by De Morgan for and/or), each
        return ['not ' + x for x in asm_clauses(c[n.end():-1])]  # marked negated: dropping the iszero changes all
    m = re.match(r'(and|or)\s*\(', c)
    if m:
        op = m.end() - 1
        if _balanced(c, op) == len(c):
            inner, args, depth, start = c[op + 1:-1], [], 0, 0
            for k, ch in enumerate(inner):
                depth += {'(': 1, ')': -1}.get(ch, 0)
                if ch == ',' and depth == 0:
                    args.append(inner[start:k])
                    start = k + 1
            args.append(inner[start:])
            return [x for a in args for x in asm_clauses(a)]
    return [c]


def _mask(text):
    """The source with comments and string literals blanked (same length, newlines kept), so positions and line
    numbers stay the same."""
    out, i, n = list(text), 0, len(text)
    while i < n:
        if text.startswith('//', i):
            j = text.find('\n', i)
            j = n if j == -1 else j
            for k in range(i, j):
                out[k] = ' '
            i = j
        elif text.startswith('/*', i):
            j = text.find('*/', i + 2)
            j = n if j == -1 else j + 2
            for k in range(i, j):
                if out[k] != '\n':
                    out[k] = ' '
            i = j
        elif text[i] == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == '\\' else 1
            for k in range(i + 1, min(j, n)):
                out[k] = ' '
            i = j + 1
        else:
            i += 1
    return ''.join(out)


def _balanced(code, i, open_ch='(', close_ch=')'):
    """Index just past the bracket closing the one at code[i]."""
    depth, j = 0, i
    while j < len(code):
        if code[j] == open_ch:
            depth += 1
        elif code[j] == close_ch:
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return -1


def guards(text):
    """Every guard in the code: (first line, statement text, clause count, last line, condition, kind). Kinds:
    `if` (Solidity), `require`/`assert` (their first argument), `ternary` (the condition before `?`), and `asm`
    (an assembly `if <expr> {`, one clause). Comments and strings are masked first; several guards on one line are
    each found."""
    code = _mask(text)
    line_of = lambda pos: code.count('\n', 0, pos) + 1
    out = []
    for m in re.finditer(r'\b(if|require|assert)\s*\(', code):
        kind = m.group(1)
        op = m.end() - 1
        close = _balanced(code, op)
        if close == -1:
            out.append((line_of(m.start()), ' '.join(code[m.start():m.start() + 90].split()), None,
                        line_of(m.start()), '', kind, m.start()))
            continue
        cond = code[op + 1:close - 1]
        if kind != 'if':  # the condition is the first argument
            depth = 0
            for k, c in enumerate(cond):
                depth += {'(': 1, ')': -1, '[': 1, ']': -1}.get(c, 0)
                if c == ',' and depth == 0:
                    cond = cond[:k]
                    break
        stmt_end = code.find(';', close)
        brace = code.find('{', close)
        stop = min(x for x in (stmt_end, brace, len(code)) if x != -1)
        stmt = ' '.join(code[m.start():stop + 1].split())
        out.append((line_of(m.start()), stmt, clauses(cond), line_of(close - 1), ' '.join(cond.split()), kind,
                    m.start()))
    for m in re.finditer(r'\bif\s+(?!\()([^{]+)\{', code):  # assembly: if <expr> {
        cond = ' '.join(m.group(1).split())
        out.append((line_of(m.start()), ' '.join(code[m.start():m.end()].split()), len(asm_clauses(cond)),
                    line_of(m.end()), cond, 'asm', m.start()))
    for m in re.finditer(r'\?', code):  # a ternary's condition: back to a delimiter at depth 0
        j, depth = m.start() - 1, 0
        while j >= 0:
            c = code[j]
            if c in ')]':
                depth += 1
            elif c in '([':
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and (c in ',;{?:' or code[max(0, j - 5):j + 1] == 'return'):
                break  # `?` and `:` end the previous ternary's parts (a nested ternary: r3 e-m7)
            elif depth == 0 and c == '=' and code[j - 1] not in '=!<>' and code[j + 1] != '=':
                break  # a lone `=` (an assignment), never `==`, `!=`, `<=` or `>=` (e-m6)
            j -= 1
        cond = ' '.join(code[j + 1:m.start()].split())
        at = j + 1 + (len(code[j + 1:m.start()]) - len(code[j + 1:m.start()].lstrip()))
        out.append((line_of(m.start()), ' '.join(code[j + 1:code.find(';', m.start()) + 1].split()), clauses(cond),
                    line_of(m.start()), cond, 'ternary', at))
    return sorted(out)


def _relocate(text, mutated, g, o, lf, lr):
    """Guard `g` of `text` in the mutated source (the find string at offset `o`, length `lf`, replaced by `lr`
    characters), matched by position, never by line (e-m6: two guards on one line). None if it was deleted."""
    kind, pos = g[5], g[6]
    new = [x for x in guards(mutated) if x[5] == kind]
    if pos < o:
        return next((x for x in new if x[6] == pos), None)
    if pos >= o + lf:
        return next((x for x in new if x[6] == pos + lr - lf), None)
    old_in = [x for x in guards(text) if x[5] == kind and o <= x[6] < o + lf]
    new_in = [x for x in new if o <= x[6] < o + lr]
    if len(new_in) == len(old_in):
        return new_in[old_in.index(g)]
    return next((x for x in new_in if x[4] == g[4]), None)  # fewer guards: kept only if its condition is found


def covering(muts, path, text, g):
    """Which clauses of guard `g` some mutant changes. Each mutant is applied to the source (mutate.py --audit keeps
    every find string unique in its file, so it lands in one place) and the guard is read again:
    - a clause whose text is gone is covered by that mutant;
    - a condition turned into a literal, or the guard deleted, covers a one-clause guard, or every clause when the
      entry is an EQUIVALENT for the whole guard (if dropping the whole guard changes nothing, dropping one clause
      changes nothing either);
    - a mutant that changes only the guard's action, or adds a clause, covers nothing (the condition was never
      dropped).
    An EQUIVALENT entry's anchor covers the clauses its `covers` list names, or all with "guard"."""
    first, stmt, k, last, cond, kind, pos = g
    split = asm_clauses if kind == 'asm' else clause_texts
    orig = split(cond)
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
            if rep is None:
                want = m.get('covers')
                for i, c in enumerate(orig):
                    if want == 'guard' or (isinstance(want, list) and c in want):
                        covered.setdefault(i, set()).add(m['id'])
                continue
            mutated = text.replace(fd, rep, 1)
            g2 = _relocate(text, mutated, g, text.index(fd), len(fd), len(rep))
            if g2 and g2[4] == cond:
                continue  # the condition is untouched (an action-only change)
            whole = False
            if g2 is None:
                whole = True  # the guard was deleted
            else:
                new = split(g2[4])
                if len(new) == 1 and new[0] in ('true', 'false', '0', '1'):
                    whole = True
                else:
                    for i, c in enumerate(orig):
                        if c not in new:
                            covered.setdefault(i, set()).add(m['id'])
            if whole and (len(orig) == 1 or (m.get('status') == 'EQUIVALENT' and m.get('covers') == 'guard')):
                for i in range(len(orig)):
                    covered.setdefault(i, set()).add(m['id'])
    return orig, covered


def _hedera_mutant(m):
    return (m.get('file') or '').startswith('src/hedera/') or \
        any((a.get('file') or '').startswith('src/hedera/') for a in (m.get('anchors') or []))


def gate_assignment(cmap, muts, hcells):
    """Spec §4.3 item 14 (h3-m2, h2-m3): a Hedera cell or mutant not assigned to a Hedera gate is refused, and so is
    a row without a known gate."""
    errs = []
    hrows = []
    for r in cmap['rows']:
        if r.get('gate') not in GATES:
            errs.append(f"{r.get('id', '?')}: unknown gate {r.get('gate')!r} (known: {sorted(GATES)})")
        elif r.get('gate') in HEDERA_GATES:
            hrows.append(r)
    hmuts = {mid for r in hrows for mid in r.get('mutants', [])}
    for m in muts:
        if _hedera_mutant(m) and m['id'] not in hmuts:
            errs.append(f"Hedera mutant {m['id']} is not assigned to a Hedera gate ({'/'.join(sorted(HEDERA_GATES))})")
    pats = [p for r in hrows for p in r.get('cells', [])]
    invs = {f'invariant_{i}' for r in hrows for i in r.get('invariants', [])}
    for n in sorted(hcells):
        if n not in invs and not any(re.search(p, n) for p in pats):
            errs.append(f'Hedera cell {n} is not assigned to a gate')
    return errs


def _run_selftest(cmd):
    """Run `script args` (a path under the repo, then its arguments) with python3; True if it exits 0."""
    argv = cmd.split()
    path = os.path.join(ROOT, argv[0]) if argv else ''
    if not argv or not os.path.isfile(path):
        return 'names no script in the repo'
    try:
        p = subprocess.run([sys.executable, path] + argv[1:], cwd=ROOT, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return 'timed out'
    if p.returncode != 0:
        return f'failed (exit {p.returncode}): {(p.stdout + p.stderr).strip()[-120:]}'
    # an exit 0 alone proves nothing (a typo can run the plain lint): the selftest must report itself (tools r1-M1)
    return True if re.search(r'selftest (ok|OK)', p.stdout + p.stderr) else 'ran, but printed no "selftest OK" line'


SPEC_SECTION = os.path.join(ROOT, 'internal', 'tools', 'spec-section.py')
RULING_ROW = re.compile(r'\bspec §14 row (\d+)\b')


def _spec_row_exists(n):
    """True / False if spec §14 row n exists, None if the spec tool is absent (a public clone has no internal/).
    spec-section.py prints only the table header for a missing row and still exits 0, so the row line is the test."""
    if not os.path.isfile(SPEC_SECTION):
        return None
    p = subprocess.run([sys.executable, SPEC_SECTION, f'14:{n}'], cwd=ROOT, capture_output=True, text=True, timeout=60)
    return p.returncode == 0 and re.search(rf'^\|\s*{n}\s*\|', p.stdout, re.M) is not None


def ruling_problem(ruling, row_exists=None):
    """Why an out-of-scope row's ruling is not a citable spec §14 row, or None (tools r1-m6)."""
    if not ruling:
        return 'an out-of-scope row must cite its ruling'
    m = RULING_ROW.search(ruling)
    if not m:
        return 'an out-of-scope ruling must name a spec §14 row ("spec §14 row <n>")'
    if (row_exists or _spec_row_exists)(int(m.group(1))) is False:
        return f'its ruling names spec §14 row {m.group(1)}, which does not exist'
    return None


def lint(cmap, muts, names, sources, symbolic=None, copies=(), files=None, hcells=(), run_selftest=None,
         row_exists=None):
    """`copies`: (check, src file, copy file, expression); `files`: path -> text for those files; `hcells`: the test
    names defined under test/hedera/."""
    errs = gate_assignment(cmap, muts, hcells)
    for chk, srcf, copyf, expr in copies:
        for f in (srcf, copyf):
            n = (files or {}).get(f, '').count(expr)
            if n != 1:
                errs.append(f'{chk}: the copied expression occurs {n} times in {f} (it must stay one exact copy)')
        if any(chk in r.get('symbolic', []) for r in cmap['rows']):
            errs.append(f'{chk} runs on a copy of a src expression: it is not row evidence')
    by_id = {m['id']: m for m in muts}
    inrow = set()
    for r in cmap['rows']:
        rid = r.get('id', '?')
        if r.get('status') == 'out of scope':  # g4 D4: a cut row cites the ruling and claims no evidence
            why = ruling_problem(r.get('ruling'), row_exists)
            if why:
                errs.append(f'{rid}: {why}')
            for col in ('cells', 'invariants', 'mutants', 'named', 'selftests'):
                if r.get(col):
                    errs.append(f'{rid}: an out-of-scope row names {col}')
            continue
        if r.get('gate') not in REACHED:
            if r.get('status') != 'pending gate':
                errs.append(f'{rid}: a row of an unreached gate must say "pending gate"')
            # its mutants belong to it already (checked in full once its gate is reached); a name must still exist
            for mid in r.get('mutants', []):
                if mid in by_id:
                    inrow.add(mid)
                else:
                    errs.append(f'{rid}: unknown mutant {mid}')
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
        for cell, ids in (r.get('named') or {}).items():  # g4 D4: an attack cell named by exact test ID
            if not ids:
                errs.append(f'{rid}: {cell} names no test')
            for t in ids:
                if t not in names:
                    errs.append(f'{rid}: {cell} names a test that does not exist: {t}')
                elif not any(re.search(p, t) for p in r.get('cells', [])):
                    errs.append(f'{rid}: {cell} names {t}, which no cell pattern of the row matches')
        for cell, cmd in (r.get('selftests') or {}).items():
            res = (run_selftest or _run_selftest)(cmd)
            if res is not True:
                errs.append(f'{rid}: {cell} selftest `{cmd}` {res}')
        for inv in r.get('invariants', []):
            if f'invariant_{inv}' not in names:
                errs.append(f'{rid}: no invariant_{inv}')
            row_tests.add(f'invariant_{inv}')
        for chk in r.get('symbolic', []):
            if chk not in names:
                errs.append(f'{rid}: no symbolic check {chk}')
            elif symbolic is not None and symbolic.get(chk) != 'PASS':
                errs.append(f'{rid}: symbolic check {chk} is {symbolic.get(chk, "not recorded")} in audits/g1/symbolic.json')
        for mid in r.get('mutants', []):
            m = by_id.get(mid)
            if not m:
                errs.append(f'{rid}: unknown mutant {mid}')
                continue
            inrow.add(mid)
            if m.get('status') not in ('KILLED', 'EQUIVALENT'):
                errs.append(f'{rid}: {mid} is {m.get("status")}')
            if m.get('status') == 'KILLED':
                # the tests that actually failed under the mutant (recorded by mutate.py --write), never the pattern
                killers = set(m.get('killed_by') or [])
                if not killers:
                    errs.append(f'{rid}: {mid} is KILLED but records no failing test (re-run mutate.py --write)')
                elif not killers & row_tests:
                    errs.append(f'{rid}: {mid} is killed by no test of this row ({sorted(killers)})')
    for m in muts:
        if m['id'] not in inrow:
            errs.append(f'mutant in no claim row: {m["id"]}')
    for path, text in sources.items():
        for g in guards(text):
            ln, stmt, k = g[0], g[1], g[2]
            if k is None:
                errs.append(f'{path}:{ln} an unbalanced guard: {stmt[:90]}')
                continue
            orig, cov = covering(muts, path, text, g)
            for i, c in enumerate(orig):
                if i not in cov:
                    errs.append(f'{path}:{ln} {g[5]} clause {i + 1} of {len(orig)} has no mutant: {c[:70]}')
    return errs


def selftest():
    names = {'test_A_x', 'invariant_I', 'check_s'}
    K = lambda i, f, r: {'id': i, 'status': 'KILLED', 'kill': 'test_A_x', 'killed_by': ['test_A_x'], 'file': 's.sol',
                         'find': f, 'replace': r}
    row = lambda ms: {'rows': [{'id': 'R', 'gate': 'G1', 'cells': ['test_A_'], 'invariants': ['I'], 'mutants': ms}]}

    def errs(src, muts):  # the guard errors only (the row columns are checked at the end)
        return [x for x in lint(row([m['id'] for m in muts]), muts, names, {'s.sol': src}) if ' clause ' in x]

    # a two-clause guard: one mutant per clause passes; drop one and that clause is reported
    src = 'function f() {\n if (a || b) revert X();\n}'
    m1, m2 = K('MU-1', 'a || b', 'false || b'), K('MU-2', 'b) revert', 'false) revert')
    assert errs(src, [m1, m2]) == [], errs(src, [m1, m2])
    assert errs(src, [m1]) == ['s.sol:2 if clause 2 of 2 has no mutant: b'], errs(src, [m1])
    # a KILLED whole-guard mutant does not cover a two-clause guard; an EQUIVALENT marked "guard" does
    mw = K('MU-3', 'if (a || b) revert X();', 'if (false) revert X();')
    assert len(errs(src, [mw])) == 2, errs(src, [mw])
    eq = {'id': 'MU-4', 'status': 'EQUIVALENT', 'covers': 'guard', 'anchors': [{'file': 's.sol', 'find': 'if (a || b) revert X();'}]}
    assert errs(src, [eq]) == [], errs(src, [eq])
    eqb = {'id': 'MU-5', 'status': 'EQUIVALENT', 'covers': ['b'], 'anchors': [{'file': 's.sol', 'find': 'if (a || b) revert X();'}]}
    assert errs(src, [m1, eqb]) == [], errs(src, [m1, eqb])
    # (e-M1 fixtures) an assembly guard, a ternary, require, two guards on one line: each found and each needs a mutant
    for src, want in (('function f() { assembly { if eq(z, 32) { returndatacopy(0, 0, 32) } } }', 'asm'),
                      ('function f() { y = a > b ? a - b : 0; }', 'ternary'),
                      ('function f() { require(a, "x"); }', 'require'),
                      ('function f() { if(a) revert A(); }', 'if')):
        e = errs(src, [])
        assert len(e) == 1 and f' {want} clause 1 of 1' in e[0], (src, e)
    src = 'function f() { if (a) x = 1; if (b) revert B(); }'
    e = errs(src, [K('MU-6', 'if (a) x', 'if (false) x')])
    assert e == ['s.sol:1 if clause 1 of 1 has no mutant: b'], e
    # (e-M1) an action-only change and an added conjunct cover nothing; a dropped or negated condition does
    src = 'function f() {\n if (c) revert A();\n}'
    for m in (K('MU-7', 'revert A();', 'revert B();'), K('MU-8', 'if (c)', 'if (c && d)')):
        assert errs(src, [m]) == ['s.sol:2 if clause 1 of 1 has no mutant: c'], (m['id'], errs(src, [m]))
    for m in (K('MU-9', 'if (c)', 'if (true)'), K('MU-10', 'if (c)', 'if (!c)'), K('MU-11', ' if (c) revert A();', '')):
        assert errs(src, [m]) == [], (m['id'], errs(src, [m]))
    # the same statement in two places: a tagged find covers only its own
    src = 'function f() {\n // [MU-12]\n if (q) revert A();\n}\nfunction g() {\n if (q) revert A();\n}'
    e = errs(src, [K('MU-12', '// [MU-12]\n if (q) revert A();', '// [MU-12]\n if (false) revert A();')])
    assert e == ['s.sol:6 if clause 1 of 1 has no mutant: q'], e
    # a multi-line guard with a comment inside
    src = 'function f() {\n if (\n x != y\n // [MU-13]\n ) revert Z();\n}'
    assert errs(src, [K('MU-13', 'x != y', 'x == y')]) == []
    assert any('if clause 1 of 1 has no mutant' in x for x in errs(src, []))
    # rows: an orphan mutant, a missing invariant, a killer outside the row, an unreached row not marked, a symbolic
    # check that does not exist
    src = 'function f() {\n if (c) revert A();\n}'
    m9 = K('MU-9', 'if (c)', 'if (true)')
    bad = {'rows': [{'id': 'R', 'gate': 'G1', 'cells': ['test_Z'], 'invariants': ['J'], 'mutants': [],
                     'symbolic': ['check_nope']}, {'id': 'L', 'gate': 'G3'}]}
    e = lint(bad, [m9], names | {'test_Z'}, {'s.sol': src})
    for want in ('mutant in no claim row: MU-9', 'no invariant_J', 'pending gate', 'no symbolic check check_nope'):
        assert any(want in x for x in e), (want, e)
    bad['rows'][0].update(mutants=['MU-9'], invariants=['I'], symbolic=['check_s'])
    e = lint(bad, [m9], names | {'test_Z'}, {'s.sol': src}, {'check_s': 'PASS'})
    assert any('killed by no test of this row' in x for x in e), e
    # (e-m1) the kill PATTERN may name a row test, but only an out-of-row test actually failed: refused
    m9b = dict(m9, kill='test_Z|test_A_x', killed_by=['test_A_x'])
    e = lint(bad, [m9b], names | {'test_Z'}, {'s.sol': src}, {'check_s': 'PASS'})
    assert any('killed by no test of this row' in x for x in e), e
    e = lint(bad, [dict(m9b, killed_by=['test_Z'])], names | {'test_Z'}, {'s.sol': src}, {'check_s': 'PASS'})
    assert not any('killed by no test' in x for x in e), e
    e = lint(bad, [dict(m9b, killed_by=[])], names | {'test_Z'}, {'s.sol': src}, {'check_s': 'PASS'})
    assert any('records no failing test' in x for x in e), e
    e = lint(bad, [dict(m9b, killed_by=['test_Z'])], names | {'test_Z'}, {'s.sol': src}, {'check_s': 'FAIL'})
    assert any('is FAIL in audits/g1/symbolic.json' in x for x in e), e
    # (r2 e-m6) probe 1: an asm and() has one clause per operand; dropping one operand covers only that one
    src = 'function f() { assembly { if and(a, eq(z, 32)) { returndatacopy(0, 0, 32) } } }'
    e = errs(src, [K('MU-14', 'if and(a, eq(z, 32))', 'if a')])  # drops eq(z, 32) only
    assert e == ['s.sol:1 asm clause 1 of 2 has no mutant: a'], e
    e = errs(src, [K('MU-14', 'if and(a, eq(z, 32))', 'if eq(z, 32)')])  # drops a only
    assert e == ['s.sol:1 asm clause 2 of 2 has no mutant: eq(z, 32)'], e
    assert errs(src, [K('MU-14', 'if and(a, eq(z, 32))', 'if a'), K('MU-19', 'if and(a, eq(z, 32))', 'if eq(z, 32)')]) == []
    # probe 2: two guards on one line, operands named so the sort order cannot hide a mismatch
    src = 'function f() { if (a) x = 1; if (z) revert B(); }'
    assert errs(src, [K('MU-15', 'if (a) x', 'if (false) x')]) == ['s.sol:1 if clause 1 of 1 has no mutant: z']
    e = errs(src, [K('MU-16', 'x = 1', 'x = 2')])
    assert sorted(e) == ['s.sol:1 if clause 1 of 1 has no mutant: a', 's.sol:1 if clause 1 of 1 has no mutant: z'], e
    assert errs(src, [K('MU-15', 'if (a) x', 'if (false) x'), K('MU-17', 'if (z)', 'if (!z)')]) == []
    # probe 3: a ternary's condition runs back past ==, !=, <=, >= to the assignment
    for cmp in ('==', '!=', '<=', '>='):
        src = f'function f() {{ y = p && q {cmp} r ? 1 : 0; }}'
        e = errs(src, [K('MU-18', f'{cmp} r ?', f'{cmp} s ?')])
        assert e == ['s.sol:1 ternary clause 1 of 2 has no mutant: p'], (cmp, e)
    # (r3 e-m7) an asm and() inside iszero: each operand is a clause; a nested ternary: each condition is its own
    src = 'function f() { assembly { if iszero(and(a, z)) { revert(0, 0) } } }'
    e = errs(src, [K('MU-20', 'iszero(and(a, z))', 'iszero(z)')])
    assert e == ['s.sol:1 asm clause 2 of 2 has no mutant: not z'], e
    assert errs(src, [K('MU-20', 'iszero(and(a, z))', 'and(a, z)')]) == []  # the iszero dropped: both
    src = 'function f() { y = a ? b : c ? d : e; }'
    e = errs(src, [K('MU-21', 'a ?', 'true ?')])
    assert e == ['s.sol:1 ternary clause 1 of 1 has no mutant: c'], e
    assert errs(src, [K('MU-21', 'a ?', 'true ?'), K('MU-22', 'c ?', 'false ?')]) == []
    # probe 4: the copy check runs inside lint()
    cp = [('check_c', 'a.sol', 'b.sol', 'h(x)')]
    rows = {'rows': []}
    assert lint(rows, [], names, {}, None, cp, {'a.sol': 'h(x)', 'b.sol': 'h(x)'}) == []
    e = lint(rows, [], names, {}, None, cp, {'a.sol': 'h(x) h(x)', 'b.sol': 'h(x)'})
    assert e == ['check_c: the copied expression occurs 2 times in a.sol (it must stay one exact copy)'], e
    e = lint({'rows': [{'id': 'R', 'gate': 'G3', 'status': 'pending gate', 'symbolic': ['check_c']}]}, [], names, {},
             None, cp, {'a.sol': 'h(x)', 'b.sol': 'h(x)'})
    assert e == ['check_c runs on a copy of a src expression: it is not row evidence'], e
    # (h3-m2, h2-m3) a Hedera mutant or cell outside every Hedera-gated row is refused; inside a GH1 row it is not
    hm = dict(K('MU-30', 'if (h)', 'if (false)'), file='src/hedera/h.sol')
    heq = {'id': 'MU-31', 'status': 'EQUIVALENT', 'covers': 'guard', 'anchors': [{'file': 'src/hedera/h.sol', 'find': 'if (h)'}]}
    g1 = {'rows': [{'id': 'R', 'gate': 'G1', 'cells': ['test_A_', 'test_H_'], 'invariants': ['I'], 'mutants': ['MU-30', 'MU-31']}]}
    e = gate_assignment(g1, [hm, heq], {'test_H_x'})
    for want in ('Hedera mutant MU-30 is not assigned', 'Hedera mutant MU-31 is not assigned',
                 'Hedera cell test_H_x is not assigned'):
        assert any(want in x for x in e), (want, e)
    gh = {'rows': [{'id': 'H', 'gate': 'GH1', 'cells': ['test_H_'], 'invariants': ['I'], 'mutants': ['MU-30', 'MU-31']}]}
    assert gate_assignment(gh, [hm, heq], {'test_H_x', 'invariant_I'}) == [], gate_assignment(gh, [hm, heq], {'test_H_x'})
    e = gate_assignment({'rows': gh['rows'] + [{'id': 'P', 'gate': 'GZ', 'status': 'pending gate'}]}, [hm], {'test_H_x'})
    assert e == ["P: unknown gate 'GZ' (known: " + str(sorted(GATES)) + ')'], e
    e = gate_assignment({'rows': [dict(gh['rows'][0], cells=['test_Q_'])]}, [hm], {'test_H_x', 'test_H_y'})
    assert e == ['Hedera cell test_H_x is not assigned to a gate', 'Hedera cell test_H_y is not assigned to a gate'], e
    # and lint() runs it
    e = lint(g1, [hm], names | {'test_H_x'}, {}, hcells={'test_H_x'})
    assert any('Hedera cell test_H_x is not assigned' in x for x in e), e
    # (g4 D4) a named test ID must exist and sit under a row cell pattern; a named selftest must pass. Each refusal
    # has a positive control: the same row with a real test ID and a passing selftest is clean.
    base = {'id': 'R', 'gate': 'G1', 'cells': ['test_A_'], 'invariants': ['I'], 'mutants': []}
    ok = lambda c: True if c == 'good selftest' else 'failed (exit 1): x'
    clean = {'rows': [dict(base, named={'A3': ['test_A_x']}, selftests={'A12': 'good selftest'})]}
    e = [x for x in lint(clean, [], names, {}, run_selftest=ok) if 'A3' in x or 'A12' in x]
    assert e == [], e
    for bad_row, want in ((dict(base, named={'A3': ['test_A_gone']}), 'A3 names a test that does not exist: test_A_gone'),
                          (dict(base, named={'A3': ['check_s']}), 'A3 names check_s, which no cell pattern'),
                          (dict(base, named={'A3': []}), 'A3 names no test'),
                          (dict(base, selftests={'A12': 'bad selftest'}), 'A12 selftest `bad selftest` failed')):
        e = lint({'rows': [bad_row]}, [], names, {}, run_selftest=ok)
        assert any(want in x for x in e), (want, e)
    oos = dict(base, status='out of scope', ruling='spec §14 row 43', cells=[], invariants=[], mutants=[])
    assert lint({'rows': [oos]}, [], names, {}) == [], lint({'rows': [oos]}, [], names, {})
    e = lint({'rows': [dict(oos, ruling='', cells=['test_A_'])]}, [], names, {})
    assert any('must cite its ruling' in x for x in e) and any('out-of-scope row names cells' in x for x in e), e
    # tools r1-m6: the ruling names an existing spec §14 row; a ruling with no row, or a row that does not exist, is
    # refused; the real row 43 passes through spec-section.py (control)
    rows = lambda n: n == 43
    assert lint({'rows': [oos]}, [], names, {}, row_exists=rows) == [], 'PC: ruling names row 43'
    e = lint({'rows': [dict(oos, ruling='owner said so in s10')]}, [], names, {}, row_exists=rows)
    assert any('must name a spec §14 row' in x for x in e), ('m6 no row', e)
    e = lint({'rows': [dict(oos, ruling='spec §14 row 9999')]}, [], names, {}, row_exists=rows)
    assert any('row 9999, which does not exist' in x for x in e), ('m6 missing row', e)
    if os.path.isfile(SPEC_SECTION):
        assert _spec_row_exists(43) is True and _spec_row_exists(9999) is False, 'spec-section row lookup'
    assert 'names no script' in _run_selftest('script/lint/nope.py selftest')
    # tools r1-M1: an exit 0 without a selftest line is refused; the real selftest passes (control)
    assert _run_selftest('script/lint/no_admin.py') is not True, 'a plain lint run counted as a selftest'
    assert _run_selftest('script/lint/no_admin.py selftset') is not True, 'a typo counted as a selftest'
    assert _run_selftest('script/lint/no_admin.py selftest') is True, 'PC: the real selftest'
    # tools r1-m1: both selftest spellings select the selftest, no argument the lint, anything else is refused
    assert _mode(['selftest']) == _mode(['--selftest']) == 'selftest', 'm1 PC: both spellings'
    assert _mode([]) == 'lint', 'm1 PC: no argument lints'
    for bad in (['bogus'], ['selftset'], ['--selftest', 'x'], ['-v']):
        assert _mode(bad) is None, ('m1: unknown argument not refused', bad)
    print('claim-map selftest OK')


def _mode(argv):
    if argv in (['selftest'], ['--selftest']):
        return 'selftest'
    return 'lint' if not argv else None


if __name__ == '__main__':
    mode = _mode(sys.argv[1:])
    if mode is None:
        print('usage: claim_map.py [selftest | --selftest]', file=sys.stderr)
        sys.exit(2)
    if mode == 'selftest':
        selftest()
        sys.exit(0)
    cmap = json.load(open(os.path.join(ROOT, 'audits/claim-map.json')))
    muts = json.load(open(os.path.join(ROOT, 'audits/mutants.json')))['mutants']
    srcs = {p: open(os.path.join(ROOT, p)).read() for p in SRC}
    sp = os.path.join(ROOT, 'audits/g1/symbolic.json')
    sym = {r['check']: r['result'] for r in json.load(open(sp))['results']} if os.path.exists(sp) else {}
    files = {f: open(os.path.join(ROOT, f)).read() for c in COPIES for f in c[1:3]}
    errs = lint(cmap, muts, test_names(), srcs, sym, COPIES, files, test_names(sub=os.path.join('test', 'hedera')))
    for e in errs:
        print(e)
    gated = sum(1 for r in cmap['rows'] if r.get('gate') in REACHED and r.get('status') != 'out of scope')
    cut = sum(1 for r in cmap['rows'] if r.get('status') == 'out of scope')
    print(f'claim-map lint: {len(errs)} error(s); {gated} rows checked, '
          f'{len(cmap["rows"]) - gated - cut} pending a later gate, {cut} out of scope; {len(muts)} mutants')
    if not os.path.isfile(SPEC_SECTION) and cut:
        print('note: internal/tools/spec-section.py is absent; out-of-scope rulings checked for a row name only')
    sys.exit(1 if errs else 0)
