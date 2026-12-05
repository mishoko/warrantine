"""Hedera (296) reads and arithmetic shared by the Hedera curators (`hcurator.py`), the allocator (`allocator.py`)
and the Hedera watchdog (`hwatchdog.py`). Read-only: every send goes through `wt.send`.

Units (spec §4.3 GH1 item 11; audits/g0/hedera.json):
- tUSD has 6 dp; HBAR inside the EVM is in tinybars (8 dp); the Chainlink HBAR/USD answer has 8 dp;
- over JSON-RPC a balance or a tx value is in weibar (18 dp): `cast balance` / 1e18 = HBAR.
The fills use the venue's own formulas (OracleSwap.swap), each a single floor division against the trader.

The ABI is hand-written from the source signatures (src/hedera/*.sol, the GF code included). Nothing here builds or
reads `out/`.
"""
import json, pathlib, sys, datetime as dt
from decimal import Decimal, ROUND_FLOOR
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import wt  # noqa: E402

CHAIN = 'hedera-testnet'
BUY, SELL = 0, 1  # WarrantFund.BUY (tUSD -> HBAR), WarrantFund.SELL (HBAR -> tUSD)
STATUS = ['UNBOUND', 'ACTIVE', 'LAPSED', 'STALE', 'QUARANTINED', 'VOID']  # WarrantCore.Status
REASON = {0: 'NONE', 12: 'DRAWDOWN', 13: 'MISSED_HEARTBEAT', 14: 'UNLATCHED_HEARTBEAT', 15: 'ENDED',
          16: 'STALE_PRICE', 17: 'STALE_CHECK'}  # HederaWarrant R_* (codes 1-11 keep WarrantCore's meanings)

# ------------------------------------------------------------------ the ABI (from the source signatures)
BOOK = ('book(uint256)((address,uint64,uint64,uint64,uint8,uint64,bool,uint8,uint64,int256,uint128,uint128,'
        'uint128))')
BOOK_FIELDS = ('trader', 'lastHeartbeat', 'lastTrade', 'qBlock', 'qReason', 'voidAt', 'voidShares', 'voidReason',
               'voidUpdatedAt', 'voidAnswer', 'tusd', 'hbar', 'shares')
STATUS_SIG = 'status(uint256)(uint8,uint8,uint64)'
ROUND = 'latestRoundData()(uint80,int256,uint256,uint256,uint80)'
TRADE = 'trade(uint256,uint8,uint256,uint256)'
HEARTBEAT = 'heartbeat(uint256)'
MARK = 'mark(uint256)((uint128,uint128,uint128,bool,uint128,uint128,uint128))'
MARK_FIELDS = ('peak', 'nps', 'allocated', 'pending', 'pTusd', 'pHbar', 'pShares')
SET_WEIGHTS = 'setWeights(uint16[])'  # WarrantFund.setWeights(uint16[] calldata bps)
T_TRADED = 'Traded(uint256,uint8,uint256,uint256,uint256,uint80)'
TRADED_TOPIC = '0xf4529e93a21fb1a769080e01b8c1b77379f04afc2787b6e0aceff6dfcde85711'  # cast keccak T_TRADED (tested)


class Reader:
    """Chain reads at one block through `wt.call`. Tests pass a fake with the same `call(to, sig, *args)`."""

    def __init__(self, block=None):
        self.block = wt.block_number(CHAIN) if block is None else block

    def call(self, to, sig, *args):
        return wt.call(CHAIN, to, sig, *args, block=self.block)

    def balance_hbar(self, addr):
        return int(wt.cast(CHAIN, 'balance', addr, block=self.block)) / 1e18

    def timestamp(self):
        return int(json.loads(wt.cast(CHAIN, 'block', str(self.block), '--json'))['timestamp'], 16)


def _tuple(x):
    """cast --json renders a struct as a nested list (or, in some versions, a JSON string)."""
    x = x[0] if isinstance(x, list) and len(x) == 1 and isinstance(x[0], (list, str)) else x
    return json.loads(x) if isinstance(x, str) and x.startswith('[') else x


def read_book(r, fund, agent_id):
    vals = _tuple(r.call(fund, BOOK, str(agent_id)))
    b = dict(zip(BOOK_FIELDS, vals))
    for k in BOOK_FIELDS:
        if k == 'trader':
            b[k] = str(b[k])
        elif k == 'voidShares':
            b[k] = b[k] in (True, 'true')
        else:
            b[k] = wt.to_int(b[k])
    return b


def read_mark(r, fund, agent_id):
    """WarrantFund.mark: peak and nps are navPerShare in 1e18 units (1e18 = 1 USD per 1e18 shares), both as of the
    last fresh checkpoint (nps 0 = never minted)."""
    m = dict(zip(MARK_FIELDS, _tuple(r.call(fund, MARK, str(agent_id)))))
    return {k: (m[k] in (True, 'true')) if k == 'pending' else wt.to_int(m[k]) for k in MARK_FIELDS}


def drawdown(mark, max_drawdown_pct):
    """The licence's drawdown figures as of the last fresh checkpoint (spec §14 row 39, D2/D3): navPerShare and
    peak in USD, the drawdown from peak in %, and the floor. None before the first mint."""
    if not mark['nps'] or not mark['peak']:
        return {'navPerShareUsd': None, 'peakNavPerShareUsd': None, 'drawdownFromPeakPct': None,
                'drawdownFloorPct': max_drawdown_pct}
    return {'navPerShareUsd': mark['nps'] / 1e18, 'peakNavPerShareUsd': mark['peak'] / 1e18,
            'drawdownFromPeakPct': round(max(0, mark['peak'] - mark['nps']) / mark['peak'] * 100, 3),
            'drawdownFloorPct': max_drawdown_pct}


def read_status(r, warrant, agent_id):
    s, reason, since = r.call(warrant, STATUS_SIG, str(agent_id))
    s, reason = wt.to_int(s), wt.to_int(reason)
    return {'status': STATUS[s] if s < len(STATUS) else f'UNKNOWN({s})', 'rule': REASON.get(reason, f'code {reason}'),
            'reasonCode': reason, 'sinceBlock': wt.to_int(since)}


def read_round(r, feed):
    rid, answer, started, updated, answered = r.call(feed, ROUND)
    return {'roundId': str(wt.to_int(rid)), 'answer': wt.to_int(answer), 'updatedAt': wt.to_int(updated),
            'answeredInRound': str(wt.to_int(answered))}


def addresses(r, fund):
    """The fund's immutables the harness needs, read once at start (fleet.json names only the fund)."""
    one = lambda sig: r.call(fund, sig)[0]  # noqa: E731
    ids = _tuple(r.call(fund, 'agentIds()(uint256[3])'))
    return {'fund': fund, 'feed': str(one('FEED()(address)')), 'warrant': str(one('WARRANT()(address)')),
            'venue': str(one('VENUE()(address)')), 'allocator': str(one('ALLOCATOR()(address)')),
            'endTime': wt.to_int(one('END_TIME()(uint256)')), 'maxNotional': wt.to_int(one('MAX_NOTIONAL()(uint256)')),
            'agentIds': [wt.to_int(i) for i in ids]}


# ------------------------------------------------------------------ arithmetic (pure)

def usd6(amount_usd):
    """A USD amount (the model's number) as 6-dp tUSD units, floored (never more than the model asked for)."""
    return int((Decimal(str(amount_usd)) * 10**6).to_integral_value(rounding=ROUND_FLOOR))


def book_value_usd(book, answer):
    return book['tusd'] / 1e6 + book['hbar'] * answer / 1e16


def fill_out(side, amount_in, answer, spread_bps):
    """OracleSwap.swap's output, bit for bit: SELL tinybars -> tUSD, BUY tUSD -> tinybars."""
    if side == SELL:
        return amount_in * answer * (10_000 - spread_bps) // (10**10 * 10_000)
    return amount_in * 10**10 * (10_000 - spread_bps) // (answer * 10_000)


def sell_notional(amount_in, answer):
    """WarrantFund.trade's SELL notional in 6-dp USD, rounded UP (h-m3)."""
    return (amount_in * answer + 10**10 - 1) // 10**10


def utc(ts):
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def traded_from_receipt(rcpt, fund, topic=TRADED_TOPIC):
    """The fill as the fund logged it (`Traded`): out, price and the Chainlink round the venue filled at."""
    for l in rcpt.get('logs', []):
        if l.get('address', '').lower() == fund.lower() and l['topics'][0].lower() == topic.lower():
            d = l['data'][2:]
            w = [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]
            return {'side': w[0], 'amountIn': w[1], 'amountOut': w[2], 'price': w[3], 'roundId': str(w[4])}
    return None
