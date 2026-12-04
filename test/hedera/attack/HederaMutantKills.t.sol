// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {HederaBase, IFeed} from "../HederaBase.sol";
import {WarrantCore} from "../../../src/WarrantCore.sol";
import {IIdentityRegistry} from "../../../src/interfaces/IERC8004.sol";
import {WarrantFund} from "../../../src/hedera/WarrantFund.sol";
import {HederaWarrant} from "../../../src/hedera/HederaWarrant.sol";
import {OracleSwap} from "../../../src/hedera/OracleSwap.sol";
import {Book} from "../../../src/hedera/IHedera.sol";
import {WarrantFundHarness} from "../WarrantFundHarness.sol";

/// @dev Failure injection: an ERC-20 whose transfer and transferFrom return false (moving nothing) while `fail` is set.
contract MKToken is ERC20 {
    bool public fail;

    constructor(address to, uint256 supply) ERC20("mk", "MK") {
        _mint(to, supply);
    }

    function decimals() public pure override returns (uint8) {
        return 6;
    }

    function setFail(bool f) external {
        fail = f;
    }

    function transfer(address to, uint256 v) public override returns (bool) {
        if (fail) return false;
        return super.transfer(to, v);
    }

    function transferFrom(address from, address to, uint256 v) public override returns (bool) {
        if (fail) return false;
        return super.transferFrom(from, to, v);
    }
}

/// @dev A FUND or OPS stand-in for a standalone venue: accepts HBAR only while `accept` is set.
contract MKSink {
    bool public accept = true;

    function setAccept(bool a) external {
        accept = a;
    }

    receive() external payable {
        require(accept, "rejected");
    }
}

interface IMKFund {
    function latchVoid(uint256 agentId) external;
}

/// @dev Failure injection: a venue with the pairing getters the fund's constructor checks, whose swap re-enters the
///      fund (an open entry, latchVoid) while armed. Fills nothing; returns out = 0. Its reported spread is a
///      constructor argument, so a stand-in that differs from a good pairing only in spread can be built.
contract MKReentrantVenue {
    address public immutable FUND;
    address public immutable FEED;
    address public immutable TUSD;
    address public immutable OPS;
    uint256 public immutable MAX_PRICE_AGE;
    uint256 public immutable END_TIME;
    uint256 public immutable G_FEED;
    uint256 public immutable SPREAD_BPS;
    uint256 public armedId;

    constructor(address f, address feed, address t, address o, uint256 age, uint256 end, uint256 g, uint256 spread) {
        (FUND, FEED, TUSD, OPS, MAX_PRICE_AGE, END_TIME, G_FEED) = (f, feed, t, o, age, end, g);
        SPREAD_BPS = spread;
    }

    function arm(uint256 id) external {
        armedId = id;
    }

    function swap(uint8, uint256, uint256) external payable returns (uint256, uint256, uint80) {
        if (armedId != 0) IMKFund(FUND).latchVoid(armedId);
        return (0, 1, 0);
    }
}

/// @dev Etched over the live Validation registry after bind: counts calls and, while armed, re-enters quarantine once
///      from inside the terminal write. It sees the registry's storage, so `arm` resets every slot it uses.
contract MKReEnterer {
    uint256 public calls;
    address public target;
    uint256 public id;
    bool public reentered;
    bool public innerOk;

    function arm(address t, uint256 i) external {
        (calls, target, id, reentered, innerOk) = (0, t, i, false, false);
    }

    fallback() external {
        ++calls;
        if (calls == 1 && target != address(0)) {
            (innerOk,) = target.call(abi.encodeWithSignature("quarantine(uint256)", id));
            reentered = true;
        }
    }
}

/// @notice GH1 mutation kills (spec §4.3 item 14, §9.2): the cells the first mutation pass of the Hedera contracts
///         showed missing, each derived from the spec's rule, never from the mutant. Each attack asserts the attack
///         fails and carries a positive control. Shares come from the harness (harness; re-run on the real checkpoint
///         at GF); the stale-price status writes `staleRun` with vm.store, standing in for GF's checkpoint.
contract HederaMutantKillsTest is HederaBase {
    uint256 internal constant HB = 6 hours; // _policy().heartbeat
    uint8 internal constant R_STALE_PRICE = 16;
    bytes4 internal constant PANIC = 0x4e487b71; // Panic(uint256)

    // ------------------------------------------------------------------ helpers

    function _mockFeed(int256 answer, uint256 updatedAt) internal {
        vm.mockCall(
            FEED,
            abi.encodeWithSelector(IFeed.latestRoundData.selector),
            abi.encode(uint80(7), answer, updatedAt, updatedAt, uint80(7))
        );
    }

    /// @dev Book 0 filed, bound, opened and funded with $10 at one timestamp; returns that timestamp.
    function _live() internal returns (uint256 t0) {
        _bindOpen(0);
        _fundBook(0, 10e6);
        t0 = vm.getBlockTimestamp();
    }

    function _settle(uint256 usd) internal {
        vm.startPrank(OPS);
        tusd.approve(address(fund), usd);
        fund.deposit(usd);
        vm.stopPrank();
        fund.h_settleDeposits();
    }

    function _reset(uint256 i) internal {
        vm.prank(CURATOR[i]);
        IDENTITY.unsetAgentWallet(ids[i]);
    }

    function _identityDown() internal returns (bytes memory orig) {
        orig = address(IDENTITY).code;
        vm.etch(address(IDENTITY), hex"60006000fd"); // revert(0, 0)
    }

    /// @dev A standalone venue whose FUND and OPS are sinks we control, on a token that can be told to fail.
    function _standalone() internal returns (OracleSwap v, MKToken t, MKSink f, MKSink o) {
        f = new MKSink();
        o = new MKSink();
        t = new MKToken(address(o), 1_000e6);
        v = new OracleSwap(address(f), FEED, address(t), address(o), MAX_PRICE_AGE, END, G_FEED);
        vm.deal(address(o), 100e8);
        vm.deal(address(f), 100e8);
        vm.startPrank(address(o));
        t.approve(address(v), 100e6);
        v.stock{value: 50e8}(100e6);
        t.transfer(address(f), 100e6);
        vm.stopPrank();
        vm.prank(address(f));
        t.approve(address(v), type(uint256).max);
        _mockFeed(5_000_000, vm.getBlockTimestamp());
    }

    function _sellOut(uint256 hbarIn, uint256 p) internal pure returns (uint256) {
        return hbarIn * p * (1e4 - 100) / (1e10 * 1e4);
    }

    function _buyOut(uint256 usdIn, uint256 p) internal pure returns (uint256) {
        return usdIn * 1e10 * (1e4 - 100) / (p * 1e4);
    }

    /// @dev Deploys a venue for the predicted fund address and then a fund with `c` (built by the caller on that
    ///      venue); expects `err` (0 = success).
    function _deployWith(uint256 venueEnd, uint256 warpBy, uint256 maxNotional, uint256 checkInterval, bytes4 err)
        internal
    {
        address predicted = vm.computeCreateAddress(address(this), vm.getNonce(address(this)) + 1);
        OracleSwap ven = new OracleSwap(predicted, FEED, address(tusd), OPS, MAX_PRICE_AGE, venueEnd, G_FEED);
        WarrantFund.Config memory c = _config(address(ven), address(tusd), venueEnd);
        (c.maxNotional, c.checkInterval) = (maxNotional, checkInterval);
        if (warpBy != 0) vm.warp(vm.getBlockTimestamp() + warpBy);
        if (err != bytes4(0)) {
            vm.expectRevert(err);
            new WarrantFundHarness(c);
        } else {
            assertEq(address(new WarrantFundHarness(c)), predicted, "the fund deploys at the venue's FUND");
        }
    }

    // ================================================================== the venue's constructor (spec §4.3 item 11)

    function test_MK_venue_constructor_refuses_each_zero_or_past_field() public {
        address f = makeAddr("f");
        address t = address(tusd);
        uint256 now_ = vm.getBlockTimestamp();
        bytes4 bad = OracleSwap.BadDeploy.selector;
        vm.expectRevert(bad);
        new OracleSwap(address(0), FEED, t, OPS, MAX_PRICE_AGE, END, G_FEED);
        vm.expectRevert(bad);
        new OracleSwap(f, address(0), t, OPS, MAX_PRICE_AGE, END, G_FEED);
        vm.expectRevert(bad);
        new OracleSwap(f, FEED, address(0), OPS, MAX_PRICE_AGE, END, G_FEED);
        vm.expectRevert(bad);
        new OracleSwap(f, FEED, t, address(0), MAX_PRICE_AGE, END, G_FEED);
        vm.expectRevert(bad);
        new OracleSwap(f, FEED, t, OPS, 0, END, G_FEED);
        vm.expectRevert(bad);
        new OracleSwap(f, FEED, t, OPS, MAX_PRICE_AGE, now_, G_FEED); // END_TIME == now: already ended
        vm.expectRevert(bad);
        new OracleSwap(f, FEED, t, OPS, MAX_PRICE_AGE, END, 0);
        // PC: the same fields, each non-zero and END one second ahead, deploy
        OracleSwap v = new OracleSwap(f, FEED, t, OPS, MAX_PRICE_AGE, now_ + 1, G_FEED);
        assertEq(v.END_TIME(), now_ + 1);
        assertEq(v.FUND(), f);
    }

    // ================================================================== the venue's fill guards (standalone venue)

    function test_MK_venue_unknown_side_reverts() public {
        (OracleSwap v,, MKSink f,) = _standalone();
        vm.prank(address(f));
        vm.expectRevert(OracleSwap.BadSide.selector);
        v.swap(2, 1e6, 0);
        vm.prank(address(f));
        vm.expectRevert(OracleSwap.BadSide.selector);
        v.swap(255, 1e6, 0);
        // PC: a BUY of the same size fills at the formula
        vm.prank(address(f));
        (uint256 out,,) = v.swap(BUY, 1e6, 0);
        assertEq(out, _buyOut(1e6, 5_000_000));
    }

    function test_MK_venue_sell_value_must_equal_amount() public {
        (OracleSwap v, MKToken t, MKSink f,) = _standalone();
        uint256 hInv = v.hbarInventory();
        vm.prank(address(f));
        vm.expectRevert(OracleSwap.BadValue.selector);
        v.swap{value: 1e8 - 1}(SELL, 1e8, 0); // fewer tinybars sent than counted
        vm.prank(address(f));
        vm.expectRevert(OracleSwap.BadValue.selector);
        v.swap{value: 1e8 + 1}(SELL, 1e8, 0);
        assertEq(v.hbarInventory(), hInv, "nothing counted");
        // PC: value == amountIn fills
        uint256 tf = t.balanceOf(address(f));
        vm.prank(address(f));
        (uint256 out,,) = v.swap{value: 1e8}(SELL, 1e8, 0);
        assertEq(out, _sellOut(1e8, 5_000_000));
        assertEq(t.balanceOf(address(f)), tf + out);
        assertEq(v.hbarInventory(), hInv + 1e8);
    }

    function test_MK_venue_buy_carries_no_value() public {
        (OracleSwap v,, MKSink f,) = _standalone();
        vm.prank(address(f));
        vm.expectRevert(OracleSwap.BadValue.selector);
        v.swap{value: 1}(BUY, 1e6, 0);
        // PC
        vm.prank(address(f));
        (uint256 out,,) = v.swap(BUY, 1e6, 0);
        assertEq(out, _buyOut(1e6, 5_000_000));
    }

    function test_MK_venue_sell_failed_token_transfer_reverts() public {
        (OracleSwap v, MKToken t, MKSink f,) = _standalone();
        uint256 tInv = v.tusdInventory();
        t.setFail(true);
        vm.prank(address(f));
        vm.expectRevert(OracleSwap.TransferFailed.selector);
        v.swap{value: 1e8}(SELL, 1e8, 0);
        assertEq(v.tusdInventory(), tInv);
        // PC: the token works again, the same sell fills and pays
        t.setFail(false);
        uint256 tf = t.balanceOf(address(f));
        vm.prank(address(f));
        (uint256 out,,) = v.swap{value: 1e8}(SELL, 1e8, 0);
        assertEq(t.balanceOf(address(f)), tf + out);
    }

    function test_MK_venue_buy_failed_token_pull_reverts() public {
        (OracleSwap v, MKToken t, MKSink f,) = _standalone();
        uint256 fh = address(f).balance;
        t.setFail(true);
        vm.prank(address(f));
        vm.expectRevert(OracleSwap.TransferFailed.selector);
        v.swap(BUY, 1e6, 0);
        assertEq(address(f).balance, fh, "no HBAR for an unpaid buy");
        // PC
        t.setFail(false);
        vm.prank(address(f));
        (uint256 out,,) = v.swap(BUY, 1e6, 0);
        assertEq(address(f).balance, fh + out);
    }

    function test_MK_venue_buy_rejected_hbar_reverts() public {
        (OracleSwap v, MKToken t, MKSink f,) = _standalone();
        uint256 tv = t.balanceOf(address(v));
        f.setAccept(false);
        vm.prank(address(f));
        vm.expectRevert(OracleSwap.TransferFailed.selector);
        v.swap(BUY, 1e6, 0);
        assertEq(t.balanceOf(address(v)), tv);
        // PC
        f.setAccept(true);
        uint256 fh = address(f).balance;
        vm.prank(address(f));
        (uint256 out,,) = v.swap(BUY, 1e6, 0);
        assertEq(address(f).balance, fh + out);
    }

    function test_MK_venue_stock_failed_pull_reverts_and_zero_skips_it() public {
        (OracleSwap v, MKToken t,, MKSink o) = _standalone();
        uint256 tInv = v.tusdInventory();
        vm.prank(address(o));
        t.approve(address(v), 10e6);
        t.setFail(true);
        vm.prank(address(o));
        vm.expectRevert(OracleSwap.TransferFailed.selector);
        v.stock(1e6);
        assertEq(v.tusdInventory(), tInv, "nothing counted for an unpaid stock");
        // PC: an HBAR-only stock never touches the (failing) token
        vm.prank(address(o));
        v.stock{value: 1e8}(0);
        assertEq(v.hbarInventory(), 51e8);
        // PC: the token works again, the tUSD stock counts
        t.setFail(false);
        vm.prank(address(o));
        v.stock(1e6);
        assertEq(v.tusdInventory(), tInv + 1e6);
    }

    function test_MK_venue_withdraw_failed_transfers_revert() public {
        (OracleSwap v, MKToken t,, MKSink o) = _standalone();
        vm.warp(END);
        t.setFail(true);
        vm.prank(address(o));
        vm.expectRevert(OracleSwap.TransferFailed.selector);
        v.withdraw();
        t.setFail(false);
        o.setAccept(false);
        vm.prank(address(o));
        vm.expectRevert(OracleSwap.TransferFailed.selector);
        v.withdraw();
        assertEq(address(v).balance, 50e8, "the HBAR stays when OPS refuses it");
        // PC: OPS accepts, everything leaves
        o.setAccept(true);
        uint256 oh = address(o).balance;
        uint256 ot = t.balanceOf(address(o));
        vm.prank(address(o));
        v.withdraw();
        assertEq(address(o).balance, oh + 50e8);
        assertEq(t.balanceOf(address(o)), ot + 100e6);
    }

    function test_MK_venue_withdraw_with_no_tusd_skips_the_token() public {
        MKSink f = new MKSink();
        MKSink o = new MKSink();
        MKToken t = new MKToken(address(o), 1e6);
        OracleSwap v = new OracleSwap(address(f), FEED, address(t), address(o), MAX_PRICE_AGE, END, G_FEED);
        vm.deal(address(o), 2e8);
        vm.prank(address(o));
        v.stock{value: 2e8}(0);
        vm.warp(END);
        t.setFail(true); // a token that cannot move anything: an empty tUSD balance never calls it
        uint256 oh = address(o).balance;
        vm.prank(address(o));
        v.withdraw();
        assertEq(address(o).balance, oh + 2e8, "the HBAR leaves");
        // PC (the guard holds): with a tUSD balance the failing token reverts the withdraw
        MKToken t2 = new MKToken(address(o), 1e6);
        OracleSwap v2 = new OracleSwap(address(f), FEED, address(t2), address(o), MAX_PRICE_AGE, END + 1, G_FEED);
        vm.prank(address(o));
        t2.transfer(address(v2), 1e6);
        vm.warp(END + 1);
        t2.setFail(true);
        vm.prank(address(o));
        vm.expectRevert(OracleSwap.TransferFailed.selector);
        v2.withdraw();
    }

    // ================================================================== the fund's constructor (spec §4.3 item 2)

    function test_MK_deploy_refuses_past_end_zero_notional_zero_interval() public {
        bytes4 bad = WarrantFund.BadDeploy.selector;
        uint256 now_ = vm.getBlockTimestamp();
        uint256 snap = vm.snapshotState();
        _deployWith(now_ + 10, 10, MAX_NOTIONAL, CHECK_INTERVAL, bad); // END_TIME == now at the fund's deploy
        vm.revertToState(snap);
        _deployWith(now_ + 10, 11, MAX_NOTIONAL, CHECK_INTERVAL, bad); // END_TIME passed
        vm.revertToState(snap);
        _deployWith(END, 0, 0, CHECK_INTERVAL, bad);
        _deployWith(END, 0, MAX_NOTIONAL, 0, bad);
        // PC: END one second ahead, a notional and an interval deploy
        _deployWith(now_ + 10, 9, 1, 1, bytes4(0));
    }

    /// @notice Item 2: no venue with another spread can pair. A stand-in that matches every other pairing getter but
    ///         reports 99 or 101 bps is refused `BadVenue`; PC: the same stand-in reporting 100 bps pairs.
    function test_MK_deploy_venue_with_another_spread_refused() public {
        uint256[3] memory spreads = [uint256(101), 99, 0];
        for (uint256 i; i < 3; ++i) {
            address predicted = vm.computeCreateAddress(address(this), vm.getNonce(address(this)) + 1);
            MKReentrantVenue bad =
                new MKReentrantVenue(predicted, FEED, address(tusd), OPS, MAX_PRICE_AGE, END, G_FEED, spreads[i]);
            WarrantFund.Config memory c = _config(address(bad), address(tusd), END);
            vm.expectRevert(WarrantFund.BadVenue.selector);
            new WarrantFundHarness(c);
        }
        // PC: differs only in spread
        address p2 = vm.computeCreateAddress(address(this), vm.getNonce(address(this)) + 1);
        MKReentrantVenue good = new MKReentrantVenue(p2, FEED, address(tusd), OPS, MAX_PRICE_AGE, END, G_FEED, 100);
        WarrantFundHarness f2 = new WarrantFundHarness(_config(address(good), address(tusd), END));
        assertEq(address(f2), p2, "the 100 bps stand-in pairs");
        assertEq(f2.VENUE(), address(good));
    }

    // ================================================================== the fund's lock and trade gates

    /// @notice A venue that re-enters an open entry of the fund during a trade meets the lock. PC: unarmed, the same
    ///         trade through the same venue completes.
    function test_MK_reentrant_call_into_the_fund_reverts_locked() public {
        address predicted = vm.computeCreateAddress(address(this), vm.getNonce(address(this)) + 1);
        MKReentrantVenue rv =
            new MKReentrantVenue(predicted, FEED, address(tusd), OPS, MAX_PRICE_AGE, END, G_FEED, 100);
        WarrantFundHarness f2 = new WarrantFundHarness(_config(address(rv), address(tusd), END));
        assertEq(address(f2), predicted);
        HederaWarrant w2 = f2.WARRANT();
        HederaWarrant.Policy memory p = _policy();
        (p.fund, p.venue) = (address(f2), address(rv));
        bytes32 rh = _rh(w2, ids[0], p, _salt(0));
        vm.prank(CURATOR[0]);
        VALIDATION.validationRequest(address(w2), ids[0], "warrantine:bind", rh);
        vm.prank(CURATOR[0]);
        w2.bind(ids[0], p, _salt(0));
        vm.prank(CURATOR[0]);
        f2.openBook(ids[0]);
        vm.startPrank(OPS);
        tusd.approve(address(f2), 10e6);
        f2.deposit(10e6);
        vm.stopPrank();
        f2.h_settleDeposits();
        f2.h_mint(ids[0], 10e6, 10e18);

        uint256 snap = vm.snapshotState();
        rv.arm(ids[0]);
        vm.prank(CURATOR[0]);
        vm.expectRevert(WarrantFund.Locked.selector);
        f2.trade(ids[0], BUY, 1e6, 0);
        vm.revertToState(snap);
        // PC
        vm.prank(CURATOR[0]);
        f2.trade(ids[0], BUY, 1e6, 0);
        assertEq(f2.book(ids[0]).tusd, 9e6, "the unarmed trade booked");
    }

    function test_MK_trade_side_out_of_range_reverts() public {
        _live();
        vm.prank(CURATOR[0]);
        vm.expectRevert(WarrantFund.BadSide.selector);
        fund.trade(ids[0], 2, 1e6, 0);
        assertEq(_book(0).tusd, 10e6);
        // PC: BUY fills
        assertGt(_trade(0, BUY, 1e6), 0);
        assertEq(_book(0).tusd, 9e6);
    }

    function test_MK_buy_beyond_the_book_reverts_holding() public {
        _live();
        vm.prank(CURATOR[0]);
        vm.expectRevert(WarrantFund.Holding.selector);
        fund.trade(ids[0], BUY, 10e6 + 1, 0);
        // PC: a buy within the book fills
        assertGt(_trade(0, BUY, 1e6), 0);
    }

    // ================================================================== quarantine

    function test_MK_quarantine_of_an_unbound_agent_reverts_not_bound() public {
        vm.expectRevert(HederaWarrant.NotBound.selector);
        hw.quarantine(ids[0]);
        // PC: bound, funded and late, the same call latches and records
        uint256 t0 = _live();
        vm.warp(t0 + HB + 1);
        hw.quarantine(ids[0]);
        assertTrue(_book(0).qBlock != 0);
        assertTrue(hw.responded(hw.terms(ids[0]).requestHash));
    }

    /// @notice A re-entrant quarantine from inside the terminal write sees `responded` already set and returns at once:
    ///         one write in all. PC: unarmed, the same quarantine calls the registry exactly once.
    function test_MK_reentrant_quarantine_from_the_record_writes_nothing_more() public {
        uint256 t0 = _live();
        vm.warp(t0 + HB + 1);
        uint256 snap = vm.snapshotState();
        vm.etch(address(VALIDATION), type(MKReEnterer).runtimeCode);
        MKReEnterer r = MKReEnterer(address(VALIDATION));
        r.arm(address(hw), ids[0]);
        hw.quarantine{gas: 15_000_000}(ids[0]);
        assertTrue(r.reentered(), "the callee re-entered");
        assertTrue(r.innerOk(), "the re-entrant quarantine returned early");
        assertEq(r.calls(), 1, "one write in all");
        assertTrue(hw.responded(hw.terms(ids[0]).requestHash));
        vm.revertToState(snap);
        vm.etch(address(VALIDATION), type(MKReEnterer).runtimeCode);
        r.arm(address(0), 0);
        hw.quarantine{gas: 15_000_000}(ids[0]);
        assertEq(r.calls(), 1);
        assertFalse(r.reentered());
    }

    /// @notice Below G_POST + C_FRAME at the gasleft() read the forwarded gas saturates at 0 (the G_REC floor then
    ///         applies), so a starved caller meets the gas guard, never an arithmetic panic. PC: 15M records.
    function test_MK_quarantine_low_gas_never_underflows() public {
        uint256 t0 = _live();
        vm.warp(t0 + HB + 1);
        bytes memory call_ = abi.encodeCall(HederaWarrant.quarantine, (ids[0]));
        uint256 guards;
        for (uint256 g = 30_000; g < 700_000; g += 1_000) {
            uint256 snap = vm.snapshotState();
            (bool ok, bytes memory ret) = address(hw).call{gas: g}(call_);
            vm.revertToState(snap);
            if (!ok && ret.length >= 4) {
                assertTrue(bytes4(ret) != PANIC, "no arithmetic panic at any gas");
                if (bytes4(ret) == WarrantCore.GasGuard.selector) ++guards;
            }
        }
        assertGt(guards, 0, "the sweep reached the gas guard");
        hw.quarantine{gas: 15_000_000}(ids[0]);
        assertTrue(hw.responded(hw.terms(ids[0]).requestHash));
    }

    // ================================================================== the depositor (spec §4.3 item 13)

    function test_MK_deposit_only_ops() public {
        vm.prank(OPS);
        tusd.approve(address(fund), 5e6);
        address[2] memory who = [makeAddr("outsider"), CURATOR[0]];
        for (uint256 i; i < 2; ++i) {
            vm.prank(who[i]);
            vm.expectRevert(WarrantFund.NotOps.selector);
            fund.deposit(1e6);
        }
        assertEq(fund.pendingDeposit(), 0, "nobody but OPS queues OPS's tokens");
        // PC
        vm.prank(OPS);
        fund.deposit(1e6);
        assertEq(fund.pendingDeposit(), 1e6);
    }

    function test_MK_deposit_zero_reverts() public {
        vm.prank(OPS);
        tusd.approve(address(fund), 5e6);
        vm.prank(OPS);
        vm.expectRevert(WarrantFund.BadAmount.selector);
        fund.deposit(0);
        // PC
        vm.prank(OPS);
        fund.deposit(1);
        assertEq(fund.pendingDeposit(), 1);
    }

    /// @notice Only a BOUND book's unknown identity refuses a deposit: during an outage with no book bound the deposit
    ///         queues. PC: with book 0 bound, the same outage refuses it.
    function test_MK_deposit_skips_unbound_books_during_identity_outage() public {
        vm.prank(OPS);
        tusd.approve(address(fund), 5e6);
        uint256 snap = vm.snapshotState();
        _identityDown();
        vm.prank(OPS);
        fund.deposit(1e6);
        assertEq(fund.pendingDeposit(), 1e6);
        vm.revertToState(snap);
        _bindOpen(0);
        _identityDown();
        vm.prank(OPS);
        vm.expectRevert(WarrantFund.IdentityRead.selector);
        fund.deposit(1e6);
    }

    function test_MK_deposit_failed_token_pull_reverts() public {
        MKToken t = new MKToken(OPS, 1_000e6);
        address predicted = vm.computeCreateAddress(address(this), vm.getNonce(address(this)) + 1);
        OracleSwap v = new OracleSwap(predicted, FEED, address(t), OPS, MAX_PRICE_AGE, END, G_FEED);
        WarrantFundHarness f2 = new WarrantFundHarness(_config(address(v), address(t), END));
        assertEq(address(f2), predicted);
        vm.prank(OPS);
        t.approve(address(f2), 5e6);
        t.setFail(true);
        vm.prank(OPS);
        vm.expectRevert(WarrantFund.BadAmount.selector);
        f2.deposit(1e6);
        assertEq(f2.pendingDeposit(), 0);
        // PC
        t.setFail(false);
        vm.prank(OPS);
        f2.deposit(1e6);
        assertEq(f2.pendingDeposit(), 1e6);
        assertEq(t.balanceOf(address(f2)), 1e6);
    }

    function test_MK_requestExit_only_ops_and_well_formed() public {
        vm.prank(makeAddr("outsider"));
        vm.expectRevert(WarrantFund.NotOps.selector);
        fund.requestExit(1e18);
        vm.prank(OPS);
        vm.expectRevert(WarrantFund.BadAmount.selector);
        fund.requestExit(0);
        vm.prank(OPS);
        vm.expectRevert(WarrantFund.BadAmount.selector);
        fund.requestExit(1e18 + 1);
        assertEq(fund.pendingExitWad(), 0);
        // PC: the full exit and the smallest one queue
        vm.prank(OPS);
        fund.requestExit(1e18);
        assertEq(fund.pendingExitWad(), 1e18);
        vm.prank(OPS);
        fund.requestExit(1);
        assertEq(fund.pendingExitWad(), 1);
    }

    /// @notice Item 13: a new request replaces the pending one (a fraction of every book; never summed, never kept).
    ///         PC: the first request is queued as asked.
    function test_MK_requestExit_new_request_replaces_pending() public {
        vm.prank(OPS);
        fund.requestExit(5e17);
        assertEq(fund.pendingExitWad(), 5e17, "PC: the first request is queued");
        vm.prank(OPS);
        fund.requestExit(1e17);
        assertEq(fund.pendingExitWad(), 1e17, "the new request replaces the pending one");
    }

    // ================================================================== shares (harness; re-run on the real checkpoint at GF)

    /// @notice Only a book going from 0 shares to > 0 starts its heartbeat clock (item 14): a top-up of a late book
    ///         leaves it late. PC: the first funding of an empty book starts the clock at now.
    function test_MK_topup_mint_does_not_restart_the_heartbeat() public {
        uint256 t0 = _live();
        vm.warp(t0 + HB + 1);
        assertTrue(fund.isLate(ids[0]), "late before the top-up");
        _settle(1e6);
        fund.h_mint(ids[0], 1e6, 1e18);
        assertEq(_book(0).lastHeartbeat, t0, "a top-up does not raise lastHeartbeat");
        assertTrue(fund.isLate(ids[0]), "still late");
        // PC
        _bindOpen(1);
        _settle(1e6);
        fund.h_mint(ids[1], 1e6, 1e18);
        assertEq(fund.book(ids[1]).lastHeartbeat, vm.getBlockTimestamp());
    }

    function test_MK_zero_share_mint_does_not_start_the_heartbeat() public {
        _bindOpen(0);
        vm.warp(vm.getBlockTimestamp() + 1 hours);
        fund.h_mint(ids[0], 0, 0);
        assertEq(_book(0).lastHeartbeat, 0, "no shares, no clock");
        // PC
        vm.warp(vm.getBlockTimestamp() + 1 hours);
        _settle(1e6);
        fund.h_mint(ids[0], 1e6, 1e18);
        assertEq(_book(0).lastHeartbeat, vm.getBlockTimestamp());
    }

    function test_MK_burn_beyond_shares_reverts_and_zero_burn_is_a_noop() public {
        _live();
        uint256 s = _book(0).shares;
        vm.expectRevert(WarrantFund.BadAmount.selector);
        fund.h_burn(ids[0], s + 1);
        fund.h_burn(ids[1], 0); // an empty book: nothing to divide
        assertEq(fund.book(ids[1]).shares, 0);
        // PC: burning every share moves the holdings to idle
        uint256 idle = fund.idleTusd();
        fund.h_burn(ids[0], s);
        assertEq(_book(0).shares, 0);
        assertEq(fund.idleTusd(), idle + 10e6);
    }

    // ================================================================== LATE and the VOID latch

    /// @notice A VOID latched while the book holds no shares is never LATE (voidShares is the snapshot at voidAt), so
    ///         VOID alone never quarantines. PC: the same VOID on a funded book past its heartbeat quarantines.
    function test_MK_void_latched_at_zero_shares_is_never_late() public {
        uint256 snap = vm.snapshotState();
        _bindOpen(0);
        uint256 t0 = vm.getBlockTimestamp();
        vm.warp(t0 + HB + 1 hours);
        _reset(0);
        fund.latchVoid(ids[0]);
        assertTrue(_book(0).voidAt != 0);
        assertFalse(_book(0).voidShares, "no shares at voidAt");
        assertFalse(fund.isLate(ids[0]));
        vm.expectRevert(HederaWarrant.NotBreached.selector);
        hw.quarantine(ids[0]);
        vm.revertToState(snap);
        // PC
        t0 = _live();
        vm.warp(t0 + HB + 1 hours);
        _reset(0);
        fund.latchVoid(ids[0]);
        assertTrue(_book(0).voidShares);
        assertTrue(fund.isLate(ids[0]));
        hw.quarantine(ids[0]);
        assertTrue(_book(0).qBlock != 0);
    }

    /// @notice A book with shares but no bind has no heartbeat term and is never LATE (harness-only state: GF funds
    ///         only ACTIVE books). PC: the bound, funded book 0 past its heartbeat is LATE and latches.
    function test_MK_unbound_book_with_shares_is_never_late() public {
        _settle(1e6);
        fund.h_mint(ids[1], 1e6, 1e18);
        vm.warp(vm.getBlockTimestamp() + 1 days);
        assertFalse(fund.isLate(ids[1]));
        vm.expectRevert(WarrantFund.NotLate.selector);
        fund.latchMissedHeartbeat(ids[1]);
        // PC
        uint256 t0 = _live();
        vm.warp(t0 + HB + 1);
        assertTrue(fund.isLate(ids[0]));
        fund.latchMissedHeartbeat(ids[0]);
        assertTrue(_book(0).qBlock != 0);
    }

    /// @notice The price stored at voidAt is usable only if it was fresh then; a stale answer stores (0, 0). PC: a
    ///         fresh answer is stored as read.
    function test_MK_void_latch_with_a_stale_feed_stores_no_price() public {
        _live();
        uint256 snap = vm.snapshotState();
        uint256 now_ = vm.getBlockTimestamp();
        _mockFeed(5_000_000, now_ - MAX_PRICE_AGE - 1);
        _reset(0);
        fund.latchVoid(ids[0]);
        Book memory b = _book(0);
        assertTrue(b.voidAt != 0);
        assertEq(b.voidAnswer, 0, "stale: no answer");
        assertEq(b.voidUpdatedAt, 0);
        vm.revertToState(snap);
        _mockFeed(5_000_000, now_ - 60);
        _reset(0);
        fund.latchVoid(ids[0]);
        b = _book(0);
        assertEq(b.voidAnswer, 5_000_000);
        assertEq(b.voidUpdatedAt, now_ - 60);
    }

    // ================================================================== status (spec §4.3 item 10)

    /// @notice A VOID latch shows VOID even while Identity is down (the latch is read before the live identity).
    ///         PC: with Identity up, the same latched book shows the same VOID.
    function test_MK_status_void_latch_shows_during_identity_outage() public {
        _live();
        _reset(0);
        fund.latchVoid(ids[0]);
        (WarrantCore.Status s, uint8 r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.VOID));
        assertEq(r, WarrantCore.R_VOID_WALLET);
        _identityDown();
        (s, r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.VOID), "the latch, not the outage");
        assertEq(r, WarrantCore.R_VOID_WALLET);
    }

    /// @notice N_STALE consecutive stale checkpoints show STALE / STALE_PRICE. `staleRun` is written by GF's checkpoint;
    ///         here vm.store stands in for it. PC: one stale checkpoint is not enough (ACTIVE).
    function test_MK_status_stale_price_after_N_STALE_stale_checks() public {
        _live();
        // slot 2 packs lastCheck (uint64, offset 0) and staleRun (uint8, offset 8) (forge storage layout)
        vm.store(address(fund), bytes32(uint256(2)), bytes32(uint256(1) << 64));
        assertEq(fund.staleRun(), 1);
        assertEq(fund.lastCheck(), 0);
        (WarrantCore.Status s, uint8 r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE), "PC: one stale check");
        vm.store(address(fund), bytes32(uint256(2)), bytes32(uint256(2) << 64));
        assertEq(fund.staleRun(), 2);
        (s, r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.STALE));
        assertEq(r, R_STALE_PRICE);
    }

    /// @notice A failed owner read alone (the wallet read succeeds and matches) is an unknown identity: STALE /
    ///         IDENTITY_UNKNOWN, never ACTIVE. PC: with the owner read restored the same book is ACTIVE.
    function test_MK_status_owner_read_alone_failing_is_stale_identity_unknown() public {
        _live();
        vm.mockCallRevert(address(IDENTITY), abi.encodeCall(IIdentityRegistry.ownerOf, (ids[0])), "");
        (WarrantCore.Status s, uint8 r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.STALE), "an unread owner is not ACTIVE");
        assertEq(r, WarrantCore.R_IDENTITY_UNKNOWN);
        vm.clearMockedCalls();
        (s, r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE), "PC");
    }
}
