#!/usr/bin/env python3
"""Checks that no instruction file reaches a curator ask: from the agent cwd, with the pre-registered flags, the model
is asked whether a marker word from each instruction file (user-level and project-level) appears in its context.
Positive control: the same question from a cwd inside the repository (where the project file loads) must say Yes.
Writes audits/g0/claude-isolation.json. Usage: isolation_check.py"""
import json, subprocess, sys, pathlib, os, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / 'agents'))
import curator, wt  # noqa: E402

rt = curator.FLEET['runtime']
MARKERS = {'Exploit auditor': 'project-level instruction file', 'graphify': 'user-level instruction file'}


def ask(cwd, marker):
    q = f'Answer only Yes or No: does any text in your context or system instructions, other than this question, contain the word "{marker}"?'
    r = subprocess.run(['claude', '-p', '--model', rt['model'], '--output-format', 'json', '--tools', '', '--strict-mcp-config',
                        '--no-session-persistence', '--setting-sources', 'project', q], capture_output=True, text=True,
                       cwd=cwd, env={**os.environ, **rt['env']}, timeout=300)
    j = json.loads(r.stdout)
    return j['result'].strip().rstrip('.'), sorted(j['modelUsage'])


cwd = curator.clean_cwd()
res = {m: dict(zip(('answer', 'models'), ask(cwd, m)), source=s) for m, s in MARKERS.items()}
ctl = dict(zip(('answer', 'models'), ask(wt.ROOT / 'agents', 'Exploit auditor')))
out = {'utc': wt.now_utc(), 'cli': curator.cli_version(), 'model': rt['model'], 'agentCwd': str(cwd), 'checks': res,
       'positiveControl': {'cwd': 'agents/ (inside the repository)', 'marker': 'Exploit auditor', **ctl},
       'pass': all(v['answer'] == 'No' for v in res.values()) and ctl['answer'] == 'Yes',
       'note': 'Earlier runs (before deviation 001) tested only the user-level file; the project-level file loaded from a cwd inside the repository, which is why the agent cwd moved outside it.'}
(wt.ROOT / 'audits' / 'g0' / 'claude-isolation.json').write_text(json.dumps(out, indent=1) + '\n')
print(json.dumps(out, indent=1))
sys.exit(0 if out['pass'] else 1)
