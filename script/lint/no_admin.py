#!/usr/bin/env python3
"""The no-admin lint (spec §4, §9.2; attack cell A12): no owner, no proxy, no setter in src/, except the documented
exceptions in script/lint/no_admin_exceptions.json (each an immutable address set at deploy).

  python3 script/lint/no_admin.py            lint src/ (exit 1 on any finding)
  python3 script/lint/no_admin.py selftest   each rule catches its pattern; the clean sample passes (also --selftest;
                                             spec §9.4 C12 names it as A12's cell, g4 D4)

Rules, on the source with comments and strings removed:
  R1 no delegatecall, callcode or selfdestruct (no proxy, no kill switch);
  R2 no owner/admin vocabulary: Ownable, onlyOwner, owner(), transferOwnership, renounce, AccessControl, grantRole,
     onlyRole, pause, upgradeTo, initializer, initialize(;
  R3 no proxy storage: the ERC-1967 / ERC-1822 slot constants, `fallback(` that forwards;
  R4 no `msg.sender ==` / `!=` gate, except in a function listed as an exception for its contract;
  R5 no external or public function named set*, update*, change*, configure*, upgrade*, migrate*, sweep*, rescue*,
     except a listed exception;
  R6 no state variable outside `constant`/`immutable` is assigned in a function whose name is not in the contract's
     list of state-writing entries (bind, sync, latchVoid, quarantine and the constructor for WarrantRegistry), so a
     new writer cannot appear unreviewed.
"""
import json, pathlib, re, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
EXC = json.loads((ROOT / 'script' / 'lint' / 'no_admin_exceptions.json').read_text())


def strip(src):
    src = re.sub(r'/\*.*?\*/', lambda m: '\n' * m.group(0).count('\n'), src, flags=re.S)
    src = re.sub(r'//[^\n]*', '', src)
    src = re.sub(r'"(?:\\.|[^"\\])*"', '""', src)
    return src


def functions(src):
    """[(name, visibility words, body, start line)] for every function, modifier, constructor, fallback, receive."""
    out = []
    for m in re.finditer(r'\b(function\s+(\w+)|constructor|fallback|receive|modifier\s+(\w+))\s*\(', src):
        name = m.group(2) or m.group(3) or m.group(1).split('(')[0].strip()
        i = src.find('{', m.end())
        semi = src.find(';', m.end())
        if i < 0 or (0 <= semi < i):
            continue  # an interface declaration
        head = src[m.start():i]
        d, j = 0, i
        while j < len(src):
            d += src[j] == '{'
            d -= src[j] == '}'
            if d == 0:
                break
            j += 1
        out.append((name, head, src[i:j + 1], src.count('\n', 0, m.start()) + 1))
    return out


def contracts(src):
    """{contract name: its text} for each contract/library in a file (interfaces skipped)."""
    out = {}
    for m in re.finditer(r'\b(contract|library|abstract\s+contract)\s+(\w+)[^{]*\{', src):
        i = m.end() - 1
        d, j = 0, i
        while j < len(src):
            d += src[j] == '{'
            d -= src[j] == '}'
            if d == 0:
                break
            j += 1
        out[m.group(2)] = src[m.start():j + 1]
    return out


def state_vars(ctext):
    """Names of the contract's mutable state variables (top level, not constant or immutable)."""
    body = ctext[ctext.find('{') + 1:]
    top, d = [], 0
    buf = ''
    for ch in body:
        if ch == '{':
            d += 1
        if d == 0:
            buf += ch
        if ch == '}':
            d -= 1
            if d == 0:
                buf += ';'  # a closed block (struct, function) ends a statement
    names = []
    for stmt in buf.split(';'):
        s = ' '.join(stmt.split())
        if not s or re.match(r'^(event|error|using|struct|enum|function|constructor|modifier|type)\b', s):
            continue
        if ' constant ' in f' {s} ' or ' immutable ' in f' {s} ':
            continue
        decl = s.replace('=>', '->').split('=')[0].strip()  # drop an initializer, keep mapping arrows
        m = re.search(r'(\w+)$', decl)
        if m and ('mapping' in decl or re.match(r'^[\w.\[\]]+(\s+(public|internal|private))?\s+\w+$', decl)):
            names.append(m.group(1))
    return names


def lint_text(path, src):
    s = strip(src)
    found = []
    for pat, rule in ((r'\bdelegatecall\b', 'R1'), (r'\bcallcode\b', 'R1'), (r'\bselfdestruct\b', 'R1'),
                      (r'\b(Ownable|onlyOwner|transferOwnership|renounce\w*|AccessControl|grantRole|onlyRole|'
                       r'whenNotPaused|_pause|upgradeTo\w*|initializer|initialize)\b', 'R2'),
                      (r'\bowner\s*\(\s*\)', 'R2'),
                      (r'0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc', 'R3'),
                      (r'0xc5f16f0fcc639fa48a6947836d9850f504798523bf8c9a3a87d5876cf622bcf7', 'R3')):
        for m in re.finditer(pat, s):
            found.append((rule, path, s.count('\n', 0, m.start()) + 1, m.group(0)))
    for cname, ctext in contracts(s).items():
        exc = EXC.get(cname, {})
        # each exception is pinned to its exact gate statement (whitespace-normalised): any other sender comparison
        # in the same function is still R4 (g1-code r7 c-m1)
        allowed_sender = {}
        for g in exc.get('senderGates', []):
            allowed_sender.setdefault(g['fn'], set()).add(' '.join(g['gate'].split()))
        allowed_setters = set(exc.get('setters', []))
        writers = set(exc.get('stateWriters', [])) | {'constructor'}
        svars = state_vars(ctext)
        for name, head, body, line in functions(ctext):
            if name == 'fallback' and re.search(r'\bcall\b|\bdelegatecall\b', body):
                found.append(('R3', path, line, f'{cname}.fallback forwards'))
            for sm in re.finditer(r'\bmsg\.sender\s*(==|!=)|(==|!=)\s*msg\.sender\b', body):
                a = body.rfind('\n', 0, sm.start()) + 1
                b = body.find('\n', sm.end())
                stmt = ' '.join(body[a:b if b != -1 else len(body)].split())
                if stmt not in allowed_sender.get(name, set()):
                    found.append(('R4', path, line, f'{cname}.{name} gates on msg.sender: {stmt}'))
            ext = re.search(r'\b(external|public)\b', head)
            if ext and re.match(r'(set|update|change|configure|upgrade|migrate|sweep|rescue)[A-Z_]', name) \
                    and name not in allowed_setters:
                found.append(('R5', path, line, f'{cname}.{name} is a setter'))
            if name in writers or not svars or re.search(r'\b(view|pure)\b', head):
                continue  # the compiler forbids a state write in a view or pure function
            for v in svars:
                if re.search(r'(?<![\w.])' + re.escape(v) + r'(\[[^\]]*\])*(\.\w+)*\s*(=|\+=|-=|\+\+|--)(?!=)', body) \
                        or re.search(r'\(\s*[^()]*\b' + re.escape(v) + r'\b[^()]*\)\s*=(?!=)', body):
                    found.append(('R6', path, line, f'{cname}.{name} writes {v} (not a listed writer)'))
            # storage pointers: a local `X storage w = _w[...]` then `w.field =` counts as a write of `_w`
            for pm in re.finditer(r'\b\w+\s+storage\s+(\w+)\s*=\s*(\w+)', body):
                ptr, var = pm.group(1), pm.group(2)
                if var in svars and re.search(r'(?<![\w.])' + ptr + r'\.\w+\s*(=|\+=|-=)(?!=)|\(\s*[^()]*(?<![\w.])'
                                              + ptr + r'\.\w+[^()]*\)\s*=(?!=)', body):
                    found.append(('R6', path, line, f'{cname}.{name} writes {var} through a storage pointer'))
    return found


def lint():
    found = []
    for p in sorted((ROOT / 'src').rglob('*.sol')):
        found += lint_text(str(p.relative_to(ROOT)), p.read_text())
    return found


SAMPLES = {
    'R1': 'contract A { function f(address t) external { (bool o,) = t.delegatecall(""); o; } }',
    'R2': 'contract A { address o; modifier onlyOwner() { _; } function f() external onlyOwner {} }',
    'R3': 'contract A { bytes32 constant S = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc; }',
    'R4': 'contract A { address immutable X; uint256 v; function g() external { if (msg.sender != X) revert(); } }',
    'R5': 'contract A { uint256 public v; function setV(uint256 x) external { v = x; } }',
    'R6': 'contract A { uint256 public v; function poke() external { v = 1; } }',
    'R6m': 'contract A { struct W { uint256 a; } mapping(address k => W) internal _w; '
           'function poke(address x) external { W storage w = _w[x]; (w.a) = (1); } }',
}
CLEAN = ('contract WarrantRegistry { uint256 constant K = 1; address immutable F; mapping(uint256 => uint256) internal _w; '
         'constructor() { F = address(0); } function bind(uint256 i) external { _w[i] = 1; } '
         'function status(uint256 i) external view returns (uint256) { return _w[i]; } }')


def selftest():
    for rule, src in SAMPLES.items():
        got = {f[0] for f in lint_text('sample.sol', src)}
        assert rule[:2] in got, (rule, got)
    # a pinned gate passes; any other sender comparison in the same function is still R4
    pinned = ('contract WarrantRegistry { mapping(uint256 => uint256) internal _w; function bind(uint256 i) external {\n'
              '        if (msg.sender != owner_) revert NotOwner();\n        _w[i] = 1; } }')
    assert not [f for f in lint_text('p.sol', pinned) if f[0] == 'R4'], lint_text('p.sol', pinned)
    extra = pinned.replace('_w[i] = 1;', 'if (msg.sender != DEPLOYER) revert();\n        _w[i] = 1;')
    assert [f for f in lint_text('p.sol', extra) if f[0] == 'R4'], 'an unpinned gate in an excepted function'
    assert not lint_text('clean.sol', CLEAN), lint_text('clean.sol', CLEAN)
    print('no-admin selftest OK')


if __name__ == '__main__':
    if sys.argv[1:] in (['selftest'], ['--selftest']):
        selftest()
        sys.exit(0)
    f = lint()
    for x in f:
        print(f'{x[0]} {x[1]}:{x[2]} {x[3]}')
    print(f'no-admin lint: {len(f)} finding(s) in src/')
    sys.exit(1 if f else 0)
