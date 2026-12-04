// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeCast} from "@openzeppelin/contracts/utils/math/SafeCast.sol";
import {WarrantCore} from "../WarrantCore.sol";
import {IIdentityRegistry} from "../interfaces/IERC8004.sol";
import {PriceRead} from "./PriceRead.sol";
import {HederaWarrant} from "./HederaWarrant.sol";
import {Terms, Book, IOracleSwap, REASON_MISSED_HEARTBEAT} from "./IHedera.sol";

/// @notice The Hedera referee and custody (spec §4.3; GH1 items 5-8, 13, 14): one book per agentId fixed at
///         construction, traded only by that book's curator key through `OracleSwap`, with the VOID and quarantine
///         latches the warrant reads. GH1 ships the trade path; the checkpoint (allocation, settlement, DRAWDOWN,
///         recall, the record from the checkpoint) arrives at GF and is the only external caller of `_mint`/`_burn`.
///         No owner, no proxy, no setter: every parameter is an immutable fixed at deploy.
contract WarrantFund {
    uint8 public constant BUY = 0; // tUSD -> HBAR
    uint8 public constant SELL = 1; // HBAR -> tUSD
    uint256 internal constant WAD = 1e18;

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
        (G_ID, G_FEED) = (c.gId, c.gFeed);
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
        if (_lateUnlatched(b, t)) {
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

    /// @notice LATE (GH1 item 8a), the one lateness predicate.
    function isLate(uint256 agentId) external view returns (bool) {
        return _isLate(_books[agentId], WARRANT.terms(agentId));
    }

    function _isLate(Book storage b, Terms memory t) internal view returns (bool) {
        // [MU-243]
        if (b.voidAt == 0) return _lateUnlatched(b, t);
        // a VOID-latched book: every term frozen at the latch [MU-362]
        uint256 ref = b.lastHeartbeat > t.bindTime ? b.lastHeartbeat : t.bindTime;
        // [MU-244] [MU-245] [MU-246]
        return b.voidShares && b.voidAt < END_TIME && b.voidAt > ref + t.heartbeat;
    }

    function _lateUnlatched(Book storage b, Terms memory t) internal view returns (bool) {
        // [MU-363]
        uint256 ref = b.lastHeartbeat > t.bindTime ? b.lastHeartbeat : t.bindTime;
        // [MU-247] [MU-248] [MU-249] [MU-250]
        return t.bindTime != 0 && b.shares > 0 && block.timestamp < END_TIME && block.timestamp > ref + t.heartbeat;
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
