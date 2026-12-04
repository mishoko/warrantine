// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeCast} from "@openzeppelin/contracts/utils/math/SafeCast.sol";
import {WarrantCore} from "../WarrantCore.sol";
import {IIdentityRegistry} from "../interfaces/IERC8004.sol";
import {PriceRead} from "./PriceRead.sol";
import {HederaWarrant} from "./HederaWarrant.sol";
import {Terms, Book, IOracleSwap, REASON_MISSED_HEARTBEAT, REASON_DRAWDOWN} from "./IHedera.sol";

/// @notice The Hedera referee and custody (spec §4.3; GH1 items 5-8, 13, 14): one book per agentId fixed at
///         construction, traded only by that book's curator key through `OracleSwap`, with the VOID and quarantine
///         latches the warrant reads, and the checkpoint (spec §2 steps 0-7; GF): exits and deposits settled first on
///         a snapshot, DRAWDOWN and MISSED_HEARTBEAT judged on it, the record retried, latched books recalled in kind,
///         new tUSD allocated by the allocator's weights to ACTIVE books, the peak raised, all only at a fresh price.
///         No owner, no proxy, no setter: every parameter is an immutable fixed at deploy; `setWeights` (ALLOCATOR,
///         immutable) is the documented exception (R3-D2) and touches only the next allocations.
contract WarrantFund {
    uint8 public constant BUY = 0; // tUSD -> HBAR
    uint8 public constant SELL = 1; // HBAR -> tUSD
    uint256 internal constant WAD = 1e18;
    uint256 internal constant BPS = 1e4;
    uint8 internal constant IN_CHECKPOINT = 2; // the lock's value while a checkpoint runs (step(i)'s flag)

    /// @notice Constructor arguments; every gas cap is written by script from a measurement (GH1 item 12).
    struct Config {
        address identity;
        address validation;
        address feed;
        address venue;
        address tusd;
        address ops;
        address allocator;
        uint256 endTime;
        uint256 maxPriceAge;
        uint256 checkInterval;
        uint256 maxNotional; // the per-trade cap a policy may not exceed, 6-dp USD
        uint256 gId;
        uint256 gVal;
        uint256 gFeed;
        uint256 gRec;
        uint256 gPost;
        uint256 cFrame;
        uint256 cStep; // step(i)'s own cost, written by script (G_MIN's first term)
        uint256 cap; // cumulative tUSD allocated per book, 6 dp (§3.6)
        uint256[] agentIds;
    }

    // ------------------------------------------------------------------ immutables

    address public immutable IDENTITY;
    address public immutable FEED;
    address public immutable VENUE;
    address public immutable TUSD;
    address public immutable OPS;
    address public immutable ALLOCATOR; // setWeights arrives at GF
    HederaWarrant public immutable WARRANT;
    uint256 public immutable END_TIME;
    uint256 public immutable MAX_PRICE_AGE;
    uint256 public immutable CHECK_INTERVAL;
    uint256 public immutable MAX_NOTIONAL;
    uint256 public immutable G_ID;
    uint256 public immutable G_FEED;
    uint256 public immutable G_MIN; // checked before each step(i): 64/63 x (own cost + sum over capped calls)
    uint256 public immutable CAP;
    uint256 internal immutable A0;
    uint256 internal immutable A1;
    uint256 internal immutable A2;

    // ------------------------------------------------------------------ state

    mapping(uint256 agentId => Book) internal _books;
    uint256 internal _lock; // 0 or 1: one storage lock over every state-changing entry (no transient storage on 296)
    uint64 public lastCheck; // written by the checkpoint (GF); 0 until the first one
    uint8 public staleRun; // consecutive stale checkpoints (GF)
    uint256 public pendingDeposit; // tUSD received, settled into idle at the next checkpoint (GF)
    uint256 public pendingExitWad; // the depositor's queued exit, a fraction of every book (1e18 = all) (GF settles)
    uint256 public idleTusd; // settled and unallocated
    uint256 public idleHbar; // recalled or burned, not yet returned
    uint256 public bookTusd; // sum of the books' tUSD
    uint256 public bookHbar; // sum of the books' HBAR (tinybars)
    uint256 public totalShares;
    uint256 public exitTusd; // settled exits owed to OPS (the exit bucket), paid by withdrawExit
    uint256 public exitHbar;
    uint16[3] public weights; // bps per agent slot, set by ALLOCATOR; used only by step 6 of later checkpoints

    /// @notice What only the checkpoint writes, per book.
    struct Mark {
        uint128 peak; // the highest navPerShare taken at a fresh checkpoint (step 7)
        uint128 nps; // the last measured navPerShare (0 = never minted); 1e18 = 1 USD per 1e18 shares
        uint128 allocated; // cumulative tUSD allocated (the cap)
        bool pending; // a pending observation (pTusd, pHbar, pShares), valued at the first fresh checkpoint
        uint128 pTusd;
        uint128 pHbar;
        uint128 pShares;
    }

    /// @notice The step-0 snapshot and step(i)'s verdict, per agent slot; read only while a checkpoint runs.
    struct Snap {
        uint128 tusd;
        uint128 hbar;
        uint128 shares;
        uint8 st; // 0 = step(i) failed or not run; else the book's status + 1
        bool alloc; // step 6 may fund this book
    }

    mapping(uint256 agentId => Mark) internal _marks;
    Snap[3] internal _snap;

    // ------------------------------------------------------------------ events and errors

    event Opened(uint256 indexed agentId, address trader);
    event Traded(
        uint256 indexed agentId, uint8 side, uint256 amountIn, uint256 amountOut, uint256 price, uint80 roundId
    );
    event Heartbeat(uint256 indexed agentId);
    event Latched(uint256 indexed agentId, uint8 reason);
    event Voided(uint256 indexed agentId, uint8 reason, bool voidShares, int256 answer, uint256 updatedAt);
    event IdentityUnknown(uint256 indexed agentId);
    event DepositQueued(uint256 amount);
    event ExitQueued(uint256 shareWad);
    event ExitSettled(uint256 wad, uint256[3] burned, uint256 tOut, uint256 hOut);
    event ExitPaid(uint256 tusd, uint256 hbar);
    event WeightsSet(uint16[3] bps);
    event StepFailed(uint256 indexed agentId, bytes reason);
    event Allocated(uint256 indexed agentId, uint256 usd, uint256 shares, uint256 navPerShare);
    event Checked(uint256 indexed agentId, bool fresh, uint256 navPerShare, uint256 peak, uint8 status);

    error BadDeploy();
    error BadVenue();
    error Locked();
    error NotBound();
    error NotWallet();
    error BookOpen();
    error NotTrader();
    error Void();
    error IdentityRead();
    error IsLatched();
    error Ended();
    error BadSide();
    error TooSoon();
    error Holding();
    error Notional();
    error NotLate();
    error NotOps();
    error NotVenue();
    error BadAmount();
    error NotAllocator();
    error BadWeights();
    error NotActive();

    modifier nonReentrant() {
        // [MU-326]
        if (_lock != 0) revert Locked();
        _lock = 1;
        _;
        _lock = 0;
    }

    constructor(Config memory c) {
        uint256 n = c.agentIds.length;
        // [MU-327] [MU-328]
        if (n == 0 || n > 3) revert BadDeploy();
        for (uint256 i; i < n; ++i) {
            // [MU-329]
            if (c.agentIds[i] == 0) revert BadDeploy();
            for (uint256 j; j < i; ++j) {
                // [MU-330]
                if (c.agentIds[i] == c.agentIds[j]) revert BadDeploy();
            }
        }
        // [MU-331] [MU-332] [MU-333]
        if (c.endTime <= block.timestamp || c.maxNotional == 0 || c.checkInterval == 0) revert BadDeploy();
        // the venue was deployed first, naming this address; a mismatch fails closed here (GH1 item 2), and so does a
        // venue reporting a spread other than the 100 bps the spec fixes (gh1-fix r1 f3)
        // [MU-334] [MU-335] [MU-336] [MU-337] [MU-338] [MU-339] [MU-340] [MU-373]
        IOracleSwap v = IOracleSwap(c.venue);
        if (
            v.FUND() != address(this) || v.FEED() != c.feed || v.MAX_PRICE_AGE() != c.maxPriceAge
                || v.END_TIME() != c.endTime || v.TUSD() != c.tusd || v.OPS() != c.ops || v.G_FEED() != c.gFeed
                || v.SPREAD_BPS() != 100
        ) revert BadVenue();
        (IDENTITY, FEED, VENUE, TUSD, OPS, ALLOCATOR) = (c.identity, c.feed, c.venue, c.tusd, c.ops, c.allocator);
        (END_TIME, MAX_PRICE_AGE, CHECK_INTERVAL, MAX_NOTIONAL) =
            (c.endTime, c.maxPriceAge, c.checkInterval, c.maxNotional);
        (G_ID, G_FEED, CAP) = (c.gId, c.gFeed, c.cap);
        // [MU-523] G_MIN from the caps, never from honest costs (§2, r8-M2, r9-m1): step(i)'s capped calls are latchVoid's two
        // Identity reads and its feed read, status's two Identity reads, and the record's write at G_REC
        G_MIN = (c.cStep + 4 * (c.gId * 64 / 63 + c.gPost) + (c.gFeed * 64 / 63 + c.gPost) + (c.gRec * 64 / 63 + c.gPost))
            * 64 / 63;
        A0 = c.agentIds[0];
        // [MU-341] [MU-342]
        A1 = n > 1 ? c.agentIds[1] : 0;
        A2 = n > 2 ? c.agentIds[2] : 0;
        WARRANT = new HederaWarrant(c.identity, c.validation, c.gId, c.gVal, c.gRec, c.gPost, c.cFrame, c.endTime);
    }

    // ------------------------------------------------------------------ the curator's path

    /// @notice Fixes the book's trader once: only after bind, only by the wallet bound for that agent.
    function openBook(uint256 agentId) external {
        Terms memory t = WARRANT.terms(agentId);
        // [MU-343]
        if (t.bindTime == 0) revert NotBound();
        // [MU-220]
        if (msg.sender != t.wallet) revert NotWallet();
        Book storage b = _books[agentId];
        // [MU-221]
        if (b.trader != address(0)) revert BookOpen();
        b.trader = msg.sender;
        emit Opened(agentId, msg.sender);
    }

    /// @notice One trade through the venue (GH1 item 6). If the book is LATE, latches MISSED_HEARTBEAT and returns 0
    ///         without trading (no revert, which would undo the latch).
    function trade(uint256 agentId, uint8 side, uint256 amountIn, uint256 minOut)
        external
        nonReentrant
        returns (uint256 out)
    {
        // [MU-344]
        if (side > SELL) revert BadSide();
        (Book storage b, Terms memory t, bool late) = _gate(agentId, side == BUY);
        // [MU-345]
        if (late) return 0;
        // [MU-222]
        if (block.timestamp < uint256(b.lastTrade) + t.minTradeInterval) revert TooSoon();
        uint256 price;
        uint80 roundId;
        uint256 notional;
        // [MU-346]
        if (side == SELL) {
            // [MU-223]
            if (amountIn > b.hbar) revert Holding();
            (out, price, roundId) = IOracleSwap(VENUE).swap{value: amountIn}(SELL, amountIn, minOut);
            notional = (amountIn * price + 1e10 - 1) / 1e10; // rounded UP (h-m3)
            (b.hbar, b.tusd) = (b.hbar - SafeCast.toUint128(amountIn), b.tusd + SafeCast.toUint128(out));
            (bookHbar, bookTusd) = (bookHbar - amountIn, bookTusd + out);
        } else {
            // [MU-224]
            if (amountIn > b.tusd) revert Holding();
            IERC20(TUSD).approve(VENUE, amountIn);
            (out, price, roundId) = IOracleSwap(VENUE).swap(BUY, amountIn, minOut);
            notional = amountIn;
            (b.tusd, b.hbar) = (b.tusd - SafeCast.toUint128(amountIn), b.hbar + SafeCast.toUint128(out));
            (bookTusd, bookHbar) = (bookTusd - amountIn, bookHbar + out);
        }
        // [MU-225]
        if (notional > t.maxNotionalUsd) revert Notional();
        (b.lastTrade, b.lastHeartbeat) = (uint64(block.timestamp), uint64(block.timestamp));
        emit Traded(agentId, side, amountIn, out, price, roundId);
    }

    /// @notice The curator's liveness signal (GH1 item 7): the same gates as `trade`, then `lastHeartbeat = now`.
    function heartbeat(uint256 agentId) external nonReentrant {
        (Book storage b,, bool late) = _gate(agentId, false);
        // [MU-347]
        if (late) return;
        b.lastHeartbeat = uint64(block.timestamp);
        emit Heartbeat(agentId);
    }

    /// @notice Steps 1-4 of `trade` (GH1 item 6), shared with `heartbeat`.
    function _gate(uint256 agentId, bool buy) internal returns (Book storage b, Terms memory t, bool late) {
        b = _books[agentId];
        // 1. only the book's trader (an unopened book has none) [MU-226]
        if (msg.sender != b.trader) revert NotTrader();
        t = WARRANT.terms(agentId);
        // 2. VOID read live; an unknown identity allows only a SELL (and a heartbeat)
        (uint8 vr, bool unknown) = _voidRead(agentId, t);
        // [MU-227]
        if (vr != 0) revert Void();
        // [MU-348]
        if (unknown) {
            // [MU-228]
            if (buy) revert IdentityRead();
            emit IdentityUnknown(agentId);
        }
        // 3. either latch, or END [MU-229] [MU-230]
        if (b.qBlock != 0 || b.voidAt != 0) revert IsLatched();
        // [MU-231]
        if (block.timestamp >= END_TIME) revert Ended();
        // 4. lateness, judged before lastHeartbeat is raised (the book is not VOID here)
        // [MU-232]
        if (_lateUnlatched(b, t, b.shares)) {
            (b.qBlock, b.qReason) = (uint64(block.number), REASON_MISSED_HEARTBEAT);
            emit Latched(agentId, b.qReason);
            late = true;
        }
    }

    // ------------------------------------------------------------------ the open latches

    /// @notice Open (GH1 item 8b): latches VOID if a successful Identity read differs from bind. A no-op on an unbound
    ///         book or one already VOID-latched; runs at or after END_TIME too (VOID is a fact, not a judgement).
    function latchVoid(uint256 agentId) external nonReentrant {
        _latchVoid(agentId, _books[agentId].shares);
    }

    /// @notice Open (GH1 item 8c): VOID first, then MISSED_HEARTBEAT iff before END_TIME, LATE, and no quarantine
    ///         latch is set; otherwise reverts `NotLate`.
    function latchMissedHeartbeat(uint256 agentId) external nonReentrant {
        Book storage b = _books[agentId];
        _latchVoid(agentId, b.shares);
        // [MU-233] [MU-234] [MU-349]
        if (block.timestamp >= END_TIME || b.qBlock != 0 || !_isLate(b, WARRANT.terms(agentId))) revert NotLate();
        (b.qBlock, b.qReason) = (uint64(block.number), REASON_MISSED_HEARTBEAT);
        emit Latched(agentId, b.qReason);
    }

    /// @notice The VOID latch's body. `sharesAtLatch` is the step-0 snapshot inside a checkpoint (GF) and the live
    ///         shares everywhere else; shares change only at a checkpoint, so the two agree (GH1 item 8b).
    function _latchVoid(uint256 agentId, uint256 sharesAtLatch) internal {
        Book storage b = _books[agentId];
        // [MU-235]
        if (b.voidAt != 0) return;
        Terms memory t = WARRANT.terms(agentId);
        // [MU-236]
        if (t.bindTime == 0) return;
        (uint8 vr,) = _voidRead(agentId, t);
        // a failed read latches nothing [MU-237]
        if (vr == 0) return;
        (bool ok,, int256 answer, uint256 updatedAt) = PriceRead.read(FEED, G_FEED);
        // the stored price is usable only if it was fresh at voidAt; 0 = stale [MU-238] [MU-350]
        if (!ok || !PriceRead.fresh(answer, updatedAt, MAX_PRICE_AGE)) (answer, updatedAt) = (0, 0);
        // [MU-239]
        (b.voidAt, b.voidShares, b.voidReason) = (uint64(block.timestamp), sharesAtLatch > 0, vr);
        (b.voidAnswer, b.voidUpdatedAt) = (answer, uint64(updatedAt));
        emit Voided(agentId, vr, sharesAtLatch > 0, answer, updatedAt);
    }

    // ------------------------------------------------------------------ the depositor (OPS), queued for GF

    /// @notice Queues a deposit of tUSD; refused while any bound book's identity cannot be read (GH1 item 13).
    function deposit(uint256 amount) external nonReentrant {
        // [MU-351]
        if (msg.sender != OPS) revert NotOps();
        // [MU-352]
        if (amount == 0) revert BadAmount();
        uint256[3] memory ids = [A0, A1, A2];
        for (uint256 i; i < 3; ++i) {
            // [MU-353]
            if (ids[i] == 0) continue;
            Terms memory t = WARRANT.terms(ids[i]);
            // [MU-354]
            if (t.bindTime == 0) continue;
            (, bool unknown) = _voidRead(ids[i], t);
            // [MU-240]
            if (unknown) revert IdentityRead();
        }
        pendingDeposit += amount;
        // [MU-355]
        if (!IERC20(TUSD).transferFrom(OPS, address(this), amount)) revert BadAmount();
        emit DepositQueued(amount);
    }

    /// @notice Queues the depositor's exit: a fraction of every book, in kind, settled first at the next checkpoint.
    ///         Never blocked by a latch, VOID, identity or feed state (I-EXIT).
    function requestExit(uint256 shareWad) external nonReentrant {
        // [MU-356]
        if (msg.sender != OPS) revert NotOps();
        // [MU-357] [MU-358]
        if (shareWad == 0 || shareWad > WAD) revert BadAmount();
        // [MU-374]
        pendingExitWad = shareWad;
        emit ExitQueued(shareWad);
    }

    /// @notice Pays the whole exit bucket to OPS (GH1 item 13): a pull, never gated by a latch, VOID, identity or feed
    ///         state (I-EXIT), so a payee can never make a checkpoint revert.
    function withdrawExit() external nonReentrant {
        // [MU-452]
        if (msg.sender != OPS) revert NotOps();
        (uint256 t, uint256 h) = (exitTusd, exitHbar);
        (exitTusd, exitHbar) = (0, 0);
        // [MU-453]
        if (!IERC20(TUSD).transfer(OPS, t)) revert BadAmount();
        (bool sent,) = OPS.call{value: h}("");
        // [MU-454]
        if (!sent) revert BadAmount();
        emit ExitPaid(t, h);
    }

    // ------------------------------------------------------------------ the allocator (R3-D2, the documented exception)

    /// @notice The allocator's split of new tUSD, one weight per agent slot in bps (sum <= 10,000). Affects only step 6
    ///         of later checkpoints; reverts if any non-zero weight targets an agent whose status is not ACTIVE. Never
    ///         touches status, recalls or withdrawals (H3).
    function setWeights(uint16[] calldata bps) external nonReentrant {
        // [MU-455]
        if (msg.sender != ALLOCATOR) revert NotAllocator();
        // [MU-456]
        if (bps.length != 3) revert BadWeights();
        uint256[3] memory ids = [A0, A1, A2];
        uint256 sum;
        for (uint256 i; i < 3; ++i) {
            sum += bps[i];
            // [MU-457]
            if (bps[i] == 0) continue;
            (WarrantCore.Status st,,) = WARRANT.status(ids[i]);
            // [MU-458]
            if (st != WarrantCore.Status.ACTIVE) revert NotActive();
        }
        // [MU-459]
        if (sum > BPS) revert BadWeights();
        weights = [bps[0], bps[1], bps[2]];
        emit WeightsSet(weights);
    }

    // ------------------------------------------------------------------ the checkpoint (spec §2 steps 0-7)

    /// @notice Open to anyone; also run by FundClock. Holds the fund lock for its whole run, so no latch, trade, exit
    ///         or re-entrant quarantine can interleave. Nothing in steps 1-5 can block step 0 or the clock (W-B2/W-M3).
    function checkpoint() external {
        // the checkpoint lock, whose value 2 is step(i)'s flag [MU-460]
        if (_lock > 0) revert Locked();
        // [MU-520]
        _lock = IN_CHECKPOINT;
        uint256[3] memory ids = [A0, A1, A2];
        // 0. snapshot every book first; then the exit, in kind, on the snapshot; THEN the deposit
        for (uint256 i; i < 3; ++i) {
            Book storage b = _books[ids[i]];
            // cast bound: the Book fields are uint128 already, so the copy is exact
            _snap[i] = Snap(b.tusd, b.hbar, b.shares, 0, false);
        }
        uint256 wad = pendingExitWad;
        // [MU-461] [MU-521] [MU-522]
        if (wad != 0) _settleExit(ids, wad);
        (idleTusd, pendingDeposit) = (idleTusd + pendingDeposit, 0);
        // 1. the feed, under the isolation rule; this checkpoint's time and freshness
        // (a failed read returns answer 0, which is never fresh)
        (,, int256 answer, uint256 updatedAt) = PriceRead.read(FEED, G_FEED);
        // cast bound: fresh implies answer > 0, so the cast is exact [MU-463]
        uint256 price = PriceRead.fresh(answer, updatedAt, MAX_PRICE_AGE) ? uint256(answer) : 0;
        lastCheck = uint64(block.timestamp);
        // [MU-464] [MU-465]
        if (price != 0) staleRun = 0;
        else if (staleRun < type(uint8).max) ++staleRun;
        // 2-5 per bound book, each in its own frame under try/catch; G_MIN before each, or the whole checkpoint reverts
        for (uint256 i; i < 3; ++i) {
            // only bound books (an empty slot reads unbound) [MU-467]
            if (WARRANT.terms(ids[i]).bindTime == 0) continue;
            // [MU-468]
            if (gasleft() < G_MIN) revert WarrantCore.GasGuard();
            try this.step(i, price) {}
            catch (bytes memory e) {
                // GasGuard is the only error re-raised: the caller cannot starve a step into a skip (r9-m1) [MU-469]
                // cast bound: bytes4(e) reads the selector only (an empty reason reads 0, never GasGuard)
                if (bytes4(e) == WarrantCore.GasGuard.selector) revert WarrantCore.GasGuard();
                emit StepFailed(ids[i], e);
            }
        }
        // 6. only at a fresh price: new tUSD (idle after steps 0 and 5) by weight to the books step(i) cleared
        // [MU-470]
        if (price != 0) _allocate(ids);
        for (uint256 i; i < 3; ++i) {
            Snap storage s = _snap[i];
            // [MU-471]
            if (s.st == 0) continue;
            Mark storage m = _marks[ids[i]];
            // 7. only at a fresh price, after steps 2 and 6: the peak [MU-472] [MU-524] [MU-525]
            if (price != 0 && m.nps > m.peak) m.peak = m.nps;
            emit Checked(ids[i], price != 0, m.nps, m.peak, s.st - 1);
        }
        _lock = 0;
    }

    /// @notice One book's steps 2-5 (and its step-6 verdict), run only by the checkpoint's own self-call while it
    ///         runs; `price` is this checkpoint's fresh answer, 0 = stale.
    function step(uint256 i, uint256 price) external {
        // [MU-473] [MU-474]
        if (msg.sender != address(this) || _lock != IN_CHECKPOINT) revert Locked();
        uint256 id = [A0, A1, A2][i];
        Book storage b = _books[id];
        Mark storage m = _marks[id];
        Snap memory s = _snap[i];
        // VOID first, on the step-0 snapshot (GH1 item 8b; gh1 r3 h3-M1) [MU-475]
        _latchVoid(id, s.shares);
        Terms memory t = WARRANT.terms(id);
        bool ended = block.timestamp >= END_TIME;
        bool valued;
        // 2. DRAWDOWN on the snapshot, or on a pending observation; a VOID book once, as of voidAt (its step 5 below
        //    empties it in the same step, so it is never valued again) [MU-476] [MU-477]
        if (s.shares > 0 || m.pending) {
            uint256 p = price;
            // a VOID book: the answer stored at voidAt, if it was fresh then (voidUpdatedAt is written only with voidAt,
            // and only for a fresh answer > 0, so the cast is exact) [MU-479]
            if (b.voidUpdatedAt != 0) p = uint256(b.voidAnswer);
            // [MU-480]
            if (p != 0) {
                // a pending observation, else the snapshot [MU-535]
                (uint256 vT, uint256 vH, uint256 vS) = m.pending ? (m.pTusd, m.pHbar, m.pShares) : (s.tusd, s.hbar, s.shares);
                // one final floor after every multiplication (gh1-fix r3-b): tUSD 6 dp -> 16, HBAR 8 dp x answer 8 dp
                // [MU-531]
                uint256 nps = (vT * 1e10 + vH * p) * 1e20 / vS;
                // [MU-481] [MU-482] [MU-483]
                if (!ended && b.qBlock == 0 && nps * BPS < uint256(m.peak) * (BPS - t.maxDrawdownBps)) {
                    (b.qBlock, b.qReason) = (uint64(block.number), REASON_DRAWDOWN);
                    emit Latched(id, REASON_DRAWDOWN);
                }
                (m.nps, m.pending, valued) = (SafeCast.toUint128(nps), false, true);
            }
        }
        // 3. MISSED_HEARTBEAT on the snapshot: a VOID book on voidShares and voidAt; never at or after END
        // [MU-485] [MU-486] [MU-487] [MU-488]
        if (!ended && b.qBlock == 0 && (b.voidAt != 0 ? _isLate(b, t) : _lateUnlatched(b, t, s.shares))) {
            (b.qBlock, b.qReason) = (uint64(block.number), REASON_MISSED_HEARTBEAT);
            emit Latched(id, REASON_MISSED_HEARTBEAT);
        }
        // 4b. outside any filter: a latch not yet recorded is recorded (fixed cap G_REC), or stays pending [MU-489]
        if (b.qBlock != 0) WARRANT.recordQuarantine(id);
        // 5. the latch alone recalls, in kind, to idle [MU-490] [MU-491] [MU-526]
        if (b.qBlock != 0 || b.voidAt != 0) _burn(id, b.shares);
        // a book emptied unvalued keeps its snapshot as a pending observation (r4-m2; a VOID book until judged)
        // (a pending book has 0 snapshot shares: nothing mints into it before it is valued)
        // [MU-492] [MU-493] [MU-494]
        if (!valued && s.shares > 0 && b.shares == 0) {
            (m.pending, m.pTusd, m.pHbar, m.pShares) = (true, s.tusd, s.hbar, s.shares);
        }
        // step 6's verdict: ACTIVE (status() reads the latch alone as QUARANTINED). §2 step 6 also requires "valued at
        // this fresh price in step 2, OR 0 shares, empty holdings and no pending observation": step 6 runs only at a
        // fresh price, where step 2 values every non-VOID book with snapshot shares or a pending observation, and a
        // book with 0 shares holds nothing (every burn of all shares moves all holdings), so an ACTIVE book whose
        // step succeeded always meets it; a failed step leaves `alloc` false (r4-m2 case A).
        (WarrantCore.Status st,,) = WARRANT.status(id);
        // [MU-498] [MU-527]
        (_snap[i].st, _snap[i].alloc) = (uint8(st) + 1, st == WarrantCore.Status.ACTIVE);
    }

    /// @dev Step 0's exit (GH1 item 13; gh1-fix r2 f2a, r3): from each book with snapshot shares, burn
    ///      floor(shares x wad) and pay floor(holding x burned / shares) of each asset, plus floor(idle x wad); every
    ///      amount rounds down and goes to the exit bucket owed to OPS, never to idle.
    function _settleExit(uint256[3] memory ids, uint256 wad) internal {
        uint256[3] memory burned;
        (uint256 tOut, uint256 hOut) = (idleTusd * wad / WAD, idleHbar * wad / WAD);
        (idleTusd, idleHbar) = (idleTusd - tOut, idleHbar - hOut);
        for (uint256 i; i < 3; ++i) {
            Snap memory s = _snap[i];
            // a book with 0 snapshot shares is untouched [MU-503]
            if (s.shares == 0) continue;
            // every amount rounds down [MU-529] [MU-530] [MU-532]
            uint256 sh = uint256(s.shares) * wad / WAD;
            uint256 t = uint256(s.tusd) * sh / s.shares;
            uint256 h = uint256(s.hbar) * sh / s.shares;
            Book storage b = _books[ids[i]];
            (b.tusd, b.hbar, b.shares) =
                (b.tusd - SafeCast.toUint128(t), b.hbar - SafeCast.toUint128(h), b.shares - SafeCast.toUint128(sh));
            (bookTusd, bookHbar, totalShares) = (bookTusd - t, bookHbar - h, totalShares - sh);
            (burned[i], tOut, hOut) = (sh, tOut + t, hOut + h);
        }
        // owed to OPS, never idle [MU-528]
        (exitTusd, exitHbar, pendingExitWad) = (exitTusd + tOut, exitHbar + hOut, 0);
        emit ExitSettled(wad, burned, tOut, hOut);
    }

    /// @dev Step 6: `idleTusd` split by weight among the books step(i) cleared, each up to its cumulative cap, minted at
    ///      the book's last navPerShare (1e18 only for a first mint); shares round down.
    function _allocate(uint256[3] memory ids) internal {
        uint256 base = idleTusd;
        for (uint256 i; i < 3; ++i) {
            // [MU-504]
            if (!_snap[i].alloc) continue;
            Mark storage m = _marks[ids[i]];
            uint256 usd = base * weights[i] / BPS;
            uint256 room = CAP - m.allocated;
            // [MU-505]
            if (usd > room) usd = room;
            // [MU-506]
            if (usd == 0) continue;
            // [MU-507]
            uint256 nps = m.nps == 0 ? WAD : m.nps;
            // shares round down [MU-533]
            uint256 shares = usd * 1e30 / nps;
            (m.allocated, m.nps) = (m.allocated + SafeCast.toUint128(usd), SafeCast.toUint128(nps));
            _mint(ids[i], usd, shares);
            emit Allocated(ids[i], usd, shares, nps);
        }
    }

    /// @notice HBAR arrives only from the venue, through a contract call. A native HAPI transfer credits this
    ///         contract without running code, so book balances are internal counters (I-SOLV is `>=`).
    receive() external payable {
        // [MU-241]
        if (msg.sender != VENUE) revert NotVenue();
    }

    // ------------------------------------------------------------------ shares (GF's checkpoint is the only caller)

    /// @notice Moves `usd` settled tUSD into the book and mints `shares`. A book going from 0 shares to > 0 starts its
    ///         heartbeat clock now (r2-B1, r3-M2).
    function _mint(uint256 agentId, uint256 usd, uint256 shares) internal {
        Book storage b = _books[agentId];
        idleTusd -= usd;
        (b.tusd, bookTusd) = (b.tusd + SafeCast.toUint128(usd), bookTusd + usd);
        // [MU-242] [MU-359]
        if (b.shares == 0 && shares > 0) b.lastHeartbeat = uint64(block.timestamp);
        (b.shares, totalShares) = (b.shares + SafeCast.toUint128(shares), totalShares + shares);
    }

    /// @notice Burns `shares` and moves their pro-rata holdings, in kind, out of the book into idle.
    function _burn(uint256 agentId, uint256 shares) internal {
        Book storage b = _books[agentId];
        uint256 s = b.shares;
        // [MU-360]
        if (shares > s) revert BadAmount();
        // [MU-361]
        if (shares == 0) return;
        uint256 tOut = uint256(b.tusd) * shares / s;
        uint256 hOut = uint256(b.hbar) * shares / s;
        (b.tusd, b.hbar, b.shares) =
            (b.tusd - SafeCast.toUint128(tOut), b.hbar - SafeCast.toUint128(hOut), SafeCast.toUint128(s - shares));
        (bookTusd, bookHbar, totalShares) = (bookTusd - tOut, bookHbar - hOut, totalShares - shares);
        (idleTusd, idleHbar) = (idleTusd + tOut, idleHbar + hOut);
    }

    // ------------------------------------------------------------------ views

    function isAgent(uint256 agentId) public view returns (bool) {
        return agentId != 0 && (agentId == A0 || agentId == A1 || agentId == A2);
    }

    function agentIds() external view returns (uint256[3] memory) {
        return [A0, A1, A2];
    }

    function book(uint256 agentId) external view returns (Book memory) {
        return _books[agentId];
    }

    function mark(uint256 agentId) external view returns (Mark memory) {
        return _marks[agentId];
    }

    /// @notice LATE (GH1 item 8a), the one lateness predicate.
    function isLate(uint256 agentId) external view returns (bool) {
        return _isLate(_books[agentId], WARRANT.terms(agentId));
    }

    function _isLate(Book storage b, Terms memory t) internal view returns (bool) {
        // [MU-243]
        if (b.voidAt == 0) return _lateUnlatched(b, t, b.shares);
        // a VOID-latched book: every term frozen at the latch [MU-362]
        uint256 ref = b.lastHeartbeat > t.bindTime ? b.lastHeartbeat : t.bindTime;
        // [MU-244] [MU-245] [MU-246]
        return b.voidShares && b.voidAt < END_TIME && b.voidAt > ref + t.heartbeat;
    }

    /// @dev `shares`: the live shares, or inside a checkpoint the step-0 snapshot's (§2 step 3; GH1 item 8a).
    function _lateUnlatched(Book storage b, Terms memory t, uint256 shares) internal view returns (bool) {
        // [MU-363]
        uint256 ref = b.lastHeartbeat > t.bindTime ? b.lastHeartbeat : t.bindTime;
        // [MU-247] [MU-248] [MU-249] [MU-250]
        return t.bindTime != 0 && shares > 0 && block.timestamp < END_TIME && block.timestamp > ref + t.heartbeat;
    }

    /// @notice A live VOID read under the isolation rule: a successful read that differs from bind is VOID; a failed
    ///         read is `unknown`, never VOID.
    function _voidRead(uint256 agentId, Terms memory t) internal view returns (uint8, bool) {
        (bool okO, address o) = WarrantCore.readAddress(
            IDENTITY, abi.encodeCall(IIdentityRegistry.ownerOf, (agentId)), G_ID
        );
        // [MU-251] [MU-364]
        if (okO && o != t.owner) return (WarrantCore.R_VOID_OWNER, false);
        (bool okW, address w) = WarrantCore.readAddress(
            IDENTITY, abi.encodeCall(IIdentityRegistry.getAgentWallet, (agentId)), G_ID
        );
        // [MU-252] [MU-365]
        if (okW && w != t.wallet) return (WarrantCore.R_VOID_WALLET, false);
        return (0, !okO || !okW);
    }
}
