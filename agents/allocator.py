#!/usr/bin/env python3
"""The allocator (spec §5): a Claude model that splits NEW test capital among the fund's ACTIVE agents. Its only
inputs are each agent's warrant check (status, rule, since block) and the book's measured numbers; its only action is
`WarrantFund.setWeights(uint16[] bps)` (only ALLOCATOR; affects only new allocations; reverts on a weight for a
non-ACTIVE agent; never touches status, recalls or withdrawals). Its stated reason is logged with every ask.

  python3 agents/allocator.py run [--dry] [--once] [--force-ask]
  python3 agents/allocator.py show      read-only: the state and the filled prompt's hash, no ask, no send

Asks: on each new fund deposit (`pendingDeposit` rose since it was last seen), when the last ask did not complete,
else every `allocatorPeriodicHours`; never sooner than `minAskGapMinutes` after the last ask; never at/after END_TIME.

Guardrails, in order (a refused decision sends nothing and is logged with its reason):
 1. the schema (the CLI enforces it, re-checked here): exactly {weights, why}; at most 3 entries of exactly
    {agentId, bps}, integers, 0 <= bps <= 10000; why at most 400 characters;
 2. every agentId is one of the fund's agentIds, none twice;
 3. a positive weight only for an agent whose warrant check reads ACTIVE, read again just before sending;
 4. the weights sum to 10000, or are all zero (fund nobody);
 5. the eth_call dry run of the exact `setWeights(bps)`, bps in the fund's agentIds() order, 0 for an agent not named.

Key: HED_ALLOCATOR (fleet.json `hedera.allocator.key`), which must equal the fund's immutable ALLOCATOR.
"""
import hashlib, json, sys, time, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import wt  # noqa: E402
import hfund  # noqa: E402
import hcurator  # noqa: E402
import curator as runtime  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
FLEET = runtime.FLEET
PROMPT = HERE / 'prompts' / 'allocator.md'
SCHEMA = HERE / 'schemas' / 'allocator.json'
FILES = ('agents/allocator.py', 'agents/hcurator.py', 'agents/hfund.py')
POLL = 60
TOTAL = 10_000


def config(fleet=None):
    h = (fleet or FLEET)['hedera']
    if not h.get('fund'):
        wt.refuse('hedera.fund is not in fleet.json yet (filled by script after the 296 deploy)')
    if 'minAskGapMinutes' not in h['params']:
        wt.refuse('hedera.params.minAskGapMinutes is not in fleet.json (deviation 004)')
    return h['allocator'], h['params'], h['fund']


# ------------------------------------------------------------------ state

def read_state(r, a):
    rnd = hfund.read_round(r, a['feed'])
    agents = []
    for aid in a['agentIds']:
        agents.append({'agentId': aid, 'licence': hfund.read_status(r, a['warrant'], aid),
                       'book': hfund.read_book(r, a['fund'], aid), 'mark': hfund.read_mark(r, a['fund'], aid)})
    pending = wt.to_int(r.call(a['fund'], 'pendingDeposit()(uint256)')[0])
    return {'block': r.block, 'round': rnd, 'agents': agents, 'pendingDeposit': pending, 'endTime': a['endTime']}


def shown(st, now, why, floor_pct):
    """The model's STATE: each agent's warrant check and measured numbers. No mandate, name or other free text."""
    ans = st['round']['answer']
    rows = []
    for g in st['agents']:
        b, lic = g['book'], g['licence']
        v = hfund.book_value_usd(b, ans)
        rows.append({'agentId': g['agentId'],
                     'licence': {'status': lic['status'], 'rule': lic['rule'], 'sinceBlock': lic['sinceBlock']},
                     'book': {'valueUsd': round(v, 6), 'tUSD': b['tusd'] / 1e6, 'HBAR': b['hbar'] / 1e8,
                              'shares': b['shares']},
                     'atLastFreshCheckpoint': hfund.drawdown(g['mark'], floor_pct),
                     'hoursSinceLastTrade': round((now - b['lastTrade']) / 3600, 2) if b['lastTrade'] else None,
                     'hoursSinceLastHeartbeat': round((now - b['lastHeartbeat']) / 3600, 2) if b['lastHeartbeat'] else None})
    return {'nowUtc': hfund.utc(now), 'trigger': why, 'hbarUsd': ans / 1e8,
            'chainlinkRound': {'roundId': st['round']['roundId'], 'updatedAtUtc': hfund.utc(st['round']['updatedAt'])},
            'newCapitalPendingUsd': st['pendingDeposit'] / 1e6, 'agents': rows}


def statuses(st):
    return {g['agentId']: g['licence']['status'] for g in st['agents']}


# ------------------------------------------------------------------ triggers and guardrails (pure)

def observe(st, mem):
    """A deposit is a rise of pendingDeposit over the last value seen; it stays owed an ask until one completes."""
    if st['pendingDeposit'] > mem.get('seenPending', 0):
        mem['depositOwed'] = True
    mem['seenPending'] = st['pendingDeposit']


def trigger(st, mem, p, now):
    if mem.get('lastAskTs') is None:
        return 'first ask'
    gap = now - mem['lastAskTs']
    if gap < p['minAskGapMinutes'] * 60:
        return None
    if mem.get('retry'):
        return 'retry: the last ask did not complete'
    if mem.get('depositOwed'):
        return 'new fund deposit'
    if gap >= p['allocatorPeriodicHours'] * 3600:
        return 'periodic check'
    return None


def check(dec, status_by_id, agent_ids):
    """Guardrails 1-4 (pure). Returns (ok, reason, bps array in agent_ids order)."""
    if not isinstance(dec, dict) or set(dec) != {'weights', 'why'}:
        return False, 'schema: wrong keys', None
    w, why = dec['weights'], dec['why']
    if not isinstance(why, str) or len(why) > 400:
        return False, 'schema: why', None
    if not isinstance(w, list) or len(w) > 3:
        return False, 'schema: weights', None
    out, seen = {aid: 0 for aid in agent_ids}, set()
    for e in w:
        if not isinstance(e, dict) or set(e) != {'agentId', 'bps'}:
            return False, 'schema: weight entry', None
        aid, bps = e['agentId'], e['bps']
        if any(isinstance(x, bool) or not isinstance(x, int) for x in (aid, bps)):
            return False, 'schema: agentId/bps not integers', None
        if not 0 <= bps <= TOTAL:
            return False, f'bps {bps} outside [0, {TOTAL}]', None
        if aid not in out:
            return False, f'agentId {aid} is not one of the fund\'s {list(agent_ids)}', None
        if aid in seen:
            return False, f'agentId {aid} twice', None
        seen.add(aid)
        if bps and status_by_id.get(aid) != 'ACTIVE':
            return False, f'a weight for agent {aid}, which is {status_by_id.get(aid)}, not ACTIVE', None
        out[aid] = bps
    total = sum(out.values())
    if total not in (0, TOTAL):
        return False, f'weights sum to {total}, not {TOTAL} or 0', None
    return True, 'ok' if total else 'ok: all zero (fund nobody)', [out[aid] for aid in agent_ids]


# ------------------------------------------------------------------ one ask

def ask_and_act(al, p, a, st, why, mem, statef, template, schema_text, dry, *, ask=None, send=None, reread=None,
                now=None):
    ask = ask or runtime.ask
    send = send or wt.send
    reread = reread or (lambda: read_state(hfund.Reader(), a))
    now = time.time() if now is None else now
    view = shown(st, now, why, p['maxDrawdownPct'])
    prompt = runtime.fill(template, {'perAgentCapUsd': p['perAgentCapUsd'], 'state_json': json.dumps(view, indent=1)})
    entry = {'kind': 'ask', 'trigger': why, 'block': st['block'], 'chainlinkRound': st['round'], 'state': view,
             'promptSha256': hashlib.sha256(prompt.encode()).hexdigest()}
    done = False
    try:
        dec, meta = ask(prompt, schema_text)
        entry.update(decision=dec, **meta)
        if isinstance(dec, dict):
            entry['statedReason'] = dec.get('why')
        ok, reason, bps = check(dec, statuses(st), a['agentIds']) if dec is not None else (False, 'no structured output', None)
        entry['guardrail'] = reason
        if ok:
            live = reread()  # the warrant check again, just before sending
            ok, reason, bps = check(dec, statuses(live), a['agentIds'])
            entry.update(guardrail=reason, liveBlock=live['block'], liveStatuses=statuses(live))
            if ok:
                entry['bps'] = bps
                arr = '[' + ','.join(str(x) for x in bps) + ']'
                try:
                    r = send(hfund.CHAIN, al['key'], a['fund'], hfund.SET_WEIGHTS, arr, purpose='allocator setWeights',
                             dry=dry, extra={'bps': bps, 'agentIds': a['agentIds']})
                    entry.update(sent=not dry, tx=r and r['tx'])
                    done = True
                except wt.Refused as e:
                    entry.update(sent=False, refusedBy='dry run or receipt', error=str(e)[:300])
                    if 'recorded as pending' in str(e):
                        raise
                except Exception as e:
                    entry.update(sent=False, error=wt.redact(str(e))[:300])
    except wt.Refused as e:
        entry.setdefault('error', str(e)[:300])
        if 'recorded as pending' in str(e):
            raise
    except Exception as e:
        entry.setdefault('error', wt.redact(str(e))[:300])
    finally:
        mem.update(lastAskTs=int(now), retry=not done)
        if done:
            mem.update(depositOwed=False, lastDecisionUtc=wt.now_utc())
        statef.write_text(json.dumps(mem))
        entry['completed'] = done
        e = wt.log(al['name'], **entry)
        print(json.dumps({k: e.get(k) for k in ('utc', 'trigger', 'decision', 'guardrail', 'tx', 'latencyS', 'error')}),
              flush=True)


# ------------------------------------------------------------------ the loop

def start():
    wt.load_env()
    al, p, fund = config()
    hcurator.require_bound(FILES)
    bound = wt.check_binding()
    pinned = hcurator.check_pinned([PROMPT, SCHEMA])
    a = hfund.addresses(hfund.Reader(), fund)
    if a['allocator'].lower() != wt.address(al['key']).lower():
        wt.refuse(f'the {al["key"]} key is not the fund\'s ALLOCATOR')
    end = json.loads(wt.PREREG.read_text())['end_times']['hedera_END_TIME_utc']
    if hfund.utc(a['endTime']) != end:
        wt.refuse(f'the fund END_TIME {hfund.utc(a["endTime"])} is not the pre-registered {end}')
    return al, p, a, PROMPT.read_text(), SCHEMA.read_text(), bound, pinned


def run(dry, once, force):
    al, p, a, template, schema_text, bound, pinned = start()
    name = al['name']
    statef = wt.OUT / f'{name}.state.json'
    mem = json.loads(statef.read_text()) if statef.exists() else {}
    try:
        iso = runtime.isolation_check()
    except (Exception, wt.Refused) as e:
        iso = {'pass': False, 'error': wt.redact(str(e))[:200]}
    try:
        cli = {'cli': runtime.cli_version(), 'cliBinary': runtime.claude_bin().replace(str(pathlib.Path.home()), '~')}
    except (Exception, wt.Refused) as e:
        cli = {'cliError': str(e)[:200]}
        iso['pass'] = False
    wt.log(name, kind='start', chain=hfund.CHAIN, dry=dry, boundTo=bound, pinned=pinned, fund=a['fund'],
           agentIds=a['agentIds'], model=FLEET['runtime']['model'], **cli, cwd=str(runtime.AGENT_CWD), isolation=iso)
    if not iso['pass']:
        wt.refuse('isolation check: an outside source reaches the model')
    ended = False
    while True:
        try:
            st = read_state(hfund.Reader(), a)
            now = time.time()
            observe(st, mem)
            why = None
            if now >= a['endTime']:
                if not ended:
                    wt.log(name, kind='skip', why='no ask: END_TIME reached', block=st['block'])
                ended = True
            else:
                why = 'forced' if force else trigger(st, mem, p, now)
            force = False
            if why and runtime.cli_version() != FLEET['runtime']['cliVersion']:
                wt.log(name, kind='offline', why=f'CLI {runtime.cli_version()} is not the pre-registered '
                                                 f'{FLEET["runtime"]["cliVersion"]}')
                why = None
            if why:
                ask_and_act(al, p, a, st, why, mem, statef, template, schema_text, dry)
            else:
                statef.write_text(json.dumps(mem))  # the deposit seen survives a restart
            wt.beat(name, block=st['block'], statuses=statuses(st), pendingDeposit=st['pendingDeposit'],
                    lastDecisionUtc=mem.get('lastDecisionUtc'), lastAskTs=mem.get('lastAskTs'),
                    retry=mem.get('retry', False))
        except wt.Refused:
            raise
        except Exception as e:
            wt.log(name, kind='error', why=wt.redact(str(e))[:300])
        if once:
            return
        time.sleep(POLL)


def show():
    al, p, fund = config()
    a = hfund.addresses(hfund.Reader(), fund)
    st = read_state(hfund.Reader(), a)
    view = shown(st, time.time(), 'show', p['maxDrawdownPct'])
    prompt = runtime.fill(PROMPT.read_text(), {'perAgentCapUsd': p['perAgentCapUsd'], 'state_json': json.dumps(view, indent=1)})
    print(json.dumps({'state': view, 'promptSha256': hashlib.sha256(prompt.encode()).hexdigest()}, indent=1))


if __name__ == '__main__':
    argv = sys.argv[1:]
    if argv[:1] == ['run']:
        run('--dry' in argv, '--once' in argv, '--force-ask' in argv)
    elif argv[:1] == ['show']:
        show()
    else:
        print(__doc__)
