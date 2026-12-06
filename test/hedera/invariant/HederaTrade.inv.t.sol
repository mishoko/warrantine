// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {CommonBase} from "forge-std/Base.sol";
import {StdUtils} from "forge-std/StdUtils.sol";
import {console2} from "forge-std/console2.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {HederaBase, IFeed} from "../HederaBase.sol";
import {WarrantCore} from "../../../src/WarrantCore.sol";
import {HederaWarrant} from "../../../src/hedera/HederaWarrant.sol";
import {OracleSwap} from "../../../src/hedera/OracleSwap.sol";
import {Book} from "../../../src/hedera/IHedera.sol";
import {WarrantFundHarness} from "../WarrantFundHarness.sol";

/// @notice Drives the trade path (spec §4.3 GH1 item 6) densely: every curator heartbeats before each trade, so no book
///         goes late and latches early; the feed is served fresh at now with a bounded move, and slot times step by
///         30-60 minutes (minTradeInterval is 30 minutes). Capital moves through the harness: harness; re-run on the
///         real checkpoint at GF. Every refusal is caught and counted; the handler never reverts.
contract HederaTradeHandler is CommonBase, StdUtils {
    uint8 internal constant BUY = 0;
    uint8 internal constant SELL = 1;
    uint256 internal constant MAX_NOTIONAL = 5e6;

    WarrantFundHarness public fund;
    HederaWarrant public hw;
    IERC20 public tusd;
    address public feed;
    address public ops;
    uint256 public end;
    uint256[3] public ids;
    address[3] public curators;

    int256 public answer;
    uint80 public round;

    // ghosts
    uint256 public calls;
    uint256 public tradeCalls;
    uint256 public fills;
    uint256 public buys;
    uint256 public sells;
    uint256 public refusals;
    uint256 public latches; // a heartbeat or trade that latched MISSED_HEARTBEAT (expected 0 before END)
    uint256 public mints;
    uint256 public burns;

    constructor(WarrantFundHarness f, address feed_, address ops_, uint256[3] memory ids_, address[3] memory cur) {
        (fund, hw, tusd) = (f, f.WARRANT(), IERC20(f.TUSD()));
        (feed, ops, end, ids, curators) = (feed_, ops_, f.END_TIME(), ids_, cur);
        (uint80 r0, int256 a,,,) = IFeed(feed).latestRoundData();
        (answer, round) = (a, r0);
    }

    /// Heartbeat every book (each by its own curator), then the chosen book's curator trades at a fresh price.
    function trade(uint8 which, bool sell, uint256 amt, int16 moveBps, uint16 dtMin) external {
        ++calls;
        ++tradeCalls;
        _tick(30 minutes + uint256(dtMin % 31) * 1 minutes);
        _serve(moveBps);
        for (uint256 k; k < 3; ++k) {
            uint64 q0 = fund.book(ids[k]).qBlock;
            vm.prank(curators[k]);
            try fund.heartbeat(ids[k]) {
                if (q0 == 0 && fund.book(ids[k]).qBlock != 0) ++latches;
            } catch {}
        }
        uint256 i = which % 3;
        Book memory b = fund.book(ids[i]);
        uint256 cap;
        if (sell) {
            uint256 p = uint256(answer);
            cap = b.hbar;
            if (MAX_NOTIONAL * 1e10 / p < cap) cap = MAX_NOTIONAL * 1e10 / p;
        } else {
            cap = b.tusd < MAX_NOTIONAL ? b.tusd : MAX_NOTIONAL;
        }
        if (cap == 0) {
            // nothing to sell on this side yet: trade the other side
            sell = !sell;
            if (sell) {
                cap = b.hbar;
                uint256 p = uint256(answer);
                if (MAX_NOTIONAL * 1e10 / p < cap) cap = MAX_NOTIONAL * 1e10 / p;
            } else {
                cap = b.tusd < MAX_NOTIONAL ? b.tusd : MAX_NOTIONAL;
            }
            if (cap == 0) return;
        }
        uint256 amountIn = _bound(amt, 1, cap);
        uint64 q0i = b.qBlock;
        vm.prank(curators[i]);
        try fund.trade(ids[i], sell ? SELL : BUY, amountIn, 0) returns (uint256 out) {
            if (out > 0) {
                ++fills;
                sell ? ++sells : ++buys;
            } else if (q0i == 0 && fund.book(ids[i]).qBlock != 0) {
                ++latches;
            }
        } catch {
            ++refusals;
        }
    }

    /// OPS deposits, the harness settles it, and the checkpoint's allocation mints into an unlatched, non-VOID book.
    function allocate(uint8 which, uint256 usd) external {
        ++calls;
        uint256 i = which % 3;
        usd = _bound(usd, 1, 20e6);
        vm.startPrank(ops);
        tusd.approve(address(fund), usd);
        try fund.deposit(usd) {} catch {}
        vm.stopPrank();
        fund.h_settleDeposits();
        try fund.latchVoid(ids[i]) {} catch {}
        try fund.latchMissedHeartbeat(ids[i]) {} catch {}
        Book memory b = fund.book(ids[i]);
        (WarrantCore.Status s,,) = hw.status(ids[i]);
        uint256 idle = fund.idleTusd();
        if (
            idle == 0 || b.qBlock != 0 || b.voidAt != 0 || s == WarrantCore.Status.VOID
                || s == WarrantCore.Status.QUARANTINED || vm.getBlockTimestamp() >= end
        ) return;
        usd = _bound(usd, 1, idle);
        fund.h_mint(ids[i], usd, usd * 1e12);
        ++mints;
    }

    /// The checkpoint's recall or exit moves a book's pro-rata holdings, in kind, to idle.
    function burn(uint8 which, uint256 shares) external {
        ++calls;
        uint256 i = which % 3;
        uint256 s = fund.book(ids[i]).shares;
        if (s == 0) return;
        fund.h_burn(ids[i], _bound(shares, 1, s));
        ++burns;
    }

    function _tick(uint256 dt) internal {
        vm.warp(vm.getBlockTimestamp() + dt);
        vm.roll(vm.getBlockNumber() + 1);
    }

    /// A move of at most +/-2% from the last served answer, fresh at now.
    function _serve(int16 moveBps) internal {
        int256 m = int256(_bound(int256(moveBps), -200, 200));
        int256 a2 = answer * (10_000 + m) / 10_000;
        if (a2 <= 0) a2 = 1;
        ++round;
        answer = a2;
        uint256 t = vm.getBlockTimestamp();
        vm.mockCall(feed, abi.encodeWithSelector(IFeed.latestRoundData.selector), abi.encode(round, a2, t, t, round));
    }
}

/// @notice I-SOLV over the trade path (spec §4.3 GH1 item 14; gh1-fix r1 f5), with trades weighted 9 in 11 and two
///         coverage floors: every run of >= 48 calls fills at least once, and runs average at least 5 fills.
contract HederaTradeInvariantTest is HederaBase {
    HederaTradeHandler internal h;

    function setUp() public override {
        super.setUp();
        // deeper venue inventory, so fills are refused for a cause other than an empty venue
        vm.deal(OPS, 10_000e8);
        vm.startPrank(OPS);
        tusd.approve(address(venue), 500e6);
        venue.stock{value: 5_000e8}(500e6);
        vm.stopPrank();
        for (uint256 i; i < 3; ++i) {
            _bindOpen(i);
            _fundBook(i, 10e6); // the real checkpoint (GF); the handler below keeps the harness for trade-path share moves
        }
        h = new HederaTradeHandler(fund, FEED, OPS, ids, CURATOR);
        bytes4[] memory sel = new bytes4[](11);
        for (uint256 k; k < 8; ++k) {
            sel[k] = HederaTradeHandler.trade.selector;
        }
        sel[8] = HederaTradeHandler.allocate.selector;
        sel[9] = HederaTradeHandler.burn.selector;
        sel[10] = HederaTradeHandler.trade.selector;
        targetSelector(FuzzSelector({addr: address(h), selectors: sel}));
        targetContract(address(h));
        // F-037: the handler never reads msg.sender (it pranks the curators and OPS), so the only fuzz sender is pinned
        // to this test contract, a local account. Unpinned, forge drew senders at random or from the state dictionary
        // (one was a 105.2 HBAR balance read as an address); each the fork did not hold was an account lookup on the
        // 296 RPC mid-campaign, which Hashio failed (HTTP 504 twice, 525 once) in three 256x128 runs.
        targetSender(address(this));
    }

    /// I-SOLV: the fund's balances cover its counters, the books sum to the totals, and the venue covers its inventory.
    function invariant_I_SOLV_trade_path() public view {
        uint256 st;
        uint256 sh;
        uint256 ss;
        for (uint256 i; i < 3; ++i) {
            Book memory b = fund.book(ids[i]);
            (st, sh, ss) = (st + b.tusd, sh + b.hbar, ss + b.shares);
        }
        assertEq(st, fund.bookTusd(), "sum of book tUSD");
        assertEq(sh, fund.bookHbar(), "sum of book HBAR");
        assertEq(ss, fund.totalShares(), "sum of book shares");
        assertGe(
            tusd.balanceOf(address(fund)), fund.bookTusd() + fund.idleTusd() + fund.pendingDeposit(), "fund tUSD"
        );
        assertGe(address(fund).balance, fund.bookHbar() + fund.idleHbar(), "fund HBAR");
        assertGe(tusd.balanceOf(address(venue)), venue.tusdInventory(), "venue tUSD");
        assertGe(address(venue).balance, venue.hbarInventory(), "venue HBAR");
        assertEq(h.latches(), 0, "a book heartbeating before every trade never latched before END");
    }

    /// Coverage: every run of >= 48 calls must fill at least once (gh1-fix r2 f5a). The fills of those runs are summed
    /// across runs in the process environment; from the 16th such run on, the average must be at least 5 fills per run
    /// (and both sides must have filled). A profile with fewer runs logs that the average floor is not armed.
    function afterInvariant() public {
        console2.log("tcov calls tradeCalls fills", h.calls(), h.tradeCalls(), h.fills());
        console2.log("tcov buys sells refusals", h.buys(), h.sells(), h.refusals());
        console2.log("tcov latches mints burns", h.latches(), h.mints(), h.burns());
        if (h.calls() < 48) return;
        assertGe(h.fills(), 1, "coverage: a run of >= 48 calls filled nothing");
        uint256 runs = _acc("HTINV_RUNS", 1);
        uint256 fills = _acc("HTINV_FILLS", h.fills());
        uint256 buys = _acc("HTINV_BUYS", h.buys());
        uint256 sells = _acc("HTINV_SELLS", h.sells());
        console2.log("tcum runs fills buys", runs, fills, buys);
        console2.log("tcum sells", sells);
        if (runs < 16) {
            console2.log("tcum average floor not armed yet: runs", runs);
            return;
        }
        assertGe(fills, 5 * runs, "coverage: fewer than 5 fills per run on average");
        assertGt(buys, 0, "coverage: no BUY filled");
        assertGt(sells, 0, "coverage: no SELL filled");
    }

    function _acc(string memory key, uint256 add) internal returns (uint256 sum) {
        sum = vm.envOr(key, uint256(0)) + add;
        vm.setEnv(key, vm.toString(sum));
    }
}
