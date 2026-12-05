#!/usr/bin/env python3
"""Offline tests of the Hedera harness (hcurator, allocator, hwatchdog, hfund and wt.send on hedera-testnet).
No network, no transaction, no `claude -p`: the model, the chain and the sender are fakes; logs, state and the
transaction record go to a temporary directory (never output/agents/ or audits/runs.json).

  python3 agents/test_hedera.py        (or: python3 -m unittest discover -s agents -p 'test_hedera.py')
"""
import json, pathlib, shutil, subprocess, sys, tempfile, unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import wt  # noqa: E402
import hfund  # noqa: E402
import hcurator as hc  # noqa: E402
import allocator as al  # noqa: E402
import hwatchdog as hw  # noqa: E402

FUND, FEED, WARRANT = '0x' + 'f1' * 20, '0x' + 'fe' * 20, '0x' + 'aa' * 20
IDS = [101, 102, 103]
NOW = 1_796_400_000
ANSWER = 4_642_171  # $0.04642171, 8 dp (the live 296 round read in s8)
P = {**json.loads((wt.ROOT / 'agents' / 'fleet.json').read_text())['hedera']['params'], 'minAskGapMinutes': 15}
CUR = {'name': 'heron', 'key': 'HED_CURATOR1', 'mandate': 'Trend. Hold HBAR while its price is rising.', 'agentId': 101}
ADDR = {'fund': FUND, 'feed': FEED, 'warrant': WARRANT, 'venue': '0x' + 'bb' * 20, 'allocator': '0x' + 'cc' * 20,
        'endTime': 1_796_551_200, 'maxNotional': 5_000_000, 'agentIds': IDS}


def book(**kw):
    b = {'trader': '0x' + '11' * 20, 'lastHeartbeat': NOW - 3600, 'lastTrade': 0, 'qBlock': 0, 'qReason': 0,
         'voidAt': 0, 'voidShares': False, 'voidReason': 0, 'voidUpdatedAt': 0, 'voidAnswer': 0,
         'tusd': 10_000_000, 'hbar': 0, 'shares': 10**18}
    b.update(kw)
    return b


MARK0 = {'peak': 0, 'nps': 0, 'allocated': 0, 'pending': False, 'pTusd': 0, 'pHbar': 0, 'pShares': 0}
MARK1 = {**MARK0, 'peak': 10**18, 'nps': 95 * 10**16, 'allocated': 10_000_000}  # 5% below its peak


def state(answer=ANSWER, mark=MARK1, **bk):
    return {'block': 43_936_715, 'round': {'roundId': '18446744073709599421', 'answer': answer, 'updatedAt': NOW - 600,
                                           'answeredInRound': '18446744073709599421'},
            'book': book(**bk), 'mark': mark,
            'licence': {'status': 'ACTIVE', 'rule': 'NONE', 'reasonCode': 0, 'sinceBlock': 1},
            'isLate': False, 'endTime': ADDR['endTime']}


class FakeReader:
    """Answers the hand-written ABI the way `cast call --json` does (numbers or decimal strings, nested tuples)."""
    def __init__(self, books, statuses, answer=ANSWER, pending=0, marks=None):
        self.block, self.books, self.statuses, self.answer, self.pending = 7, books, statuses, answer, pending
        self.marks = marks or {}

    def call(self, to, sig, *args):
        if sig == hfund.ROUND:
            return ['18446744073709599421', self.answer, NOW - 700, NOW - 600, '18446744073709599421']
        if sig == hfund.BOOK:
            b = self.books[int(args[0])]
            return [[b[k] if k != 'voidShares' else bool(b[k]) for k in hfund.BOOK_FIELDS]]
        if sig == hfund.MARK:
            m = self.marks.get(int(args[0]), MARK0)
            return [[str(m[k]) if k != 'pending' else m[k] for k in hfund.MARK_FIELDS]]
        if sig == hfund.STATUS_SIG:
            s, r = self.statuses[int(args[0])]
            return [s, r, 5]
        if sig.startswith('isLate'):
            return [False]
        if sig.startswith('pendingDeposit'):
            return [str(self.pending)]
        raise AssertionError(sig)


class Sends:
    """A fake `wt.send` that records each call; `fail` maps a function signature to the exception it raises."""
    def __init__(self, fail=None, receipt=None):
        self.calls, self.fail, self.receipt = [], fail or {}, receipt

    def __call__(self, chain, key, to, sig, *args, purpose, dry=False, extra=None, **kw):
        self.calls.append({'chain': chain, 'key': key, 'to': to, 'sig': sig, 'args': args, 'purpose': purpose})
        if sig in self.fail:
            raise self.fail[sig]
        if dry:
            return None
        r = {'tx': '0x' + f'{len(self.calls):064x}', 'logs': []}
        if sig == hfund.TRADE and self.receipt:
            r['logs'] = self.receipt
        return r

    def sigs(self):
        return [c['sig'] for c in self.calls]


class Tmp(unittest.TestCase):
    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        self.saved = (wt.OUT, wt.RUNS)
        wt.OUT, wt.RUNS = self.d / 'agents', self.d / 'runs.json'
        self.logged = []

    def tearDown(self):
        wt.OUT, wt.RUNS = self.saved
        shutil.rmtree(self.d)

    def entries(self, name):
        f = wt.OUT / f'{name}.jsonl'
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []


def dec(action='noop', amt=0, why='x'):
    return {'action': action, 'amountUsd': amt, 'why': why}


# ====================================================================== the curator's guardrails

class CuratorGuardrails(unittest.TestCase):
    def ok(self, d, st=None, now=NOW):
        return hc.check(d, st or state(), P, now)

    def test_schema_rejects(self):
        bad = [None, [], {}, {'action': 'noop', 'amountUsd': 0}, {**dec(), 'extra': 1}, dec('swap', 1),
               dec('buy', True), dec('buy', '1'), dec('buy', float('nan')), dec('buy', float('inf')), dec('buy', -1),
               dec('noop', 0, 'w' * 401), dec('noop', 0, 7), dec('noop', 0.5)]
        for d in bad:
            self.assertFalse(self.ok(d)[0], d)
        self.assertEqual(self.ok(dec()), (True, 'noop', None))

    def test_notional_cap(self):
        self.assertFalse(self.ok(dec('buy', 5.01))[0])
        self.assertFalse(self.ok(dec('buy', 0))[0])
        ok, _, o = self.ok(dec('buy', 5))
        self.assertTrue(ok)
        self.assertEqual(o['amountIn'], 5_000_000)
        st = state(tusd=0, hbar=500 * 10**8)
        self.assertFalse(self.ok(dec('sell', 6), st)[0])
        ok, _, o = self.ok(dec('sell', 5), st)
        self.assertTrue(ok)
        self.assertLessEqual(hfund.sell_notional(o['amountIn'], ANSWER), 5_000_000)  # the fund's rounded-up notional

    def test_min_trade_interval(self):
        st = state(lastTrade=NOW - 29 * 60)
        self.assertIn('minTradeInterval', self.ok(dec('buy', 1), st)[1])
        self.assertTrue(self.ok(dec('buy', 1), state(lastTrade=NOW - 30 * 60))[0])
        self.assertTrue(self.ok(dec(), st)[0])  # a noop is never held by the interval

    def test_holding(self):
        self.assertFalse(self.ok(dec('buy', 5), state(tusd=4_999_999))[0])
        self.assertFalse(self.ok(dec('sell', 1), state(hbar=10))[0])

    def test_min_out_is_the_venue_formula(self):
        _, _, o = self.ok(dec('buy', 2))
        self.assertEqual(o['minOut'], 2_000_000 * 10**10 * 9_900 // (ANSWER * 10_000))
        _, _, o = self.ok(dec('sell', 2), state(hbar=10**12))
        self.assertEqual(o['amountIn'], 2_000_000 * 10**10 // ANSWER)
        self.assertEqual(o['minOut'], o['amountIn'] * ANSWER * 9_900 // (10**10 * 10_000))
        self.assertEqual(o['side'], hfund.SELL)

    def test_floor_never_exceeds_the_model(self):
        self.assertEqual(hfund.usd6(4.9999999), 4_999_999)
        self.assertEqual(hfund.usd6(0.1 + 0.2), 300_000)


class CuratorTriggers(unittest.TestCase):
    def test_triggers(self):
        st = state()
        self.assertEqual(hc.trigger(st, {}, P, NOW), 'first ask')
        mem = {'lastAskTs': NOW - 3600, 'lastAskAnswer': ANSWER}
        self.assertIsNone(hc.trigger(st, mem, P, NOW))
        self.assertIn('moved', hc.trigger(state(answer=ANSWER * 101 // 100 + 1), mem, P, NOW))
        self.assertIsNone(hc.trigger(state(answer=ANSWER * 1005 // 1000), mem, P, NOW))  # one 0.5% round only
        self.assertIsNone(hc.trigger(state(answer=ANSWER * 2), {**mem, 'lastAskTs': NOW - 60}, P, NOW))  # min gap
        self.assertEqual(hc.trigger(st, {**mem, 'lastAskTs': NOW - 3 * 3600}, P, NOW), 'periodic check')
        self.assertIn('retry', hc.trigger(st, {**mem, 'retry': True}, P, NOW))

    def test_terminal(self):
        self.assertIsNone(hc.terminal(state(), NOW))
        self.assertIn('latched', hc.terminal(state(qBlock=9), NOW))
        self.assertIn('latched', hc.terminal(state(voidAt=NOW), NOW))
        self.assertIn('END', hc.terminal(state(), ADDR['endTime']))


class CuratorAsk(Tmp):
    def run_ask(self, decision, st=None, sends=None, ready=None, reread=None, mem=None):
        st = st or state()
        sends = sends or Sends()
        mem = {} if mem is None else mem
        meta = {'latencyS': 1.0, 'modelsUsed': ['claude-opus-5-5']}
        statef = self.d / 'heron.state.json'
        hc.ask_and_act(CUR, P, ADDR, st, 'test', mem, statef, hc.PROMPT.read_text(), '{}', False,
                       ask=lambda pr, sc: (decision, meta), send=sends, reread=reread or (lambda: st), now=NOW,
                       ready=ready or (lambda: None))
        return sends, self.entries('heron')[-1], mem

    def test_heartbeat_on_noop(self):
        s, e, mem = self.run_ask(dec())
        self.assertEqual(s.sigs(), [hfund.HEARTBEAT])
        self.assertEqual(s.calls[0]['args'], ('101',))
        self.assertEqual(s.calls[0]['chain'], 'hedera-testnet')
        self.assertTrue(e['heartbeat']['sent'] and e['heartbeat']['tx'])
        self.assertTrue(e['completed'] and not mem['retry'])
        self.assertEqual(mem['lastAskAnswer'], ANSWER)

    def test_chainlink_round_logged(self):
        _, e, _ = self.run_ask(dec())
        self.assertEqual(e['chainlinkRound']['roundId'], '18446744073709599421')
        self.assertEqual(e['chainlinkRound']['answer'], ANSWER)
        self.assertEqual(e['state']['chainlinkRound']['roundId'], '18446744073709599421')

    def test_heartbeat_on_refused_but_not_on_no_answer(self):
        s, e, mem = self.run_ask(dec('buy', 9))  # the model answered; the guardrail refused: still a liveness signal
        self.assertEqual(s.sigs(), [hfund.HEARTBEAT])
        self.assertFalse(e['completed'])
        self.assertTrue(mem['retry'])
        s, e, mem = self.run_ask(None)  # d4-1: no structured output (rate limit, timeout, other model): no heartbeat
        self.assertEqual(s.sigs(), [])
        self.assertNotIn('heartbeat', e)
        self.assertEqual(e['guardrail'], 'no structured output')
        self.assertTrue(mem['retry'])

    def test_heartbeat_after_an_answer_even_if_the_reread_raises(self):  # f4-3
        def boom():
            raise RuntimeError('RPC down')
        s, e, mem = self.run_ask(dec('buy', 2), reread=boom)
        self.assertEqual(s.sigs(), [hfund.HEARTBEAT])
        self.assertIn('RPC down', e['error'])
        self.assertTrue(mem['retry'])

    def test_no_heartbeat_when_the_ask_raises(self):  # f4-3: a CLI timeout or crash is not a model answer
        st, sends, statef = state(), Sends(), self.d / 'heron.state.json'
        def ask(pr, sc):
            raise TimeoutError('claude -p timed out')
        hc.ask_and_act(CUR, P, ADDR, st, 'test', {}, statef, hc.PROMPT.read_text(), '{}', False, ask=ask, send=sends,
                       reread=lambda: st, now=NOW, ready=lambda: None)
        e = self.entries('heron')[-1]
        self.assertEqual(sends.sigs(), [])
        self.assertNotIn('heartbeat', e)
        self.assertIn('timed out', e['error'])

    def test_no_heartbeat_when_nothing_was_asked(self):
        def missing():
            wt.refuse('the pinned CLI is missing')
        s, e, _ = self.run_ask(dec(), ready=missing)
        self.assertEqual(s.sigs(), [])
        self.assertNotIn('heartbeat', e)
        self.assertIn('pinned CLI', e['error'])

    def test_trade_then_heartbeat_and_the_fill_round(self):
        data = '0x' + ''.join(f'{x:064x}' for x in (0, 2_000_000, 42, ANSWER, 18446744073709599422))
        rc = [{'address': FUND, 'topics': [hfund.TRADED_TOPIC, '0x' + f'{101:064x}'], 'data': data}]
        s, e, _ = self.run_ask(dec('buy', 2), sends=Sends(receipt=rc))
        self.assertEqual(s.sigs(), [hfund.TRADE, hfund.HEARTBEAT])
        side, amt, mo = s.calls[0]['args'][1:]
        self.assertEqual((side, amt), ('0', '2000000'))
        self.assertEqual(int(mo), hfund.fill_out(hfund.BUY, 2_000_000, ANSWER, 100))
        self.assertEqual(e['fill']['roundId'], '18446744073709599422')
        self.assertEqual(e['liveRound']['roundId'], '18446744073709599421')
        self.assertTrue(e['completed'])

    def test_live_reread_sets_min_out_and_refuses_a_new_interval(self):
        later = state(answer=ANSWER * 2)
        s, e, _ = self.run_ask(dec('buy', 2), reread=lambda: later)
        self.assertEqual(int(s.calls[0]['args'][3]), hfund.fill_out(hfund.BUY, 2_000_000, ANSWER * 2, 100))
        traded = state(lastTrade=NOW - 60)
        s, e, _ = self.run_ask(dec('buy', 2), reread=lambda: traded)
        self.assertEqual(s.sigs(), [hfund.HEARTBEAT])
        self.assertIn('minTradeInterval', e['guardrail'])

    def test_dry_run_revert_still_heartbeats(self):
        s, e, _ = self.run_ask(dec('buy', 2), sends=Sends(fail={hfund.TRADE: wt.Refused('refused: dry run of trade reverts')}))
        self.assertEqual(s.sigs(), [hfund.TRADE, hfund.HEARTBEAT])
        self.assertFalse(e['sent'])

    def test_pending_trade_stops_before_the_heartbeat(self):
        s = Sends(fail={hfund.TRADE: wt.Refused('refused: cast send failed (recorded as pending)')})
        with self.assertRaises(wt.Refused):
            self.run_ask(dec('buy', 2), sends=s)
        self.assertEqual(s.sigs(), [hfund.TRADE])
        self.assertNotIn('heartbeat', self.entries('heron')[-1])

    def test_prompt_fill(self):
        v = hc.prompt_values(CUR, P, ADDR['endTime'])
        self.assertEqual((v['tradeCostUsd'], v['tradeCostPctOfBook'], v['endTimeUtc']), ('0.05', '0.5', '2026-12-06 10:00'))
        hc.runtime.fill(hc.PROMPT.read_text(), {**v, 'state_json': '{}'})  # no placeholder left unfilled


class Pinning(unittest.TestCase):
    def test_prompt_hash_matches_preregistration(self):
        got = hc.check_pinned([hc.PROMPT, hc.SCHEMA, al.PROMPT, al.SCHEMA])
        pre = json.loads(wt.PREREG.read_text())['files_sha256']
        for k, h in got.items():
            self.assertEqual(pre[k], h)

    def test_prompt_hash_mismatch_refuses(self):
        hashes = wt.bound_hashes()[0]
        with self.assertRaises(wt.Refused):
            hc.check_pinned([hc.PROMPT], hashes={**hashes, 'agents/prompts/hedera-curator.md': '00' * 32})
        with self.assertRaises(wt.Refused):
            hc.check_pinned([al.PROMPT], prereg={'agents/prompts/allocator.md': '00' * 32})

    def test_unbound_harness_refuses(self):
        with self.assertRaises(wt.Refused):
            hc.require_bound(hc.FILES, hashes={'agents/wt.py': 'x'})
        hc.require_bound(hc.FILES, hashes={f: 'x' for f in hc.FILES})

    def test_config_refuses_until_filled(self):
        fleet = json.loads((wt.ROOT / 'agents' / 'fleet.json').read_text())
        if not fleet['hedera'].get('fund'):
            with self.assertRaises(wt.Refused):
                hc.config('heron', fleet)
        fleet['hedera'].update(fund=FUND)
        fleet['hedera']['curators'][0]['agentId'] = 101
        fleet['hedera']['params']['minAskGapMinutes'] = 15
        c, p, f = hc.config('heron', fleet)
        self.assertEqual((c['agentId'], f), (101, FUND))
        with self.assertRaises(wt.Refused):
            hc.config('osprey', fleet)


# ====================================================================== the allocator

class AllocatorGuardrails(unittest.TestCase):
    ST = {101: 'ACTIVE', 102: 'ACTIVE', 103: 'STALE'}

    def w(self, *pairs, why='r'):
        return {'weights': [{'agentId': a, 'bps': b} for a, b in pairs], 'why': why}

    def test_active_only_and_sum(self):
        self.assertEqual(al.check(self.w((101, 6000), (102, 4000)), self.ST, IDS), (True, 'ok', [6000, 4000, 0]))
        self.assertEqual(al.check(self.w((102, 10000), (103, 0)), self.ST, IDS)[2], [0, 10000, 0])
        self.assertFalse(al.check(self.w((101, 5000), (103, 5000)), self.ST, IDS)[0])  # STALE gets a weight
        self.assertFalse(al.check(self.w((101, 5000), (102, 4999)), self.ST, IDS)[0])  # 9999
        self.assertFalse(al.check(self.w((101, 10000), (102, 1)), self.ST, IDS)[0])   # 10001
        self.assertEqual(al.check(self.w(), self.ST, IDS), (True, 'ok: all zero (fund nobody)', [0, 0, 0]))
        self.assertTrue(al.check(self.w((101, 0), (102, 0)), self.ST, IDS)[0])

    def test_schema_and_ids(self):
        bad = [None, {'weights': []}, {**self.w(), 'x': 1}, self.w((101, 10000), why='w' * 401),
               self.w((101, 5000), (101, 5000)), self.w((999, 10000)), self.w((101, 10001)), self.w((101, -1)),
               {'weights': [{'agentId': 101, 'bps': True}], 'why': 'r'}, {'weights': [{'agentId': 101}], 'why': 'r'},
               self.w((101, 2500), (102, 2500), (103, 0), (104, 5000)), {'weights': 'all', 'why': 'r'}]
        for d in bad:
            self.assertFalse(al.check(d, self.ST, IDS)[0], d)


class AllocatorAsk(Tmp):
    def run_ask(self, decision, live_statuses):
        books = {i: book() for i in IDS}
        st = al.read_state(FakeReader(books, {101: (1, 0), 102: (1, 0), 103: (3, 17)}), ADDR)
        live = al.read_state(FakeReader(books, live_statuses), ADDR)
        s, mem = Sends(), {'depositOwed': True}
        al.ask_and_act({'name': 'allocator', 'key': 'HED_ALLOCATOR'}, P, ADDR, st, 'test', mem,
                       self.d / 'allocator.state.json', al.PROMPT.read_text(), '{}', False,
                       ask=lambda pr, sc: (decision, {'latencyS': 1}), send=s, reread=lambda: live, now=NOW)
        return s, self.entries('allocator')[-1], mem, st

    def test_sends_in_agent_order_and_logs_the_reason(self):
        d = {'weights': [{'agentId': 102, 'bps': 3000}, {'agentId': 101, 'bps': 7000}], 'why': 'the steadier book'}
        s, e, mem, st = self.run_ask(d, {101: (1, 0), 102: (1, 0), 103: (3, 17)})
        self.assertEqual(s.sigs(), [hfund.SET_WEIGHTS])
        self.assertEqual(s.calls[0]['args'], ('[7000,3000,0]',))
        self.assertEqual(s.calls[0]['key'], 'HED_ALLOCATOR')
        self.assertEqual(e['statedReason'], 'the steadier book')
        self.assertTrue(e['completed'] and not mem['depositOwed'])
        self.assertEqual(e['state']['agents'][2]['licence'], {'status': 'STALE', 'rule': 'STALE_CHECK', 'sinceBlock': 5})
        self.assertNotIn('mandate', json.dumps(e['state']))

    def test_a_status_change_before_sending_refuses(self):
        d = {'weights': [{'agentId': 101, 'bps': 10000}], 'why': 'r'}
        s, e, mem, _ = self.run_ask(d, {101: (4, 13), 102: (1, 0), 103: (3, 17)})  # 101 quarantined meanwhile
        self.assertEqual(s.sigs(), [])
        self.assertIn('QUARANTINED', e['guardrail'])
        self.assertTrue(mem['retry'] and mem['depositOwed'])

    def test_deposit_trigger(self):
        mem = {'lastAskTs': NOW - 3600}
        al.observe({'pendingDeposit': 0}, mem)
        self.assertIsNone(al.trigger({}, mem, P, NOW))
        al.observe({'pendingDeposit': 5_000_000}, mem)
        self.assertEqual(al.trigger({}, mem, P, NOW), 'new fund deposit')
        al.observe({'pendingDeposit': 0}, mem)  # settled by a checkpoint before the ask: still owed
        self.assertEqual(al.trigger({}, mem, P, NOW), 'new fund deposit')
        self.assertIsNone(al.trigger({}, {**mem, 'lastAskTs': NOW - 60}, P, NOW))
        self.assertEqual(al.trigger({}, {'lastAskTs': NOW - 6 * 3600}, P, NOW), 'periodic check')

    def test_prompt_fill(self):
        al.runtime.fill(al.PROMPT.read_text(), {'perAgentCapUsd': P['perAgentCapUsd'], 'state_json': '{}'})


# ====================================================================== the reads and the transport

class Reads(unittest.TestCase):
    def test_book_and_status_decode(self):
        r = FakeReader({101: book(tusd=7, hbar=3, voidShares=True)}, {101: (4, 13)})
        b = hfund.read_book(r, FUND, 101)
        self.assertEqual((b['tusd'], b['hbar'], b['voidShares']), (7, 3, True))
        self.assertEqual(hfund.read_status(r, WARRANT, 101)['status'], 'QUARANTINED')
        self.assertEqual(hfund.read_status(r, WARRANT, 101)['rule'], 'MISSED_HEARTBEAT')
        self.assertEqual(hfund.read_round(r, FEED)['answer'], ANSWER)

    def test_mark_decode_and_drawdown(self):
        r = FakeReader({101: book()}, {101: (1, 0)}, marks={101: {**MARK1, 'pending': True}})
        m = hfund.read_mark(r, FUND, 101)
        self.assertEqual((m['peak'], m['nps'], m['pending']), (10**18, 95 * 10**16, True))
        self.assertEqual(hfund.drawdown(m, 8), {'navPerShareUsd': 0.95, 'peakNavPerShareUsd': 1.0,
                                                'drawdownFromPeakPct': 5.0, 'drawdownFloorPct': 8})
        self.assertIsNone(hfund.drawdown(MARK0, 8)['drawdownFromPeakPct'])  # never minted: no figure, not 0

    def test_state_shows_the_drawdown(self):  # spec §14 row 39 (D2, D3)
        v = hc.shown(state(), {}, P, NOW, 'test')
        self.assertEqual(v['atLastFreshCheckpoint']['drawdownFromPeakPct'], 5.0)
        self.assertEqual(v['atLastFreshCheckpoint']['drawdownFloorPct'], P['maxDrawdownPct'])
        books = {i: book() for i in IDS}
        st = al.read_state(FakeReader(books, {i: (1, 0) for i in IDS}, marks={102: MARK1}), ADDR)
        rows = al.shown(st, NOW, 'test', P['maxDrawdownPct'])['agents']
        self.assertEqual([g['atLastFreshCheckpoint']['drawdownFromPeakPct'] for g in rows], [None, 5.0, None])

    def test_traded_topic(self):
        if shutil.which('cast'):
            k = subprocess.run(['cast', 'keccak', hfund.T_TRADED], capture_output=True, text=True).stdout.strip()
            self.assertEqual(k, hfund.TRADED_TOPIC)
            for sig in (hfund.TRADE, hfund.HEARTBEAT, hfund.SET_WEIGHTS):
                self.assertTrue(subprocess.run(['cast', 'sig', sig], capture_output=True).returncode == 0)


class Transport(Tmp):
    """wt.send on hedera-testnet: dry run first, an explicit gas limit, pending recorded BEFORE the receipt wait, the
    record in the (temporary) runs file with chain hedera-testnet."""
    def test_pending_before_receipt(self):
        seen, saved = [], (wt.run, wt.receipt, wt.address)
        def fake_run(args, check=True, chain=None):
            seen.append((args[1], chain))
            return {'call': '0x', 'estimate': '60000', 'nonce': '3', 'send': 'hash 0xabc'}[args[1]]
        def fake_receipt(chain, tx, tries=40, wait=4):
            recs = json.loads(wt.RUNS.read_text())
            self.assertEqual(recs[-1]['status'], 'pending')  # written before the wait
            return {'status': '0x1', 'blockNumber': '0x10', 'gasUsed': '0x9000', 'logs': []}
        try:
            wt.run, wt.receipt, wt.address = fake_run, fake_receipt, lambda k: '0x' + '11' * 20
            r = wt.send('hedera-testnet', 'HED_CURATOR1', FUND, hfund.HEARTBEAT, '101', purpose='heron heartbeat',
                        extra={'agentId': 101})
        finally:
            wt.run, wt.receipt, wt.address = saved
        self.assertEqual([s[0] for s in seen], ['call', 'estimate', 'nonce', 'send'])
        self.assertTrue(all(c == 'hedera-testnet' for _, c in seen))
        rec = json.loads(wt.RUNS.read_text())[-1]
        self.assertEqual((rec['chain'], rec['status'], rec['tx'], rec['agentId']), ('hedera-testnet', 'ok', '0xabc', 101))
        self.assertGreaterEqual(rec['gasLimit'], wt.GAS_FLOOR['hedera-testnet'])
        self.assertEqual(r['tx'], '0xabc')
        self.assertNotEqual(wt.RUNS, self.saved[1])


# ====================================================================== the Hedera watchdog

class Watchdog(unittest.TestCase):
    def test_clock(self):
        # reserve 3,000,000 x 190 = 5.7 HBAR + 3 runs x 1,000,000 x 190 = 5.7 HBAR: the line is 11.4 HBAR
        a = hw.clock_rules(11.3, 3_000_000, 1_000_000, 190, NOW + 60, NOW, 3)
        self.assertEqual([s for s, _ in a], ['clock:budget'])
        self.assertEqual(hw.clock_rules(11.5, 3_000_000, 1_000_000, 190, NOW + 60, NOW, 3), [])
        self.assertEqual([s for s, _ in hw.clock_rules(100.0, 3_000_000, 1_000_000, 190, NOW - 301, NOW, 3)], ['clock:nextCheck'])
        self.assertEqual(hw.clock_rules(100.0, 3_000_000, 1_000_000, 190, NOW - 299, NOW, 3), [])

    def test_balances(self):
        out = hw.balance_rules({'HED_CURATOR1': 0.9, 'HED_CURATOR2': 5.0}, {'HED_CURATOR1': 1, 'HED_CURATOR2': 1})
        self.assertEqual([s for s, _ in out], ['balance:HED_CURATOR1'])

    def test_heartbeat_warning(self):
        h = 6 * 3600
        books = {101: book(lastHeartbeat=NOW - h + 3000), 102: book(lastHeartbeat=NOW - 600),
                 103: book(lastHeartbeat=NOW - h, shares=0)}
        self.assertEqual([s for s, _ in hw.heartbeat_rules(books, {}, h, NOW, ADDR['endTime'])], ['heartbeat:101'])
        self.assertEqual(hw.heartbeat_rules(books, {101: NOW}, h, NOW, ADDR['endTime']), [])  # bind is the reference
        self.assertEqual(hw.heartbeat_rules(books, {}, h, ADDR['endTime'], ADDR['endTime']), [])

    def test_status_events(self):
        prev = {}
        ev, a = hw.status_rules(prev, {101: ['ACTIVE', 'NONE']})
        self.assertEqual((ev[0]['kind'], a), ('licence-baseline', []))
        ev, a = hw.status_rules(prev, {101: ['QUARANTINED', 'MISSED_HEARTBEAT']})
        self.assertEqual((ev[0]['kind'], a[0][0]), ('licence-event', 'licence:101'))

    def test_log_rules(self):
        lines = [json.dumps({'kind': 'ask', 'completed': True, 'heartbeat': {'sent': False, 'error': 'refused: dry run'}}),
                 json.dumps({'kind': 'offline', 'why': 'CLI'}), json.dumps({'kind': 'ask', 'completed': False})]
        s = [x for x, _ in hw.log_rules('heron', lines, 3600, {'lastDecisionUtc': '2026-12-04T00:00:00Z'},
                                         hw.wt_ts('2026-12-04T02:00:00Z'))]
        self.assertEqual(s, ['heartbeat:heron:unsent', 'deciding:heron:offline', 'deciding:heron:incomplete',
                             'deciding:heron:stale'])


if __name__ == '__main__':
    unittest.main(verbosity=1)
