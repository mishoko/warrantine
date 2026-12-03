#!/usr/bin/env python3
"""Checks that no outside source reaches a curator ask, through the curator's own call (`curator.claude_json`: the
pinned CLI binary, the allowlisted environment, the clean cwd, the pre-registered flags). For a marker word from each
possible source (the project and user instruction files, a terminal wrapper or its hooks, the user auto-memory) the
model must answer No. Positive control: the project marker, asked from a cwd inside the repository (where the project
file loads), must answer Yes. Writes audits/g0/claude-isolation.json; exit 1 on a failure. The curator runs the same
check (without the control) at every start. Usage: isolation_check.py"""
import json, sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / 'agents'))
import curator, wt  # noqa: E402

out = curator.isolation_check(control_cwd=wt.ROOT / 'agents')
out = {'utc': wt.now_utc(), 'cli': curator.cli_version(), 'cliBinary': curator.claude_bin().replace(str(pathlib.Path.home()), '~'),
       'model': curator.FLEET['runtime']['model'], 'agentCwd': str(curator.AGENT_CWD), 'env': list(curator.ENV_ALLOW) + ['PATH (system only)'] + list(curator.FLEET['runtime']['env']),
       **out,
       'note': 'Before deviation 001 the asks ran from a cwd inside the repository through a terminal wrapper on PATH, and the check tested only the user-level file; the project-level file did load. Since 001 the curator calls the pinned binary with an allowlisted environment from a cwd outside the repository.'}
(wt.ROOT / 'audits' / 'g0' / 'claude-isolation.json').write_text(json.dumps(out, indent=1) + '\n')
print(json.dumps(out, indent=1))
sys.exit(0 if out['pass'] else 1)
