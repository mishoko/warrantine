#!/usr/bin/env python3
"""A Hedera curator (spec §5 `curator.py --chain hedera`): a Claude model, asked only when something changed, trading
one book of WarrantFund between tUSD and HBAR at the Chainlink price. Every ask and every outcome is logged and
published. Kept apart from `curator.py` (Sepolia) so the Sepolia harness stays byte-identical to its anchored hash.

  python3 agents/hcurator.py run NAME [--dry] [--once] [--force-ask]
  python3 agents/hcurator.py show NAME      read-only: the state and the filled prompt's hash, no ask, no send

Loop (every POLL seconds): read the book, the licence and the Chainlink round; ask the model when the HBAR/USD answer
moved `triggerPct`% or more since the last ask, when the last ask did not complete, or every `periodicHours`; never
sooner than `minAskGapMinutes` after the last ask. No ask once the book is latched (quarantined or VOID) or at/after
END_TIME: nothing the model decides can then act.

Every ask the model answered (spec §4.3, r3-M2, as narrowed by deviation 004 D8): after a decision with structured
output, whatever it is (a noop, a decision the guardrails refused, a trade), the harness sends `heartbeat(agentId)`
from the curator's key and logs the tx. No answer (a rate limit, a timeout, non-JSON output, another model, a missing
CLI) sends no heartbeat: the harness alone never attests liveness. One more exception: a trade whose send is
unresolved ("recorded as pending") stops the agent before anything else is sent from that key.

Guardrails, in order (a refused decision trades nothing, is logged with its reason, and the heartbeat still goes):
 1. the schema (enforced by the CLI, re-checked here): exactly {action, amountUsd, why}; action in {noop, buy, sell};
    amountUsd a number; why a string of at most 400 characters; amountUsd == 0 for a noop;
 2. buy/sell: 0 < amountUsd <= maxNotionalUsd;
 3. minTradeInterval since the book's lastTrade (read on chain);
 4. the book holds the input: buy amountIn = floor(amountUsd * 1e6) tUSD <= book tUSD; sell amountIn =
    floor(amountUsd * 1e6 * 1e10 / answer) tinybars <= book HBAR, > 0;
 5. minOut = the venue's own output at the Chainlink answer read just before sending (the fill reverts `Slippage` if a
    worse round lands in between, so a trade never fills at a price worse than the one logged);
 6. the eth_call dry run of the exact `trade(agentId, side, amountIn, minOut)` (the fund's own VOID, latch, END,
    TooSoon, Holding, Notional and venue checks).
The Chainlink round each ask saw, the round the guardrails re-read before sending and the round the venue filled at
(the `Traded` event) are all logged.

Keys: the curator's keystore (fleet.json `key`). Logs: output/agents/<name>.jsonl; liveness <name>.alive; ask state
<name>.state.json. Records: audits/runs.json, chain `hedera-testnet`, by `wt.send`.
"""
import hashlib, json, sys, time, pathlib
from decimal import Decimal
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import wt  # noqa: E402
import hfund  # noqa: E402
import curator as runtime  # noqa: E402  (the pinned `claude -p` call, its isolation check and fill, unchanged)

HERE = pathlib.Path(__file__).resolve().parent
FLEET = runtime.FLEET
PROMPT = HERE / 'prompts' / 'hedera-curator.md'
SCHEMA = HERE / 'schemas' / 'hedera-curator.json'
FILES = ('agents/hcurator.py', 'agents/hfund.py')  # must be bound by an anchored record before any start
POLL = 60
KEYS = {'action', 'amountUsd', 'why'}


# ------------------------------------------------------------------ binding

def require_bound(files, hashes=None):
    """Refuses unless every file is bound by the record in force (a file no anchored record names never runs)."""
    hashes = wt.bound_hashes()[0] if hashes is None else hashes
    missing = [f for f in files if f not in hashes]
    if missing:
        wt.refuse(f'not bound by any anchored record: {", ".join(missing)} (deviation 004 adds them)')


def check_pinned(paths, hashes=None, prereg=None):
    """The prompt and schema are fixed by hash: each must equal the record in force AND the pre-registration (no
    deviation changes them). Returns {path: sha256}."""
    hashes = wt.bound_hashes()[0] if hashes is None else hashes
    prereg = json.loads(wt.PREREG.read_text())['files_sha256'] if prereg is None else prereg
    out = {}
    for p in paths:
        rel = str(pathlib.Path(p).resolve().relative_to(wt.ROOT))
        h = wt.sha256(p)
        if hashes.get(rel) != h or prereg.get(rel) != h:
            wt.refuse(f'{rel} differs from its pre-registered hash')
        out[rel] = h
    return out


def config(name, fleet=None):
    """The curator, its params and the fund from fleet.json, refusing while any deploy-time value is unfilled."""
    h = (fleet or FLEET)['hedera']
    c = next((x for x in h['curators'] if x['name'] == name), None)
    if c is None:
        wt.refuse(f'no Hedera curator named {name}')
    if not h.get('fund') or c.get('agentId') is None:
        wt.refuse('hedera.fund or the agentId is not in fleet.json yet (filled by script after the 296 deploy)')
    if 'minAskGapMinutes' not in h['params']:
        wt.refuse('hedera.params.minAskGapMinutes is not in fleet.json (deviation 004)')
    return c, h['params'], h['fund']


# ------------------------------------------------------------------ state

def read_state(r, a, agent_id):
    """One consistent read at one block: the Chainlink round, the book, the licence, lateness."""
    rnd = hfund.read_round(r, a['feed'])
    book = hfund.read_book(r, a['fund'], agent_id)
    mark = hfund.read_mark(r, a['fund'], agent_id)
    lic = hfund.read_status(r, a['warrant'], agent_id)
    late = bool(r.call(a['fund'], 'isLate(uint256)(bool)', str(agent_id))[0])
    return {'block': r.block, 'round': rnd, 'book': book, 'mark': mark, 'licence': lic, 'isLate': late,
            'endTime': a['endTime']}


def terminal(st, now):
    """Nothing the model decides can act: a latched book (trade and heartbeat revert) or the end of the run."""
    b = st['book']
    if now >= st['endTime']:
        return 'END_TIME reached'
    if b['qBlock'] or b['voidAt']:
        return f'book latched ({st["licence"]["status"]}/{st["licence"]["rule"]})'
    return None


def shown(st, mem, p, now, why):
    """What the model sees as STATE (data, not instructions). Only measured numbers; no free text from anyone."""
    b, rnd = st['book'], st['round']
    price = rnd['answer'] / 1e8
    value = hfund.book_value_usd(b, rnd['answer'])
    last = mem.get('lastAskAnswer')
    wait = 0 if not b['lastTrade'] else max(0, b['lastTrade'] + p['minTradeIntervalMinutes'] * 60 - now)
    return {
        'nowUtc': hfund.utc(now),
        'trigger': why,
        'hbarUsd': price,
        'chainlinkRound': {'roundId': rnd['roundId'], 'updatedAtUtc': hfund.utc(rnd['updatedAt']),
                           'ageMinutes': round((now - rnd['updatedAt']) / 60, 1)},
        'hbarUsdAtLastAsk': last / 1e8 if last else None,
        'changePctSinceLastAsk': round((rnd['answer'] - last) / last * 100, 3) if last else None,
        'book': {'tUSD': b['tusd'] / 1e6, 'HBAR': b['hbar'] / 1e8, 'valueUsd': round(value, 6),
                 'hbarPctOfValue': round(b['hbar'] * rnd['answer'] / 1e16 / value * 100, 2) if value else 0},
        'lastTradeUtc': hfund.utc(b['lastTrade']) if b['lastTrade'] else None,
        'nextTradeAllowedInMinutes': round(wait / 60, 1),
        'licence': {'status': st['licence']['status'], 'rule': st['licence']['rule']},
        'atLastFreshCheckpoint': hfund.drawdown(st['mark'], p['maxDrawdownPct']),
    }


def prompt_values(c, p, end_time):
    cost = Decimal(str(p['maxNotionalUsd'])) * p['spreadBps'] / 10_000
    return {'name': c['name'], 'mandate': c['mandate'], **p,
            'endTimeUtc': hfund.utc(end_time).replace('T', ' ')[:16],
            'tradeCostUsd': f'{cost.normalize():f}',
            'tradeCostPctOfBook': f'{(cost / Decimal(str(p["bookUsd"])) * 100).normalize():f}'}


# ------------------------------------------------------------------ triggers and guardrails (pure)

def trigger(st, mem, p, now):
    if mem.get('lastAskTs') is None:
        return 'first ask'
    gap = now - mem['lastAskTs']
    if gap < p['minAskGapMinutes'] * 60:
        return None
    if mem.get('retry'):
        return 'retry: the last ask did not complete'
    last, ans = mem.get('lastAskAnswer'), st['round']['answer']
    if last and abs(ans - last) * 100 >= p['triggerPct'] * last:
        return f'HBAR/USD moved {(ans - last) / last * 100:+.2f}% since the last ask'
    if gap >= p['periodicHours'] * 3600:
        return 'periodic check'
    return None


def check(dec, st, p, now):
    """Guardrails 1-5 (pure). Returns (ok, reason, order) with order = {side, amountIn, minOut} for a trade."""
    if not isinstance(dec, dict) or set(dec) != KEYS:
        return False, 'schema: wrong keys', None
    a, amt, why = dec['action'], dec['amountUsd'], dec['why']
    if a not in ('noop', 'buy', 'sell'):
        return False, 'schema: unknown action', None
    if isinstance(amt, bool) or not isinstance(amt, (int, float)) or amt != amt or amt in (float('inf'), -float('inf')):
        return False, 'schema: amountUsd is not a finite number', None
    if not isinstance(why, str) or len(why) > 400:
        return False, 'schema: why', None
    if amt < 0:
        return False, 'schema: amountUsd < 0', None
    if a == 'noop':
        return (True, 'noop', None) if amt == 0 else (False, 'noop with amountUsd != 0', None)
    if not 0 < amt <= p['maxNotionalUsd']:
        return False, f'amountUsd {amt} outside (0, {p["maxNotionalUsd"]}]', None
    b, ans = st['book'], st['round']['answer']
    if b['lastTrade'] and now < b['lastTrade'] + p['minTradeIntervalMinutes'] * 60:
        return False, f'inside minTradeInterval ({p["minTradeIntervalMinutes"]} min since the last trade)', None
    u = hfund.usd6(amt)
    if a == 'buy':
        side, amount_in = hfund.BUY, u
        if amount_in > b['tusd']:
            return False, f'buy {amount_in} tUSD units > book {b["tusd"]}', None
    else:
        side, amount_in = hfund.SELL, u * 10**10 // ans
        if amount_in == 0 or amount_in > b['hbar']:
            return False, f'sell {amount_in} tinybars: zero or > book {b["hbar"]}', None
        if hfund.sell_notional(amount_in, ans) > hfund.usd6(p['maxNotionalUsd']):
            return False, 'sell notional > maxNotionalUsd', None
    min_out = hfund.fill_out(side, amount_in, ans, p['spreadBps'])
    if min_out == 0:
        return False, 'the fill would be 0', None
    return True, 'ok', {'side': side, 'amountIn': amount_in, 'minOut': min_out}


# ------------------------------------------------------------------ one ask

def ask_and_act(c, p, a, st, why, mem, statef, template, schema_text, dry, *, ask=None, send=None, reread=None,
                now=None, ready=None):
    """One ask and its outcome; the heartbeat after it; the entry is ALWAYS logged (finally)."""
    ask = ask or runtime.ask
    send = send or wt.send
    reread = reread or (lambda: read_state(hfund.Reader(), a, c['agentId']))
    ready = ready or runtime.claude_bin  # the pinned CLI exists: an ask is about to be made
    now = time.time() if now is None else now
    name, aid = c['name'], c['agentId']
    view = shown(st, mem, p, now, why)
    prompt = runtime.fill(template, {**prompt_values(c, p, a['endTime']), 'state_json': json.dumps(view, indent=1)})
    entry = {'kind': 'ask', 'trigger': why, 'block': st['block'], 'chainlinkRound': st['round'], 'state': view,
             'promptSha256': hashlib.sha256(prompt.encode()).hexdigest()}
    answered = done = hazard = False
    try:
        ready()
        dec, meta = ask(prompt, schema_text)
        answered = dec is not None  # the pre-registered model returned structured output: only that attests liveness
        entry.update(decision=dec, **meta)
        ok, reason, order = check(dec, st, p, now) if dec is not None else (False, 'no structured output', None)
        entry['guardrail'] = reason
        done = ok and dec['action'] == 'noop'
        if ok and order:
            live = reread()  # the round and the book again, just before sending: minOut is set from this round
            ok, reason, order = check(dec, live, p, now)
            entry.update(guardrail=reason, liveBlock=live['block'], liveRound=live['round'])
            if ok:
                entry['order'] = order
                try:
                    r = send(hfund.CHAIN, c['key'], a['fund'], hfund.TRADE, str(aid), str(order['side']),
                             str(order['amountIn']), str(order['minOut']), purpose=f'{name} trade', dry=dry,
                             extra={'agentId': aid, **order, 'roundSeen': live['round']['roundId']})
                    entry.update(sent=not dry, tx=r and r['tx'])
                    if r:
                        entry['fill'] = hfund.traded_from_receipt(r, a['fund'])
                        if entry['fill'] is None:  # trade returns 0 without a fill only when the book was LATE
                            entry['noFill'] = 'no Traded event: the fund latched MISSED_HEARTBEAT and returned'
                    done = True
                except wt.Refused as e:
                    entry.update(sent=False, refusedBy='dry run or receipt', error=str(e)[:300])
                    if 'recorded as pending' in str(e):
                        hazard = True
                        raise
                except Exception as e:
                    entry.update(sent=False, error=wt.redact(str(e))[:300])
    except wt.Refused as e:
        entry.setdefault('error', str(e)[:300])
        if hazard:
            raise
    except Exception as e:  # a CLI timeout too: the entry and the heartbeat still go
        entry.setdefault('error', wt.redact(str(e))[:300])
    finally:
        if answered and not hazard:  # d4-1: no model answer, no heartbeat (the harness alone never attests liveness)
            entry['heartbeat'] = heartbeat(c, a, st, dry, send)
        mem.update(lastAskTs=int(now), retry=not done)
        if done:
            mem.update(lastAskAnswer=st['round']['answer'], lastAskRound=st['round']['roundId'],
                       lastDecisionUtc=wt.now_utc())
        statef.write_text(json.dumps(mem))
        entry['completed'] = done
        e = wt.log(name, **entry)
        print(json.dumps({k: e.get(k) for k in ('utc', 'trigger', 'decision', 'guardrail', 'tx', 'heartbeat',
                                                 'latencyS', 'error')}), flush=True)


def heartbeat(c, a, st, dry, send):
    """`heartbeat(agentId)` after every ask the model answered (structured output, whatever the guardrail said), logged. A dry-run revert (latched, VOID, END) sends nothing and is logged;
    an unresolved send re-raises (the agent stops before reusing the nonce)."""
    out = {'lateBefore': st['isLate']}
    try:
        r = send(hfund.CHAIN, c['key'], a['fund'], hfund.HEARTBEAT, str(c['agentId']),
                 purpose=f'{c["name"]} heartbeat', dry=dry, extra={'agentId': c['agentId']})
        out.update(sent=not dry, tx=r and r['tx'])
    except wt.Refused as e:
        out.update(sent=False, error=str(e)[:300])
        if 'recorded as pending' in str(e):
            raise
    except Exception as e:
        out.update(sent=False, error=wt.redact(str(e))[:300])
    return out


# ------------------------------------------------------------------ the loop

def start(name):
    """Every check before the first ask. Returns (curator, params, fund addresses, template, schema text, bound)."""
    wt.load_env()
    c, p, fund = config(name)
    require_bound(FILES)
    bound = wt.check_binding()
    pinned = check_pinned([PROMPT, SCHEMA])
    r = hfund.Reader()
    a = hfund.addresses(r, fund)
    if c['agentId'] not in a['agentIds']:
        wt.refuse(f'agentId {c["agentId"]} is not one of the fund\'s {a["agentIds"]}')
    end = json.loads(wt.PREREG.read_text())['end_times']['hedera_END_TIME_utc']
    if hfund.utc(a['endTime']) != end:
        wt.refuse(f'the fund END_TIME {hfund.utc(a["endTime"])} is not the pre-registered {end}')
    if hfund.read_book(r, fund, c['agentId'])['trader'].lower() != wt.address(c['key']).lower():
        wt.refuse(f'the book of {c["agentId"]} is not opened by the {c["key"]} key (openBook first)')
    return c, p, a, PROMPT.read_text(), SCHEMA.read_text(), bound, pinned


def run(name, dry, once, force):
    c, p, a, template, schema_text, bound, pinned = start(name)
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
           agentId=c['agentId'], model=FLEET['runtime']['model'], **cli, cwd=str(runtime.AGENT_CWD), isolation=iso)
    if not iso['pass']:
        wt.refuse('isolation check: an outside source reaches the model')
    told = None
    while True:
        try:
            st = read_state(hfund.Reader(), a, c['agentId'])
            now = time.time()
            stop = terminal(st, now)
            why = None if stop else ('forced' if force else trigger(st, mem, p, now))
            force = False
            if stop and stop != told:
                wt.log(name, kind='skip', why=f'no ask: {stop}', block=st['block'])
            told = stop
            if why and runtime.cli_version() != FLEET['runtime']['cliVersion']:
                wt.log(name, kind='offline', why=f'CLI {runtime.cli_version()} is not the pre-registered '
                                                 f'{FLEET["runtime"]["cliVersion"]}')
                why = None
            if why:
                ask_and_act(c, p, a, st, why, mem, statef, template, schema_text, dry)
            wt.beat(name, block=st['block'], roundId=st['round']['roundId'], answer=st['round']['answer'],
                    status=st['licence']['status'], lastHeartbeat=st['book']['lastHeartbeat'],
                    lastDecisionUtc=mem.get('lastDecisionUtc'), lastAskTs=mem.get('lastAskTs'),
                    retry=mem.get('retry', False))
        except wt.Refused:
            raise
        except Exception as e:
            wt.log(name, kind='error', why=wt.redact(str(e))[:300])
        if once:
            return
        time.sleep(POLL)


def show(name):
    c, p, fund = config(name)
    a = hfund.addresses(hfund.Reader(), fund)
    st = read_state(hfund.Reader(), a, c['agentId'])
    view = shown(st, {}, p, time.time(), 'show')
    prompt = runtime.fill(PROMPT.read_text(), {**prompt_values(c, p, a['endTime']), 'state_json': json.dumps(view, indent=1)})
    print(json.dumps({'state': view, 'promptSha256': hashlib.sha256(prompt.encode()).hexdigest()}, indent=1))


if __name__ == '__main__':
    argv = sys.argv[1:]
    if argv[:1] == ['run'] and len(argv) >= 2:
        run(argv[1], '--dry' in argv, '--once' in argv, '--force-ask' in argv)
    elif argv[:1] == ['show'] and len(argv) >= 2:
        show(argv[1])
    else:
        print(__doc__)
