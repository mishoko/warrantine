#!/usr/bin/env python3
"""The public text of deviation 003, applied in the commit that records its anchor (never before): the anchor block
replaces "003: anchor pending" in README.md and DISCLOSURE.md (read from audits/deviations/003.anchor.json, never
typed), the referee joins README's list of our pieces, and DISCLOSURE.md gains the referee bullet. Refuses unless 003
is anchored. Then run: status.py write, claims-lint, status.py check. Usage: publish_003.py
"""
import json, pathlib, sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
A = ROOT / 'audits' / 'deviations' / '003.anchor.json'
PENDING = ' (003: anchor pending; it deploys the licence registry and binds both Ethereum agents)'


def edit(path, pairs):
    p = ROOT / path
    s = p.read_text()
    for a, b in pairs:
        if s.count(a) != 1:
            sys.exit(f'refused: {path}: {s.count(a)} matches for {a[:60]!r}')
        s = s.replace(a, b)
    p.write_text(s)


def main():
    if not A.exists():
        sys.exit('refused: 003 is not anchored')
    blk = f"{json.loads(A.read_text())['block']:,}"
    edit('README.md', [
        ('002 in block 12,266,109' + PENDING + '.',
         f'002 in block 12,266,109, 003 in block {blk}. 003 deploys the licence registry, binds both Ethereum agents to '
         'their vaults under the pre-registered terms, and adds the keeper\'s referee calls (see '
         '[DISCLOSURE.md](DISCLOSURE.md)); it changes no warrant parameter.'),
        ('The relayer that mirrors the mainnet price to Sepolia and refreshes the hook\'s reference;',
         'The relayer that mirrors the mainnet price to Sepolia, refreshes the hook\'s reference, and calls the licence '
         'registry\'s open referee functions (including quarantine when a vault\'s record proves a breach);')])
    edit('DISCLOSURE.md', [
        ('in block 12,266,109' + PENDING + '.',
         f'in block 12,266,109; deviation 003, which deploys the licence registry and binds both Ethereum agents, in '
         f'block {blk}.'),
        ('- The Sepolia pair is two mock tokens',
         '- The same relayer, as a referee, calls the licence registry\'s open functions once per 20-block window: '
         '`sync` once a vault\'s running total lags it by 8 or more closed epochs (it adds them), `latchVoid` while a void licence is not yet '
         'latched, and `quarantine` in the window after a vault\'s own measured record proves a breach (the call first '
         'latches a void licence, if the owner or wallet changed; if the ERC-8004 write fails, the response stays '
         'pending until anyone calls again). That last choice is ours and was decided before the agents were bound. '
         'Anyone else can make each call first, and the result is the same whoever calls.\n'
         '- The Sepolia pair is two mock tokens')])
    print(f'003 public text applied (anchor block {blk})')


if __name__ == '__main__':
    main()
