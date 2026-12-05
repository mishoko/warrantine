// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Vm} from "forge-std/Vm.sol";
import {ERC20} from "@openzeppelin/contracts/token/ERC20/ERC20.sol";
import {HederaBase, IFeed} from "../HederaBase.sol";
import {WarrantCore} from "../../../src/WarrantCore.sol";
import {WarrantFund} from "../../../src/hedera/WarrantFund.sol";
import {HederaWarrant} from "../../../src/hedera/HederaWarrant.sol";
import {Book} from "../../../src/hedera/IHedera.sol";
import {OracleSwap} from "../../../src/hedera/OracleSwap.sol";
import {TUSD} from "../../../src/hedera/TUSD.sol";
import {WarrantFundHarness} from "../WarrantFundHarness.sol";
import {IIdentityRegistry, IValidationRegistry} from "../../../src/interfaces/IERC8004.sol";

/// @dev Failure injection: burns every unit of gas it is given (etched over a third-party callee after bind).
contract GFBurner {
    fallback() external payable {
        assembly {
            invalid()
        }
    }
}

/// @dev Failure injection: an ERC-20 (6 dp) whose `transfer` returns false, moving nothing, while `fail` is set.
contract GFFalseToken is ERC20 {
    bool public fail;

    constructor(address to, uint256 supply) ERC20("gf", "GF") {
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
}

/// @dev An OPS stand-in that, when paid by withdrawExit, tries to run a checkpoint inside it (and records the result).
contract GFReenterOps {
    WarrantFund public f;
    bool public tried;
    bool public ran;

    function setFund(WarrantFund f_) external {
        f = f_;
    }

    function pull() external {
        f.withdrawExit();
    }

    receive() external payable {
        if (tried) return;
        tried = true;
        (ran,) = address(f).call(abi.encodeCall(WarrantFund.checkpoint, ()));
    }
}

/// @dev Failure injection: reverts every call.
contract GFReverter {
    fallback() external payable {
        revert("down");
    }
}

/// @dev A hostile Validation registry (etched over the real one after bind): on the checkpoint's record call it tries
///      every state-changing entry of the fund and the warrant, counts the ones that did NOT revert in a private slot,
///      then answers success. The fund lock must refuse every one (§4.3 GH1 item 8b, gh1 r4 h4-m1).
contract GFReenterValidation {
    bytes32 internal constant OK_SLOT = keccak256("gf.reenter.ok");
    bytes32 internal constant TRIED_SLOT = keccak256("gf.reenter.tried");
    bytes32 internal constant SEEN_SLOT = keccak256("gf.reenter.seen");
    WarrantFund internal immutable F;
    HederaWarrant internal immutable W;
    uint256 internal immutable ID;
    uint256 internal immutable ID0;

    constructor(WarrantFund f, HederaWarrant w, uint256 id, uint256 id0) {
        (F, W, ID, ID0) = (f, w, id, id0);
    }

    fallback() external payable {
        bytes32 b = TRIED_SLOT;
        assembly {
            sstore(b, add(sload(b), 1))
        }
        // set-first: while the registry is being written, the warrant already reads the request as answered
        if (msg.data.length >= 36) {
            (bool okR, bytes memory r) =
                address(W).staticcall(abi.encodeWithSignature("responded(bytes32)", bytes32(msg.data[4:36])));
            if (okR && r.length == 32 && abi.decode(r, (bool))) {
                bytes32 sn = SEEN_SLOT;
                assembly {
                    sstore(sn, 1)
                }
            }
        }
        // the open record for the book being recorded: set-first makes it a no-op (no second entry here)
        (bool s0,) = address(W).call(abi.encodeCall(HederaWarrant.recordQuarantine, (ID0)));
        s0;
        uint256 ok;
        // first the most expensive: an outsider's step(1) at a fake price of 1 (a DRAWDOWN on book 1 if it ran)
        (bool s,) = address(F).call(abi.encodeCall(WarrantFund.step, (1, 1)));
        if (s) ++ok;
        // and one that would latch nothing (a stale price): only the self-only clause refuses it
        (s,) = address(F).call(abi.encodeCall(WarrantFund.step, (1, 0)));
        if (s) ++ok;
        (s,) = address(F).call(abi.encodeCall(WarrantFund.latchVoid, (ID)));
        if (s) ++ok;
        (s,) = address(F).call(abi.encodeCall(WarrantFund.latchMissedHeartbeat, (ID)));
        if (s) ++ok;
        (s,) = address(F).call(abi.encodeCall(WarrantFund.checkpoint, ()));
        if (s) ++ok;
        (s,) = address(W).call(abi.encodeCall(HederaWarrant.quarantine, (ID)));
        if (s) ++ok;
        (s,) = address(F).call(abi.encodeCall(WarrantFund.withdrawExit, ()));
        if (s) ++ok;
        bytes32 a = OK_SLOT;
        assembly {
            sstore(a, add(sload(a), ok))
        }
    }
}

/// @notice The GF checkpoint cells (spec §2 steps 0-7; §4.3 checkpoint, setWeights, item 13 settlement, item 14 "GF"
///         list; §9.1 H1, H2, H3, H5/H6 checkpoint halves, H10 checkpoint half, H11, H12 checkpoint half, H13 capital and
///         recall half, H14, H16 exits and checkpoint, T-Q2) on the 296 fork with the real ERC-8004 registries and the
///         real Chainlink feed; price moves are served by a mock of the same feed (fresh at now). Every attack cell
///         asserts the attack fails and has a positive control. Expected values are computed here from the spec's
///         formulas (navPerShare = (tUSD·1e10 + HBAR·answer)·1e20 / shares), not read back from the fund.
contract HederaCheckpointTest is HederaBase {
    uint256 internal constant HB = 6 hours;
    bytes32 internal constant OK_SLOT = keccak256("gf.reenter.ok");
    bytes32 internal constant TRIED_SLOT = keccak256("gf.reenter.tried");
    bytes32 internal constant SEEN_SLOT = keccak256("gf.reenter.seen");
    bytes32 internal constant STEP_FAILED = keccak256("StepFailed(uint256,bytes)");
    bytes32 internal constant ALLOCATED = keccak256("Allocated(uint256,uint256,uint256,uint256)");
    bytes32 internal constant RECORDED = keccak256("Recorded(uint256,bytes32,bytes32)");
    bytes32 internal constant RECORD_PENDING = keccak256("RecordPending(uint256,bytes32)");
    uint256 internal constant HSS_RESCHEDULE = 1_507_879; // G0 live kick gas (audits/g0/hedera.json hss.fee_per_tick)
    uint8 internal constant R_DD = 12;
    uint8 internal constant R_MHB = 13;
    address internal STRANGER = makeAddr("gf-stranger");

    int256 internal P0;
    uint80 internal rid;

    function setUp() public override {
        super.setUp();
        (, P0,,,) = IFeed(FEED).latestRoundData();
        rid = 1_000;
        _serve(P0);
    }

    // ------------------------------------------------------------------ helpers

    function _serve(int256 a) internal {
        _mockFeed(a, vm.getBlockTimestamp());
    }

    function _serveStale(int256 a) internal {
        _mockFeed(a, vm.getBlockTimestamp() - MAX_PRICE_AGE - 1);
    }

    int256 internal lastA;
    uint256 internal lastT;

    function _mockFeed(int256 a, uint256 t) internal {
        ++rid;
        (lastA, lastT) = (a, t);
        vm.mockCall(FEED, abi.encodeWithSelector(IFeed.latestRoundData.selector), abi.encode(rid, a, t, t, rid));
    }

    /// revertToState restores EVM state (and this contract's rid/lastA/lastT) but not cheatcode mocks: drop every mock
    /// and re-serve the feed as it stood at the snapshot.
    function _restore(uint256 snap) internal {
        vm.revertToState(snap);
        vm.clearMockedCalls();
        vm.mockCall(
            FEED, abi.encodeWithSelector(IFeed.latestRoundData.selector), abi.encode(rid, lastA, lastT, lastT, rid)
        );
    }

    function _at(uint256 dt) internal {
        vm.warp(vm.getBlockTimestamp() + dt);
        vm.roll(vm.getBlockNumber() + 1);
    }

    function _pct(int256 bps) internal view returns (int256) {
        return P0 * (10_000 + bps) / 10_000;
    }

    function _nps(uint256 t, uint256 h, uint256 s, int256 a) internal pure returns (uint256) {
        return (t * 1e10 + h * uint256(a)) * 1e20 / s;
    }

    function _bnps(uint256 i, int256 a) internal view returns (uint256) {
        Book memory b = _book(i);
        return _nps(b.tusd, b.hbar, b.shares, a);
    }

    /// One unit of tUSD plus one tinybar (at a generous answer), per book share, in navPerShare units, plus one.
    function _dust(uint256 i) internal view returns (uint256) {
        return (1e10 + 2 * uint256(P0)) * 1e20 / _book(i).shares + 1;
    }

    function _exit(uint256 wad) internal {
        vm.prank(OPS);
        fund.requestExit(wad);
    }

    function _weights(uint16 a, uint16 b, uint16 c) internal {
        uint16[] memory w = new uint16[](3);
        (w[0], w[1], w[2]) = (a, b, c);
        vm.prank(ALLOCATOR);
        fund.setWeights(w);
    }

    /// Book i: bound, opened, funded with 10 tUSD at 1e18, then buys `buyUsd` of HBAR at P0.
    function _liveWithHbar(uint256 i, uint256 buyUsd) internal {
        _bindOpen(i);
        _fundBook(i, 10e6);
        if (buyUsd > 0) _trade(i, BUY, buyUsd);
    }

    function _count(Vm.Log[] memory l, bytes32 topic) internal pure returns (uint256 n) {
        for (uint256 k; k < l.length; ++k) {
            if (l[k].topics.length > 0 && l[k].topics[0] == topic) ++n;
        }
    }

    /// Book i misses its heartbeat; the other live books heartbeat on time (half-way, so a heartbeat never meets a
    /// late book: trade and heartbeat latch a late book first).
    function _late(uint256 i) internal {
        _at(HB / 2);
        for (uint256 k; k < 3; ++k) {
            if (k != i && _book(k).shares > 0) _heartbeat(k);
        }
        _at(HB / 2 + 1);
    }

    function _q(uint256 i) internal view returns (uint64, uint8) {
        Book memory b = _book(i);
        return (b.qBlock, b.qReason);
    }

    function _etch(address target, bytes memory code) internal returns (bytes memory old) {
        old = target.code;
        vm.etch(target, code);
    }

    // ================================================================== H1

    /// H1: a deposit or an exit never moves navPerShare or the peak; both settle only at a checkpoint.
    function test_H1_deposit_and_exit_do_not_move_nps_or_peak() public {
        _bindOpen(0);
        _fundBook(0, 5e6);
        assertEq(fund.mark(ids[0]).nps, 1e18, "a first mint at 1e18");
        assertEq(fund.mark(ids[0]).peak, 1e18, "the first mint is the peak's first input");
        _trade(0, BUY, 3e6);
        _at(31 minutes);
        _heartbeat(0);
        _serve(_pct(-500));
        uint256 want = _bnps(0, _pct(-500));
        fund.checkpoint();
        WarrantFund.Mark memory m1 = fund.mark(ids[0]);
        assertEq(m1.nps, want, "valued at the fresh price");
        assertEq(m1.peak, 1e18, "no new high");
        (uint64 q,) = _q(0);
        assertEq(q, 0, "a 5% loss is above the 8% floor");
        // a deposit, minted at this checkpoint's navPerShare
        _deposit(5e6);
        _weigh(0);
        Book memory b0 = _book(0);
        assertEq(b0.shares, _book(0).shares);
        fund.checkpoint();
        WarrantFund.Mark memory m2 = fund.mark(ids[0]);
        assertEq(m2.nps, m1.nps, "minted at the step-2 navPerShare");
        assertEq(m2.peak, 1e18, "a deposit never resets the peak");
        assertEq(_book(0).shares - b0.shares, uint256(5e6) * 1e30 / m1.nps, "shares round down");
        uint256 after1 = _bnps(0, _pct(-500));
        assertGe(after1, m1.nps, "a deposit never lowers navPerShare");
        assertLe(after1 - m1.nps, _dust(0), "and moves it by rounding dust only");
        // an exit
        _exit(5e17);
        fund.checkpoint();
        uint256 after2 = _bnps(0, _pct(-500));
        assertGe(after2, after1, "an exit never lowers navPerShare");
        assertLe(after2 - after1, _dust(0), "by at most one unit of each asset per share (the floors)");
        assertEq(fund.mark(ids[0]).peak, 1e18);
        (q,) = _q(0);
        assertEq(q, 0, "no flow latched DRAWDOWN");
    }

    function test_H1_flows_settle_only_at_a_checkpoint() public {
        _bindOpen(0);
        _fundBook(0, 5e6);
        Book memory b0 = _book(0);
        WarrantFund.Mark memory m0 = fund.mark(ids[0]);
        _deposit(5e6);
        _exit(5e17);
        Book memory b1 = _book(0);
        WarrantFund.Mark memory m1 = fund.mark(ids[0]);
        assertEq(keccak256(abi.encode(b0)), keccak256(abi.encode(b1)), "the book is untouched until a checkpoint");
        assertEq(keccak256(abi.encode(m0)), keccak256(abi.encode(m1)));
        assertEq(fund.pendingDeposit(), 5e6);
        assertEq(fund.pendingExitWad(), 5e17);
        // PC: the checkpoint settles both
        fund.checkpoint();
        assertEq(fund.pendingDeposit(), 0);
        assertEq(fund.pendingExitWad(), 0);
        assertLt(_book(0).shares, b0.shares * 2);
    }

    /// H1 (stale-price allocation): a stale checkpoint mints nothing and leaves the peak.
    function test_H1_stale_checkpoint_mints_nothing_and_leaves_the_peak() public {
        _bindOpen(0);
        _fundBook(0, 5e6); // room under the cap for the deposit
        _deposit(5e6);
        _weigh(0);
        _at(10 minutes);
        _heartbeat(0);
        _serveStale(_pct(3000));
        uint256 s0 = _book(0).shares;
        vm.recordLogs();
        fund.checkpoint();
        assertEq(_count(vm.getRecordedLogs(), ALLOCATED), 0, "no mint at a stale price");
        assertEq(_book(0).shares, s0);
        assertEq(fund.idleTusd(), 5e6, "the deposit waits in idle");
        assertEq(fund.mark(ids[0]).peak, 1e18, "the peak moves only at a fresh price");
        // PC: the next fresh checkpoint mints
        _serve(P0);
        fund.checkpoint();
        assertEq(fund.idleTusd(), 0);
        assertGt(_book(0).shares, s0);
    }

    /// PC (H1): a real loss latches DRAWDOWN at a fresh checkpoint; the peak came from the first mint.
    function test_PC_H1_a_real_loss_latches() public {
        _liveWithHbar(0, 5e6);
        _at(10 minutes);
        _heartbeat(0);
        _serve(_pct(-2000));
        uint256 want = _bnps(0, _pct(-2000));
        assertLt(want * 1e4, 1e18 * uint256(1e4 - 800), "fixture: below the 8% floor");
        fund.checkpoint();
        (uint64 q, uint8 r) = _q(0);
        assertEq(q, vm.getBlockNumber(), "DRAWDOWN latched");
        assertEq(r, R_DD);
        (WarrantCore.Status s, uint8 sr) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED));
        assertEq(sr, R_DD);
        assertEq(_book(0).shares, 0, "recalled in kind");
        assertTrue(hw.responded(hw.terms(ids[0]).requestHash), "recorded");
    }

    // ================================================================== H2

    function test_H2_setWeights_refuses_a_non_active_agent_and_bad_shapes() public {
        _liveWithHbar(0, 0);
        _bindOpen(1);
        // book 2 unbound
        uint16[] memory w = new uint16[](3);
        w[2] = 1;
        vm.prank(ALLOCATOR);
        vm.expectRevert(WarrantFund.NotActive.selector);
        fund.setWeights(w);
        // not the allocator
        vm.prank(STRANGER);
        vm.expectRevert(WarrantFund.NotAllocator.selector);
        fund.setWeights(new uint16[](3));
        // bad shapes
        vm.startPrank(ALLOCATOR);
        vm.expectRevert(WarrantFund.BadWeights.selector);
        fund.setWeights(new uint16[](2));
        vm.expectRevert(WarrantFund.BadWeights.selector);
        fund.setWeights(new uint16[](4));
        uint16[] memory big = new uint16[](3);
        (big[0], big[1]) = (5_000, 5_001);
        vm.expectRevert(WarrantFund.BadWeights.selector);
        fund.setWeights(big);
        vm.stopPrank();
        // book 1 VOID (live)
        vm.prank(CURATOR[1]);
        IDENTITY.unsetAgentWallet(ids[1]);
        w = new uint16[](3);
        w[1] = 1;
        vm.prank(ALLOCATOR);
        vm.expectRevert(WarrantFund.NotActive.selector);
        fund.setWeights(w);
        // book 0 latched
        _at(HB + 1);
        fund.latchMissedHeartbeat(ids[0]);
        w = new uint16[](3);
        w[0] = 1;
        vm.prank(ALLOCATOR);
        vm.expectRevert(WarrantFund.NotActive.selector);
        fund.setWeights(w);
        // PC: all-zero weights and a valid vector are accepted
        vm.prank(ALLOCATOR);
        fund.setWeights(new uint16[](3));
        assertEq(fund.weights(0), 0);
    }

    function test_H2_setWeights_refuses_during_an_identity_outage_or_stale_status() public {
        _bindOpen(0);
        uint16[] memory w = new uint16[](3);
        w[0] = 10_000;
        vm.mockCallRevert(address(IDENTITY), abi.encodeWithSelector(IIdentityRegistry.ownerOf.selector), "");
        vm.prank(ALLOCATOR);
        vm.expectRevert(WarrantFund.NotActive.selector);
        fund.setWeights(w);
        vm.clearMockedCalls();
        _serve(P0);
        // STALE: no checkpoint within 2 CHECK_INTERVAL of bind
        _at(2 * CHECK_INTERVAL + 1);
        vm.prank(ALLOCATOR);
        vm.expectRevert(WarrantFund.NotActive.selector);
        fund.setWeights(w);
        // PC: a checkpoint makes it ACTIVE again
        _serve(P0);
        fund.checkpoint();
        vm.prank(ALLOCATOR);
        fund.setWeights(w);
        assertEq(fund.weights(0), 10_000);
    }

    /// H2: weights set while ACTIVE; the book leaves ACTIVE; the checkpoint skips it.
    function test_H2_checkpoint_skips_a_book_that_left_active() public {
        _bindOpen(0);
        _bindOpen(1);
        _weights(5_000, 5_000, 0);
        vm.prank(CURATOR[1]);
        IDENTITY.unsetAgentWallet(ids[1]);
        _deposit(10e6);
        vm.recordLogs();
        fund.checkpoint();
        assertEq(_count(vm.getRecordedLogs(), ALLOCATED), 1, "one allocation");
        assertEq(_book(0).tusd, 5e6, "the ACTIVE book got its share");
        assertEq(_book(1).shares, 0, "the VOID book got nothing");
        assertEq(fund.idleTusd(), 5e6, "its share stays idle");
    }

    /// H2 + PC: an ACTIVE agent is funded up to its cumulative cap, never past it.
    function test_PC_H2_an_active_agent_is_funded_up_to_the_cap() public {
        _bindOpen(0);
        _deposit(25e6);
        _weigh(0);
        fund.checkpoint();
        assertEq(_book(0).tusd, CAP, "funded to the cap");
        assertEq(fund.mark(ids[0]).allocated, CAP);
        assertEq(fund.idleTusd(), 15e6);
        _at(5 minutes);
        _serve(P0);
        _heartbeat(0);
        fund.checkpoint();
        assertEq(_book(0).tusd, CAP, "never past the cap");
        assertEq(fund.idleTusd(), 15e6);
    }

    // ================================================================== H3

    /// H3: setWeights writes only the weights (and the lock), never a book, a mark, a latch, an exit or the warrant.
    function test_H3_setWeights_writes_only_the_weights() public {
        _liveWithHbar(0, 0);
        _bindOpen(1);
        vm.record();
        _weights(4_000, 6_000, 0);
        (, bytes32[] memory fw) = vm.accesses(address(fund));
        (, bytes32[] memory ww) = vm.accesses(address(hw));
        assertEq(ww.length, 0, "the warrant is never written");
        // distinct slots written: the lock and the packed weights
        uint256 distinct;
        for (uint256 a; a < fw.length; ++a) {
            bool seen;
            for (uint256 b; b < a; ++b) {
                if (fw[b] == fw[a]) seen = true;
            }
            if (!seen) ++distinct;
        }
        assertEq(distinct, 2, "only the lock and the weights");
        assertEq(fund.weights(0), 4_000);
        assertEq(fund.weights(1), 6_000);
    }

    function test_PC_H3_weights_change_the_next_allocation() public {
        _bindOpen(0);
        _bindOpen(1);
        _deposit(10e6);
        uint256 snap = vm.snapshotState();
        _weights(10_000, 0, 0);
        vm.recordLogs();
        fund.checkpoint();
        assertEq(_count(vm.getRecordedLogs(), ALLOCATED), 1, "a zero weight allocates nothing");
        assertEq(fund.mark(ids[1]).nps, 0, "and never minted");
        assertEq(_book(0).tusd, 10e6);
        assertEq(_book(1).tusd, 0);
        _restore(snap);
        _weights(2_500, 7_500, 0);
        fund.checkpoint();
        assertEq(_book(0).tusd, 2_500_000);
        assertEq(_book(1).tusd, 7_500_000);
    }

    // ================================================================== H5, H6 (checkpoint halves)

    /// H5: a stale, zero or negative answer, or a reverting feed: the check records stale (never healthy), latches no
    /// DRAWDOWN and mints nothing; two in a row show STALE/R_STALE_PRICE.
    function test_H5_the_check_records_stale() public {
        for (uint256 k; k < 4; ++k) {
            uint256 snap = vm.snapshotState();
            _liveWithHbar(0, 5e6);
            _deposit(5e6);
            for (uint256 n = 1; n <= 2; ++n) {
                _at(10 minutes);
                _heartbeat(0);
                if (k == 0) _serveStale(_pct(-3000));
                if (k == 1) _serve(0);
                if (k == 2) _serve(-1);
                if (k == 3) vm.mockCallRevert(FEED, abi.encodeWithSelector(IFeed.latestRoundData.selector), "down");
                vm.recordLogs();
                fund.checkpoint();
                Vm.Log[] memory l = vm.getRecordedLogs();
                assertEq(_count(l, ALLOCATED), 0, "no mint");
                assertEq(fund.staleRun(), n, "a stale observation");
                (uint64 q,) = _q(0);
                assertEq(q, 0, "no DRAWDOWN from a stale price");
            }
            (WarrantCore.Status s, uint8 r) = _status(0);
            assertEq(uint8(s), uint8(WarrantCore.Status.STALE), "STALE, never healthy");
            assertEq(r, hw.R_STALE_PRICE());
            _restore(snap);
        }
    }

    function test_PC_H5_a_fresh_answer_values_the_book() public {
        _liveWithHbar(0, 5e6);
        _at(10 minutes);
        _heartbeat(0);
        _serve(_pct(200));
        uint256 want = _bnps(0, _pct(200));
        fund.checkpoint();
        assertEq(fund.staleRun(), 0);
        assertEq(fund.mark(ids[0]).nps, want);
        (WarrantCore.Status s,) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE));
    }

    /// H6: a stale feed hides no drawdown: while stale, STALE (never ACTIVE) and no latch; PC: the first fresh price
    /// latches the drawdown.
    function test_H6_a_stale_feed_hides_no_drawdown() public {
        _liveWithHbar(0, 5e6);
        for (uint256 n; n < 2; ++n) {
            _at(10 minutes);
            _heartbeat(0);
            _serveStale(_pct(-2000));
            fund.checkpoint();
        }
        (uint64 q,) = _q(0);
        assertEq(q, 0);
        (WarrantCore.Status s,) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.STALE), "STALE, never shown healthy");
        // PC
        _serve(_pct(-2000));
        fund.checkpoint();
        uint8 r;
        (q, r) = _q(0);
        assertEq(r, R_DD, "a fresh price latches the drawdown");
    }

    function test_PC_H6_a_fresh_price_latches_the_drawdown() public {
        test_PC_H1_a_real_loss_latches();
    }

    // ================================================================== X-m2 (G4 D9)

    /// One fresh round at `a` (a new round id), an outsider's checkpoint, then a replay of the same round and a second
    /// checkpoint; book 0 heartbeats in between, so only the price can latch.
    function _freshRoundTwice(int256 a) internal {
        _at(10 minutes);
        _heartbeat(0);
        _serve(a);
        vm.prank(STRANGER);
        fund.checkpoint();
        _at(1 minutes);
        vm.prank(STRANGER);
        fund.checkpoint();
        assertEq(fund.staleRun(), 0, "the replayed checkpoint read a fresh price (r1-m5)");
    }

    /// X-m2: anyone can sample the peak finely. A replay of fresh rounds, a small rise then a fall, with a checkpoint
    /// after each (and each round checkpointed twice), takes no latch while the fall from the peak stays smaller than
    /// maxDrawdownBps: the extra checkpoints raise the peak only to a real fresh value, and they add no latch.
    function test_Xm2_fresh_rounds_with_a_checkpoint_after_each_take_no_latch_above_the_floor() public {
        _liveWithHbar(0, 5e6);
        uint256 dd = hw.terms(ids[0]).maxDrawdownBps;
        int16[9] memory path = [int16(300), 600, 900, 600, 300, 0, -300, -500, -600];
        for (uint256 k; k < path.length; ++k) {
            int256 a = _pct(path[k]);
            uint256 peak0 = fund.mark(ids[0]).peak;
            uint256 want = _bnps(0, a);
            assertGe(want * 1e4, peak0 * (1e4 - dd), "fixture: each fall stays above the floor");
            _freshRoundTwice(a);
            (uint64 q,) = _q(0);
            assertEq(q, 0, "no latch for a fall smaller than maxDrawdownBps");
            assertEq(fund.mark(ids[0]).nps, want, "valued at the fresh round");
            assertEq(fund.mark(ids[0]).peak, want > peak0 ? want : peak0, "the peak moves only to a fresh value");
        }
        // the whole walk reached the fixture's depth: the last fall from the finely sampled peak is past half the floor
        uint256 peak = fund.mark(ids[0]).peak;
        assertLt(fund.mark(ids[0]).nps * 1e4, peak * (1e4 - dd / 2), "fixture: a real fall from the peak");
        (WarrantCore.Status st,) = _status(0);
        assertEq(uint8(st), uint8(WarrantCore.Status.ACTIVE));
    }

    /// PC (X-m2): the same walk, then one fresh round past the floor: the outsider's checkpoint latches DRAWDOWN.
    function test_PC_Xm2_a_fall_past_the_floor_latches_drawdown() public {
        _liveWithHbar(0, 5e6);
        uint256 dd = hw.terms(ids[0]).maxDrawdownBps;
        int16[4] memory path = [int16(300), 600, 900, 0];
        for (uint256 k; k < path.length; ++k) {
            _freshRoundTwice(_pct(path[k]));
        }
        (uint64 q,) = _q(0);
        assertEq(q, 0);
        int256 a = _pct(-1000);
        assertLt(_bnps(0, a) * 1e4, uint256(fund.mark(ids[0]).peak) * (1e4 - dd), "fixture: past the floor");
        _at(10 minutes);
        _heartbeat(0);
        _serve(a);
        vm.prank(STRANGER);
        fund.checkpoint();
        uint8 r;
        (q, r) = _q(0);
        assertEq(q, vm.getBlockNumber(), "DRAWDOWN latched");
        assertEq(r, R_DD);
    }

    // ================================================================== H10 (checkpoint half)

    /// H10: every re-entrant call from a hostile Validation registry during the checkpoint's record call reverts
    /// (the fund lock is held for the whole run; step(i) is the checkpoint's own self-call only).
    function test_H10_reentrant_calls_during_a_checkpoint_revert() public {
        _liveWithHbar(0, 0);
        _liveWithHbar(1, 5e6);
        _late(0);
        GFReenterValidation m = new GFReenterValidation(WarrantFund(payable(address(fund))), hw, ids[1], ids[0]);
        _etch(address(VALIDATION), address(m).code);
        Book memory b1 = _book(1);
        _serve(P0);
        fund.checkpoint();
        assertEq(uint256(vm.load(address(VALIDATION), TRIED_SLOT)), 1, "the record call reached the mock exactly once");
        assertEq(uint256(vm.load(address(VALIDATION), OK_SLOT)), 0, "every re-entrant call reverted");
        assertEq(uint256(vm.load(address(VALIDATION), SEEN_SLOT)), 1, "responded is set before the registry call");
        Book memory b1b = _book(1);
        assertEq(b1b.qBlock, 0, "book 1 not latched by a fake-price step");
        assertEq(b1b.voidAt, b1.voidAt);
        (uint64 q, uint8 r) = _q(0);
        assertTrue(q != 0 && r == R_MHB, "PC: book 0 latched by the checkpoint");
    }

    /// H10 with a record cap large enough that the re-entrant registry could run a whole step(i) at a fake price: the
    /// self-only clause, not the cap, refuses it.
    function test_H10_reentrant_calls_with_a_large_record_cap_revert() public {
        _redeployWith(C_STEP, G_ID, 3_000_000);
        test_H10_reentrant_calls_during_a_checkpoint_revert();
    }

    /// An outsider's step(i) reverts, inside or outside a checkpoint; PC: the checkpoint's own step runs.
    function test_GF_step_is_the_checkpoints_own_self_call() public {
        _liveWithHbar(0, 0);
        vm.prank(STRANGER);
        vm.expectRevert(WarrantFund.Locked.selector);
        fund.step(0, uint256(P0));
        vm.prank(address(fund));
        vm.expectRevert(WarrantFund.Locked.selector);
        fund.step(0, uint256(P0)); // the fund itself, but no checkpoint running
        vm.recordLogs();
        fund.checkpoint();
        assertEq(_count(vm.getRecordedLogs(), keccak256("Checked(uint256,bool,uint256,uint256,uint8)")), 1, "PC");
    }

    function test_PC_H10_a_normal_checkpoint_passes() public {
        _liveWithHbar(0, 5e6);
        _liveWithHbar(1, 0);
        vm.recordLogs();
        fund.checkpoint();
        Vm.Log[] memory l = vm.getRecordedLogs();
        assertEq(_count(l, STEP_FAILED), 0);
        assertEq(_count(l, keccak256("Checked(uint256,bool,uint256,uint256,uint8)")), 2, "the unbound slot is skipped");
        assertEq(_count(l, keccak256("ExitSettled(uint256,uint256[3],uint256,uint256)")), 0, "no exit, no settlement");
    }

    // ================================================================== H11

    /// H11: a reverting feed, a burning Identity and a burning Validation registry, an unbound slot and a 0-share book
    /// block neither the exits nor the checkpoint.
    function test_H11_exits_settle_while_every_per_book_step_fails() public {
        _liveWithHbar(0, 5e6);
        _bindOpen(1); // bound, 0 shares; book 2 unbound
        _late(0);
        _exit(5e17);
        Book memory b0 = _book(0);
        _etch(address(IDENTITY), address(new GFBurner()).code);
        _etch(address(VALIDATION), address(new GFBurner()).code);
        vm.mockCallRevert(FEED, abi.encodeWithSelector(IFeed.latestRoundData.selector), "down");
        fund.checkpoint();
        assertEq(fund.pendingExitWad(), 0, "the exit settled");
        assertEq(_book(0).shares, 0, "latched (MISSED_HEARTBEAT on the snapshot) and recalled");
        (uint64 q, uint8 r) = _q(0);
        assertTrue(q != 0 && r == R_MHB, "the latch persists without a record");
        assertEq(fund.exitTusd(), b0.tusd / 2);
        assertEq(fund.exitHbar(), b0.hbar / 2);
        assertEq(fund.lastCheck(), vm.getBlockTimestamp(), "the checkpoint completed");
    }

    function test_PC_H11_a_normal_check_quarantines_and_recalls() public {
        _liveWithHbar(0, 5e6);
        _late(0);
        _serve(P0);
        Book memory b0 = _book(0);
        uint256 idleH = fund.idleHbar();
        vm.recordLogs();
        fund.checkpoint();
        assertEq(_count(vm.getRecordedLogs(), RECORDED), 1, "recorded");
        (uint64 q, uint8 r) = _q(0);
        assertTrue(q != 0 && r == R_MHB);
        assertEq(_book(0).shares, 0);
        assertEq(fund.idleHbar(), idleH + b0.hbar, "recalled in kind");
        (,, uint8 resp,,,) = VALIDATION.getValidationStatus(hw.terms(ids[0]).requestHash);
        assertEq(resp, 0);
    }

    // ================================================================== H12 (checkpoint half)

    function test_H12_checkpoint_takes_no_latch_at_or_after_end() public {
        _liveWithHbar(0, 5e6);
        vm.warp(END);
        vm.roll(vm.getBlockNumber() + 1);
        _serve(_pct(-3000)); // late AND fallen
        fund.checkpoint();
        (uint64 q,) = _q(0);
        assertEq(q, 0, "no latch at END");
        (WarrantCore.Status s, uint8 r) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.LAPSED));
        assertEq(r, hw.R_ENDED());
    }

    /// A VOID latched late just before END stays LATE (frozen), but a checkpoint at END latches nothing on it (§9.2:
    /// no new latch at or after END). PC: the same book at END - 1 is latched by a checkpoint.
    function test_H12_checkpoint_takes_no_latch_after_end_on_a_late_void() public {
        _liveWithHbar(0, 0);
        vm.warp(END - 1);
        vm.roll(vm.getBlockNumber() + 1);
        vm.prank(CURATOR[0]);
        IDENTITY.unsetAgentWallet(ids[0]);
        fund.latchVoid(ids[0]);
        assertTrue(_book(0).voidAt != 0 && _book(0).qBlock == 0, "fixture: VOID, not latched");
        assertTrue(fund.isLate(ids[0]), "fixture: a late VOID");
        uint256 snap = vm.snapshotState();
        vm.warp(END);
        vm.roll(vm.getBlockNumber() + 1);
        fund.checkpoint();
        assertEq(_book(0).qBlock, 0, "no latch at END");
        _restore(snap);
        fund.checkpoint();
        assertEq(_book(0).qReason, R_MHB, "PC: before END the checkpoint latches it");
    }

    function test_H12_checkpoint_never_latches_a_zero_share_book() public {
        _bindOpen(0);
        _at(HB + 1);
        _serve(P0);
        fund.checkpoint();
        (uint64 q,) = _q(0);
        assertEq(q, 0, "an idle book is never late");
    }

    function test_H12_checkpoint_book_funded_late_is_not_late_until_it_is() public {
        _bindOpen(0);
        _at(HB + 1);
        _serve(P0);
        fund.checkpoint(); // the clock ran: without one for 2 x CHECK_INTERVAL the status is STALE and refuses weights
        _fundBook(0, 10e6); // the mint starts the heartbeat clock now
        uint256 t1 = vm.getBlockTimestamp();
        vm.warp(t1 + HB);
        _serve(P0);
        fund.checkpoint();
        (uint64 q,) = _q(0);
        assertEq(q, 0, "not late at exactly HEARTBEAT after funding");
        // PC
        vm.warp(t1 + HB + 1);
        vm.roll(vm.getBlockNumber() + 1);
        _serve(P0);
        fund.checkpoint();
        uint8 r;
        (q, r) = _q(0);
        assertEq(r, R_MHB, "late once it is");
    }

    function test_PC_H12_checkpoint_latches_a_live_late_book() public {
        test_PC_H11_a_normal_check_quarantines_and_recalls();
    }

    // ================================================================== H13 (capital and recall half)

    /// H13: a latched book whose record fails is still recalled and receives no capital (the latch alone decides).
    function test_H13_latched_book_with_a_pending_record_is_recalled_and_gets_no_capital() public {
        _bindOpen(0);
        _fundBook(0, 5e6); // room under the cap: the refusal is the latch's, not the cap's
        _bindOpen(1);
        _weights(5_000, 5_000, 0);
        _late(0);
        _etch(address(VALIDATION), address(new GFBurner()).code);
        _deposit(10e6);
        _serve(P0);
        vm.recordLogs();
        fund.checkpoint();
        Vm.Log[] memory l = vm.getRecordedLogs();
        assertEq(_count(l, RECORD_PENDING), 1, "fixture: the record is pending");
        assertFalse(hw.responded(hw.terms(ids[0]).requestHash));
        assertEq(_book(0).shares, 0, "recalled on the latch alone");
        assertEq(_book(0).tusd, 0, "and no capital");
        // step 6's base is idle after steps 0 AND 5: the deposit plus book 0's recalled 5 tUSD
        assertEq(_book(1).tusd, 7.5e6, "PC: the ACTIVE book got half of (deposit + recall)");
        assertEq(fund.idleTusd(), 7.5e6, "book 0's half stays idle");
        // the next checkpoint retries the record (still pending), and still funds nobody new
        _at(5 minutes);
        _serve(P0);
        vm.recordLogs();
        fund.checkpoint();
        assertEq(_count(vm.getRecordedLogs(), RECORD_PENDING), 1, "retried every checkpoint");
    }

    function test_PC_H13_a_normal_quarantine_recalls() public {
        test_PC_H11_a_normal_check_quarantines_and_recalls();
    }

    // ================================================================== H14

    /// H14: a VOID in the very checkpoint where the floor is crossed: DRAWDOWN still latches (valued at voidAt).
    function test_H14_void_in_the_crossing_checkpoint_still_latches_drawdown() public {
        _liveWithHbar(0, 5e6);
        _at(10 minutes);
        _heartbeat(0);
        vm.prank(CURATOR[0]);
        IDENTITY.unsetAgentWallet(ids[0]);
        _serve(_pct(-2000));
        fund.checkpoint();
        Book memory b = _book(0);
        assertTrue(b.voidAt != 0, "VOID latched");
        assertEq(b.qReason, R_DD, "DRAWDOWN still latches");
        assertEq(b.shares, 0, "recalled");
    }

    /// H14: a full exit in the very checkpoint where the floor is crossed: DRAWDOWN still latches on the snapshot.
    function test_H14_full_exit_in_the_crossing_checkpoint_still_latches() public {
        _liveWithHbar(0, 5e6);
        _at(10 minutes);
        _heartbeat(0);
        _exit(1e18);
        _serve(_pct(-2000));
        fund.checkpoint();
        assertEq(_book(0).shares, 0, "fixture: the exit emptied the book");
        (, uint8 r) = _q(0);
        assertEq(r, R_DD, "latched on the snapshot");
    }

    /// H14: a VOID after a missed heartbeat latches MISSED_HEARTBEAT, judged on the step-0 snapshot shares even when
    /// the same checkpoint's exit empties the book first (gh1 r3 h3-M1: step(i) passes the snapshot to _latchVoid).
    function test_H14_void_after_a_missed_heartbeat_latches_on_the_snapshot() public {
        for (uint256 withExit; withExit < 2; ++withExit) {
            uint256 snap = vm.snapshotState();
            _liveWithHbar(0, 0);
            _at(HB + 1);
            vm.prank(CURATOR[0]);
            IDENTITY.unsetAgentWallet(ids[0]);
            if (withExit == 1) _exit(1e18);
            _serve(P0);
            fund.checkpoint();
            Book memory b = _book(0);
            assertTrue(b.voidAt != 0);
            assertTrue(b.voidShares, "voidShares from the snapshot");
            assertEq(b.qReason, R_MHB, "the missed heartbeat latches");
            _restore(snap);
        }
    }

    /// H14: a stale VOID, its recall, then a fresh fall: valued once at the first fresh checkpoint, it latches.
    function test_H14_stale_void_then_recall_then_fresh_fall_latches() public {
        _liveWithHbar(0, 5e6);
        _at(10 minutes);
        _heartbeat(0);
        vm.prank(CURATOR[0]);
        IDENTITY.unsetAgentWallet(ids[0]);
        _serveStale(P0);
        fund.checkpoint();
        Book memory b = _book(0);
        assertTrue(b.voidAt != 0 && b.voidUpdatedAt == 0, "VOID at a stale price");
        assertEq(b.shares, 0, "recalled");
        assertTrue(fund.mark(ids[0]).pending, "its snapshot is a pending observation");
        assertEq(b.qBlock, 0);
        _at(10 minutes);
        _serve(_pct(-2000));
        fund.checkpoint();
        assertEq(_book(0).qReason, R_DD, "the fall after the VOID latches");
        assertFalse(fund.mark(ids[0]).pending);
    }

    /// H14: a re-funded empty book mints at its last navPerShare (not 1e18).
    function test_H14_a_refunded_empty_book_mints_at_its_last_nps() public {
        _bindOpen(0);
        _fundBook(0, 5e6); // below the cumulative cap, so a re-fund has room
        _trade(0, BUY, 4e6);
        _at(10 minutes);
        _heartbeat(0);
        _serve(_pct(-500));
        _exit(1e18);
        _deposit(4e6);
        uint256 want = _bnps(0, _pct(-500));
        vm.recordLogs();
        fund.checkpoint();
        assertEq(fund.mark(ids[0]).nps, want);
        assertTrue(want < 1e18);
        assertEq(_book(0).shares, uint256(4e6) * 1e30 / want, "minted at the last navPerShare");
        assertEq(_book(0).tusd, 4e6);
    }

    /// PC (H14): a VOID latched at a fresh price BEFORE the cross is judged at voidAt: no latch.
    function test_PC_H14_a_void_before_the_cross_does_not_latch() public {
        _liveWithHbar(0, 5e6);
        vm.prank(CURATOR[0]);
        IDENTITY.unsetAgentWallet(ids[0]);
        fund.latchVoid(ids[0]);
        assertEq(_book(0).voidAnswer, P0, "fixture: the answer stored at voidAt");
        _at(10 minutes);
        _serve(_pct(-3000));
        fund.checkpoint();
        assertEq(_book(0).qBlock, 0, "judged at voidAt's price");
        assertEq(_book(0).shares, 0, "recalled");
        // judged once: a later fall changes nothing
        _at(10 minutes);
        _serve(_pct(-6000));
        fund.checkpoint();
        assertEq(_book(0).qBlock, 0);
    }

    // ================================================================== H16 (exits and checkpoint)

    /// H16: an Identity outage (reverting or burning): the checkpoint completes, exits settle, a latch persists and its
    /// book is recalled, and step 6 funds nobody (identity unknown).
    function test_H16_identity_outage_checkpoint_settles_exits_and_refuses_capital() public {
        for (uint256 mode; mode < 2; ++mode) {
            uint256 snap = vm.snapshotState();
            _liveWithHbar(0, 0);
            _bindOpen(1);
            _fundBook(1, 5e6); // room under the cap: the refusal is the outage's, not the cap's
            _trade(1, BUY, 3e6);
            _weights(0, 10_000, 0);
            _deposit(3e6); // before the outage (deposit refuses during one)
            _at(HB / 2);
            _heartbeat(1);
            _at(HB / 2 + 1);
            _exit(5e17);
            if (mode == 0) {
                vm.mockCallRevert(address(IDENTITY), abi.encodeWithSelector(IIdentityRegistry.ownerOf.selector), "");
                vm.mockCallRevert(address(IDENTITY), abi.encodeWithSelector(IIdentityRegistry.getAgentWallet.selector), "");
            } else {
                _etch(address(IDENTITY), address(new GFBurner()).code);
            }
            _serve(P0);
            uint256 t1 = _book(1).tusd;
            fund.checkpoint();
            assertEq(fund.pendingExitWad(), 0, "the exit settled");
            assertEq(_book(0).qReason, R_MHB, "book 0 latched");
            assertEq(_book(0).shares, 0, "and recalled");
            assertEq(_book(1).tusd, t1 - t1 / 2, "book 1 halved by the exit, and funded by nothing");
            assertEq(_book(1).voidAt, 0, "an unknown identity is not VOID");
            (WarrantCore.Status s, uint8 r) = _status(1);
            assertEq(uint8(s), uint8(WarrantCore.Status.STALE));
            assertEq(r, WarrantCore.R_IDENTITY_UNKNOWN);
            _restore(snap);
        }
    }

    /// H16: a burning feed: the checkpoint is stale, exits settle, nothing latches on it.
    function test_H16_burning_feed_checkpoint_is_stale_and_exits_settle() public {
        _liveWithHbar(0, 5e6);
        _exit(5e17);
        vm.clearMockedCalls();
        _etch(FEED, address(new GFBurner()).code);
        fund.checkpoint();
        assertEq(fund.staleRun(), 1);
        assertEq(fund.pendingExitWad(), 0);
        assertEq(_book(0).qBlock, 0);
    }

    function test_PC_H16_honest_callees_checkpoint_records() public {
        test_PC_H11_a_normal_check_quarantines_and_recalls();
    }

    // ================================================================== T-Q2 (Hedera)

    function _tq2Fixture() internal {
        _liveWithHbar(0, 0);
        _liveWithHbar(1, 5e6);
        _liveWithHbar(2, 0);
        _late(0);
        _exit(5e17);
        _serve(P0);
    }

    /// T-Q2: with a burning Validation registry on book 0's record AND a burning Identity registry (every capped call
    /// of every step spends its full cap), the checkpoint at every gas limit from just sufficient down to failure
    /// either reverts (nothing changed) or completes every step: book 0 latched and recalled (record pending), books 1
    /// and 2 checked, the exit settled. No step is ever skipped silently.
    function test_TQ2_checkpoint_gas_sweep_with_a_burning_validation() public {
        _tq2Fixture();
        bytes memory real = _etch(address(VALIDATION), address(new GFBurner()).code);
        _etch(address(IDENTITY), address(new GFBurner()).code);
        uint256 g0 = gasleft();
        uint256 snap = vm.snapshotState();
        fund.checkpoint();
        uint256 used = g0 - gasleft();
        _restore(snap);
        // the guard asks for G_MIN before each step, so success needs up to G_MIN more than an honest run spends
        uint256 hi = used + 2 * fund.G_MIN();
        (uint256 oks, uint256 fails) = _sweep(hi, used / 4, (hi - used / 4) / 120, false);
        assertGt(oks, 0, "PC: enough gas completes");
        assertGt(fails, 0, "too little gas reverts");
        // a retry after the callee-caused RecordPending, with an honest registry: exactly one 0
        fund.checkpoint();
        assertFalse(hw.responded(hw.terms(ids[0]).requestHash), "pending under the burner");
        vm.etch(address(VALIDATION), real);
        _at(5 minutes);
        _serve(P0);
        _heartbeat(1);
        _heartbeat(2);
        vm.recordLogs();
        fund.checkpoint();
        assertEq(_count(vm.getRecordedLogs(), RECORDED), 1, "the retry records");
        _at(5 minutes);
        _serve(P0);
        _heartbeat(1);
        _heartbeat(2);
        vm.recordLogs();
        fund.checkpoint();
        assertEq(_count(vm.getRecordedLogs(), RECORDED), 0, "exactly one 0");
    }

    /// T-Q2 PC: honest callees at every gas limit: each call reverts or records, exactly once.
    function test_TQ2_honest_gas_records_or_reverts() public {
        _tq2Fixture();
        uint256 g0 = gasleft();
        uint256 snap = vm.snapshotState();
        fund.checkpoint();
        uint256 used = g0 - gasleft();
        _restore(snap);
        uint256 hi = used + 2 * fund.G_MIN();
        (uint256 oks, uint256 fails) = _sweep(hi, used / 4, (hi - used / 4) / 120, true);
        assertGt(fails, 0, "too little gas reverts");
        assertGt(oks, 0);
    }

    function _sweep(uint256 hi, uint256 lo, uint256 stepG, bool honest)
        internal
        returns (uint256 oks, uint256 fails)
    {
        bytes32 rh = hw.terms(ids[0]).requestHash;
        for (uint256 g = hi; g >= lo; g -= stepG) {
            uint256 snap = vm.snapshotState();
            Book memory b1 = _book(1);
            vm.recordLogs();
            (bool ok,) = address(fund).call{gas: g}(abi.encodeCall(WarrantFund.checkpoint, ()));
            Vm.Log[] memory l = vm.getRecordedLogs();
            if (ok) {
                ++oks;
                assertEq(_count(l, STEP_FAILED), 0, "no step skipped at any gas limit");
                assertEq(_book(0).qReason, R_MHB, "book 0 latched");
                assertEq(_book(0).shares, 0, "and recalled");
                assertEq(fund.pendingExitWad(), 0, "the exit settled");
                assertEq(_book(1).shares, b1.shares - b1.shares / 2, "book 1 settled");
                assertEq(_book(1).qBlock, 0);
                assertEq(_book(2).qBlock, 0);
                assertEq(hw.responded(rh), honest, "recorded iff the registry is honest");
                assertEq(_count(l, RECORDED), honest ? 1 : 0);
            } else {
                ++fails;
                assertEq(fund.pendingExitWad(), 5e17, "a revert changes nothing");
                assertEq(_book(0).qBlock, 0);
                assertFalse(hw.responded(rh));
            }
            _restore(snap);
            if (g < lo + stepG) break;
        }
    }

    /// GasGuard raised inside step(i) (the record's guard) is re-raised by the checkpoint, never swallowed. With the
    /// deploy's G_MIN the inner guard cannot be reached, so this cell deploys a fund whose G_MIN omits step(i)'s own
    /// cost (cStep = 0): at some gas limit the record's guard fires inside the step, and the checkpoint must revert
    /// GasGuard rather than report a failed step.
    function test_TQ2_gasguard_inside_a_step_reverts_the_whole_checkpoint() public {
        // no step cost and the smallest read caps (the feed is a cheap mock), so the slack G_MIN keeps for the reads is
        // smaller than the step's own work before the record: the record's guard is reachable inside step(i)
        postOverride = 2_000;
        _redeployWith(0, G_ID / 4, G_REC, 20_000);
        postOverride = 0;
        _tq2Fixture();
        _etch(address(IDENTITY), address(new GFBurner()).code); // the reads before the record spend their whole caps
        uint256 snap = vm.snapshotState();
        // the least gas that completes, found by bisection: just below it the starved record's guard fires inside
        // step(i); the checkpoint must revert GasGuard there, never complete with that step reported failed
        (uint256 lo, uint256 hi) = (0, 30_000_000);
        uint256 guards;
        while (hi - lo > 1) {
            uint256 g = (lo + hi) / 2;
            (bool ok, bytes memory ret) = _tryCheckpoint(g);
            if (ok) {
                hi = g;
            } else {
                lo = g;
                if (ret.length == 4 && bytes4(ret) == WarrantCore.GasGuard.selector) ++guards;
                assertEq(fund.pendingExitWad(), 5e17, "a revert changes nothing");
            }
            _restore(snap);
        }
        assertGt(guards, 0, "a starved checkpoint reverts GasGuard");
        (bool okHi,) = _tryCheckpoint(hi);
        assertTrue(okHi, "PC: the least sufficient gas completes");
    }

    /// One checkpoint at gas `g`; fails the test if any step reported a swallowed GasGuard.
    function _tryCheckpoint(uint256 g) internal returns (bool ok, bytes memory ret) {
        vm.recordLogs();
        (ok, ret) = address(fund).call{gas: g}(abi.encodeCall(WarrantFund.checkpoint, ()));
        Vm.Log[] memory l = vm.getRecordedLogs();
        for (uint256 k; k < l.length; ++k) {
            if (l[k].topics.length == 0 || l[k].topics[0] != STEP_FAILED) continue;
            bytes memory reason = abi.decode(l[k].data, (bytes));
            assertFalse(reason.length == 4 && bytes4(reason) == WarrantCore.GasGuard.selector, "GasGuard swallowed by a catch");
            assertTrue(false, "a step reported failed at a completing checkpoint");
        }
    }

    /// T-Q2 (the G_MIN floor): with Identity reads capped high and a burning Identity registry, a caller who starves a
    /// step could make a capped read fail part-way and the step run out of gas while the checkpoint finishes on the
    /// 1/64 it kept. G_MIN before each step(i) refuses that: at every gas limit the checkpoint either reverts or runs
    /// every step (no StepFailed). PC: enough gas completes.
    function test_TQ2_starving_a_capped_read_never_skips_a_step() public {
        _redeployWith(C_STEP, 1_500_000, G_REC);
        _bindOpen(0);
        _fundBook(0, 5e6);
        _at(10 minutes);
        _heartbeat(0);
        _serve(P0);
        _etch(address(IDENTITY), address(new GFBurner()).code);
        uint256 snap = vm.snapshotState();
        uint256 g0 = gasleft();
        fund.checkpoint();
        uint256 used = g0 - gasleft();
        _restore(snap);
        uint256 hi = used + 2 * fund.G_MIN();
        uint256 stepG = (hi - used / 4) / 150;
        (uint256 oks, uint256 fails) = (0, 0);
        for (uint256 g = hi; g >= used / 4; g -= stepG) {
            uint256 sn = vm.snapshotState();
            vm.recordLogs();
            (bool ok,) = address(fund).call{gas: g}(abi.encodeCall(WarrantFund.checkpoint, ()));
            Vm.Log[] memory l = vm.getRecordedLogs();
            if (ok) {
                ++oks;
                assertEq(_count(l, STEP_FAILED), 0, "a starved step is never skipped silently");
            } else {
                ++fails;
            }
            _restore(sn);
            if (g < used / 4 + stepG) break;
        }
        assertGt(oks, 0, "PC: enough gas completes");
        assertGt(fails, 0, "too little gas reverts");
    }

    /// A second deployment of the GH1 item 2 pair whose fund has step(i)'s own cost `cStep` (test-only sizing).
    uint256 internal postOverride; // a test-only G_POST for _redeploy (0: the fixture's)

    function _redeployWithCStep(uint256 cStep) internal {
        _redeploy(address(new TUSD(OPS, 1_000_000e6)), cStep);
    }

    /// A second pair with test-only caps (a large cap makes a capped callee's re-entry or starvation reachable).
    function _redeployWith(uint256 cStep, uint256 gId, uint256 gRec) internal {
        _redeployWith(cStep, gId, gRec, G_FEED);
    }

    function _redeployWith(uint256 cStep, uint256 gId, uint256 gRec, uint256 gFeed) internal {
        (uint256 i0, uint256 r0, uint256 f0) = (G_ID, G_REC, G_FEED);
        (G_ID, G_REC, G_FEED) = (gId, gRec, gFeed);
        _redeploy(address(new TUSD(OPS, 1_000_000e6)), cStep);
        (G_ID, G_REC, G_FEED) = (i0, r0, f0);
    }

    function _redeploy(address token, uint256 cStep) internal {
        TUSD t = TUSD(token);
        address predicted = vm.computeCreateAddress(address(this), vm.getNonce(address(this)) + 1);
        OracleSwap v = new OracleSwap(predicted, FEED, address(t), OPS, MAX_PRICE_AGE, END, G_FEED);
        WarrantFund.Config memory c = _config(address(v), address(t), END);
        c.cStep = cStep;
        if (postOverride != 0) c.gPost = postOverride;
        fund = new WarrantFundHarness(c);
        assertEq(address(fund), predicted);
        (tusd, venue, hw) = (t, v, fund.WARRANT());
        vm.startPrank(OPS);
        tusd.approve(address(venue), 30e6);
        venue.stock{value: 900e8}(30e6);
        vm.stopPrank();
    }

    // ================================================================== gas bounds

    /// C_STEP is at least 2x the measured worst-case step: a one-book checkpoint whose step takes every branch
    /// (live VOID latched with a feed read, DRAWDOWN latched, record written, recall, pending observation).
    function test_GF_C_STEP_covers_twice_the_measured_worst_step() public {
        _liveWithHbar(0, 5e6);
        _at(10 minutes);
        _heartbeat(0);
        _exit(5e17);
        _deposit(1e6);
        vm.prank(CURATOR[0]);
        IDENTITY.unsetAgentWallet(ids[0]);
        _serve(_pct(-2000));
        uint256 g0 = gasleft();
        fund.checkpoint();
        uint256 used = g0 - gasleft();
        assertEq(_book(0).qReason, R_DD, "fixture: the worst path ran");
        emit log_named_uint("worst one-book checkpoint gas (an upper bound of step(i))", used);
        assertGe(C_STEP, 2 * used, "C_STEP >= 2x measured");
    }

    /// The scheduled gas limit (§4.3) = (FundClock.tick's reschedule cost + 64/63 x (step 0 + step 1 + steps 6–7 +
    /// G_FEED·64/63 + 3·G_MIN)) x 1.3 < 15M. The measured term is "steps 0, 1, 6 and 7 as one whole honest 3-book
    /// checkpoint" (gff1-1): the larger of two honest 3-book checkpoints, the T-Q2 fixture (an exit, a latch, a record,
    /// a recall) and the gff1-1 fixture (an exit, a latch, a record, a recall, two capped mints and a raised peak); a
    /// whole checkpoint also contains steps 2-5, so it over-counts and never under-counts the named term. And a 3-book
    /// checkpoint with EVERY third-party callee burning its full cap completes inside that limit with no step skipped.
    function test_GF_scheduled_gas_limit_is_below_15M() public {
        uint256 s0 = vm.snapshotState();
        _gff1Fixture();
        uint256 g1 = gasleft();
        fund.checkpoint();
        uint256 withMints = g1 - gasleft();
        assertEq(fund.mark(ids[1]).allocated, CAP, "fixture: the measured checkpoint minted");
        _restore(s0);
        _tq2Fixture();
        _deposit(3e6);
        uint256 snap = vm.snapshotState();
        uint256 g0 = gasleft();
        fund.checkpoint();
        uint256 honest = g0 - gasleft();
        _restore(snap);
        emit log_named_uint("honest 3-book checkpoint, T-Q2 fixture", honest);
        emit log_named_uint("honest 3-book checkpoint, gff1-1 fixture (steps 6-7 minting)", withMints);
        if (withMints > honest) honest = withMints;
        uint256 gMin = fund.G_MIN();
        uint256 limit = (HSS_RESCHEDULE + (honest + G_FEED * 64 / 63 + 3 * gMin) * 64 / 63) * 13 / 10;
        emit log_named_uint("G_MIN", gMin);
        emit log_named_uint("steps 0, 1, 6 and 7 as one whole honest 3-book checkpoint", honest);
        emit log_named_uint("scheduled gas limit", limit);
        assertLt(limit, 15_000_000, "the scheduled limit is below 15M");
        // every callee burning its cap
        _etch(address(IDENTITY), address(new GFBurner()).code);
        _etch(address(VALIDATION), address(new GFBurner()).code);
        vm.clearMockedCalls();
        _etch(FEED, address(new GFBurner()).code);
        vm.recordLogs();
        (bool ok,) = address(fund).call{gas: limit - HSS_RESCHEDULE}(abi.encodeCall(WarrantFund.checkpoint, ()));
        assertTrue(ok, "the burning-callee checkpoint fits the limit");
        assertEq(_count(vm.getRecordedLogs(), STEP_FAILED), 0);
        assertEq(fund.pendingExitWad(), 0);
    }

    // ================================================================== gff1-1: steps 6 and 7 share the exit's frame

    bytes32 internal constant EXIT_SETTLED = keccak256("ExitSettled(uint256,uint256[3],uint256,uint256)");
    bytes32 internal constant CHECKED = keccak256("Checked(uint256,bool,uint256,uint256,uint8)");

    /// Three bound books funded below the cap (book 1 holds HBAR); weights summing to 10,000 set while all three are
    /// ACTIVE; book 0 then misses its heartbeat (latched and recalled in the next checkpoint); a deposit large enough to
    /// clip both live books at the cap; a pending half exit; a fresh price 10% up (book 1's navPerShare passes its peak).
    function _gff1Fixture() internal {
        _bindOpen(0);
        _fundBook(0, 4e6);
        _bindOpen(1);
        _fundBook(1, 4e6);
        _trade(1, BUY, 3e6);
        _bindOpen(2);
        _fundBook(2, 4e6);
        _weights(2_000, 4_000, 4_000);
        _late(0);
        _deposit(20e6);
        _exit(5e17);
        _serve(_pct(1000));
    }

    /// gff1-1 (spec §2 step 6 note): steps 6 and 7 run once, after every step(i), in the checkpoint's own frame, the
    /// frame that also settles the exit; at maximal weights (sum 10,000) with a recall in the same run they do not
    /// revert: the checkpoint completes, no step fails, and the exit settles (bucket credited, shares burned).
    function test_GF_steps_6_and_7_at_maximal_weights_with_a_recall_never_block_the_exit() public {
        _gff1Fixture();
        assertTrue(fund.isLate(ids[0]), "fixture: book 0 is late");
        Book[3] memory b;
        for (uint256 i; i < 3; ++i) {
            b[i] = _book(i);
        }
        (uint256 eT, uint256 eH) = (fund.exitTusd(), fund.exitHbar());
        vm.recordLogs();
        (bool ok,) = address(fund).call(abi.encodeCall(WarrantFund.checkpoint, ()));
        assertTrue(ok, "the checkpoint completes");
        Vm.Log[] memory l = vm.getRecordedLogs();
        assertEq(_count(l, STEP_FAILED), 0, "no step failed");
        assertEq(_count(l, CHECKED), 3, "step 7 ran for every bound book");
        assertEq(fund.lastCheck(), vm.getBlockTimestamp(), "lastCheck written");
        // the exit settled
        assertEq(fund.pendingExitWad(), 0, "the exit settled");
        assertEq(_count(l, EXIT_SETTLED), 1);
        for (uint256 k; k < l.length; ++k) {
            if (l[k].topics[0] != EXIT_SETTLED) continue;
            (uint256 wad, uint256[3] memory burned, uint256 tOut, uint256 hOut) =
                abi.decode(l[k].data, (uint256, uint256[3], uint256, uint256));
            assertEq(wad, 5e17);
            for (uint256 i; i < 3; ++i) {
                assertEq(burned[i], uint256(b[i].shares) / 2, "each book's shares burned on the snapshot");
            }
            assertEq(fund.exitTusd(), eT + tOut, "tUSD bucket credited");
            assertEq(fund.exitHbar(), eH + hOut, "HBAR bucket credited");
            assertGt(tOut, 0);
            assertGt(hOut, 0, "book 1's HBAR paid in kind");
        }
        // the recall in the same run
        (uint64 q, uint8 r) = _q(0);
        assertTrue(q != 0 && r == R_MHB, "book 0 latched on the snapshot");
        assertEq(_book(0).shares, 0, "and recalled");
    }

    /// PC gff1-1: the same run really allocated (steps 6) and raised a peak (step 7): shares minted into both ACTIVE
    /// books, each clipped at the cap, none into the recalled book, and book 1's peak raised to its fresh navPerShare.
    function test_PC_GF_steps_6_and_7_allocate_and_raise_the_peak_in_the_same_run() public {
        _gff1Fixture();
        Book[3] memory b;
        for (uint256 i; i < 3; ++i) {
            b[i] = _book(i);
        }
        uint256 peak1 = fund.mark(ids[1]).peak;
        uint256 peak2 = fund.mark(ids[2]).peak;
        vm.recordLogs();
        fund.checkpoint();
        assertEq(_count(vm.getRecordedLogs(), ALLOCATED), 2, "step 6 minted into both ACTIVE books");
        for (uint256 i = 1; i < 3; ++i) {
            assertGt(_book(i).shares, b[i].shares - b[i].shares / 2, "shares minted after the burn");
            assertEq(fund.mark(ids[i]).allocated, CAP, "clipped at the cumulative cap");
        }
        assertEq(fund.mark(ids[0]).allocated, 4e6, "nothing to the recalled book");
        assertGt(fund.mark(ids[1]).peak, peak1, "step 7 raised book 1's peak");
        assertEq(fund.mark(ids[1]).peak, fund.mark(ids[1]).nps, "to its fresh navPerShare");
        assertEq(fund.mark(ids[2]).peak, peak2, "book 2 (tUSD only) keeps its peak");
        assertGt(fund.idleTusd(), 0, "book 0's weighted share stays idle");
    }

    // ================================================================== exits (item 13)

    function _three() internal {
        _bindOpen(0);
        _bindOpen(1);
        _bindOpen(2);
        _deposit(30e6);
        _weights(3_333, 3_333, 3_334);
        fund.checkpoint();
        _trade(0, BUY, 5e6);
    }

    /// requestExit(1e18) at a fresh checkpoint with live weights leaves every book at 0 shares, and withdrawExit pays
    /// OPS every unit.
    function test_EXIT_full_exit_empties_every_book_and_pays_ops() public {
        _three();
        _at(10 minutes);
        _serve(P0);
        for (uint256 i; i < 3; ++i) {
            _heartbeat(i);
        }
        _exit(1e18);
        uint256 tAll = fund.bookTusd() + fund.idleTusd();
        uint256 hAll = fund.bookHbar() + fund.idleHbar();
        fund.checkpoint();
        for (uint256 i; i < 3; ++i) {
            assertEq(_book(i).shares, 0, "every book at 0 shares");
        }
        assertEq(fund.exitTusd(), tAll, "every tUSD unit owed to OPS");
        assertEq(fund.exitHbar(), hAll, "every tinybar owed to OPS");
        (uint256 t0, uint256 h0) = (tusd.balanceOf(OPS), OPS.balance);
        vm.prank(STRANGER);
        vm.expectRevert(WarrantFund.NotOps.selector);
        fund.withdrawExit();
        vm.prank(OPS);
        fund.withdrawExit();
        assertEq(tusd.balanceOf(OPS) - t0, tAll);
        assertEq(OPS.balance - h0, hAll);
        assertEq(fund.exitTusd() + fund.exitHbar(), 0);
    }

    function test_PC_EXIT_half_exit_halves_each_book() public {
        _three();
        _at(10 minutes);
        _serve(P0);
        Book[3] memory b;
        for (uint256 i; i < 3; ++i) {
            _heartbeat(i);
            b[i] = _book(i);
        }
        _weights(0, 0, 0); // the cap's idle dust stays idle: only the exit moves the books
        _exit(5e17);
        fund.checkpoint();
        for (uint256 i; i < 3; ++i) {
            assertEq(_book(i).shares, b[i].shares - b[i].shares / 2);
            assertEq(_book(i).tusd, b[i].tusd - b[i].tusd * (b[i].shares / 2) / b[i].shares);
            assertEq(_book(i).hbar, b[i].hbar - b[i].hbar * (b[i].shares / 2) / b[i].shares);
        }
    }

    /// A checkpoint between two requests: each is its own exit; a replacement before a checkpoint replaces.
    function test_EXIT_a_checkpoint_between_two_requests() public {
        _bindOpen(0);
        _fundBook(0, 8e6);
        uint256 s = _book(0).shares;
        _exit(5e17);
        fund.checkpoint();
        _exit(5e17);
        fund.checkpoint();
        assertEq(_book(0).shares, (s - s / 2) - (s - s / 2) / 2, "two exits of half");
        _exit(2e17);
        _exit(1e18); // replaces the unsettled one
        fund.checkpoint();
        assertEq(_book(0).shares, 0);
    }

    /// wad = 1e18 - 1 on a book holding only HBAR leaves its navPerShare (measured at the next fresh step 2) >= before.
    function test_EXIT_almost_full_exit_of_an_hbar_only_book_keeps_nps() public {
        _liveWithHbar(0, 5e6);
        _at(31 minutes);
        _trade(0, BUY, 5e6);
        assertEq(_book(0).tusd, 0, "fixture: HBAR only");
        _serve(P0);
        fund.checkpoint();
        uint256 before = fund.mark(ids[0]).nps;
        _exit(1e18 - 1);
        fund.checkpoint();
        assertGt(_book(0).shares, 0, "fixture: dust shares remain");
        _at(5 minutes);
        _heartbeat(0);
        _serve(P0);
        fund.checkpoint();
        assertGe(fund.mark(ids[0]).nps, before, "an exit never lowers navPerShare");
        assertEq(_book(0).qBlock, 0, "and cannot latch DRAWDOWN");
    }

    /// A book of 3 shares at wad = 5e17: 1 share burned, a third of each holding paid out (rounded down).
    /// A 3-share book (crafted by the harness; the REAL checkpoint settles the exit and values it): a half exit burns
    /// floor(3/2) = 1 share and pays floor(1/3) of each asset (never from wad, never rounded up); step 2 values the
    /// snapshot with ONE final floor.
    function test_EXIT_three_shares_at_half() public {
        _bindOpen(0);
        _deposit(3e6);
        fund.h_settleDeposits();
        fund.h_mint(ids[0], 3e6, 3);
        _trade(0, BUY, 1e6);
        (uint256 t0, uint256 h0) = (_book(0).tusd, _book(0).hbar);
        assertEq(t0 % 3, 2, "fixture: tUSD not a multiple of 3");
        assertTrue(h0 % 3 != 0, "fixture: HBAR not a multiple of 3");
        // a fresh answer p with (t0 mod 3) + (h0 p mod 3) >= 3, so one final floor and two floors differ by 1
        int256 p = P0;
        while ((h0 * uint256(p)) % 3 != 2) ++p;
        _serve(p);
        _exit(5e17);
        fund.checkpoint();
        assertEq(_book(0).shares, 2, "1 burned");
        assertEq(_book(0).tusd, t0 - t0 / 3, "tUSD paid out: floor(t0 / 3)");
        assertEq(_book(0).hbar, h0 - h0 / 3, "HBAR paid out: floor(h0 / 3), by the shares burned");
        assertEq(fund.exitTusd(), t0 / 3);
        assertEq(fund.exitHbar(), h0 / 3);
        assertEq(fund.mark(ids[0]).nps, _nps(t0, h0, 3, p), "one final floor");
        assertEq(_nps(t0, h0, 3, p), t0 * 1e30 / 3 + h0 * uint256(p) * 1e20 / 3 + 1, "fixture: the floors differ");
    }

    // ================================================================== misc guards

    /// staleRun saturates at 255: a long dead feed never makes the checkpoint revert.
    function test_GF_staleRun_saturates() public {
        _serveStale(P0);
        for (uint256 n; n < 257; ++n) {
            fund.checkpoint();
        }
        assertEq(fund.staleRun(), 255);
    }

    // ================================================================== more guards

    /// The open record writes only for a latched book (PC: the checkpoint's own record for a latched one).
    function test_GF_recordQuarantine_is_open_but_only_for_a_latch() public {
        _liveWithHbar(0, 0);
        vm.recordLogs();
        vm.prank(STRANGER);
        hw.recordQuarantine(ids[0]);
        assertEq(_count(vm.getRecordedLogs(), RECORDED), 0, "no record without a latch");
        assertFalse(hw.responded(hw.terms(ids[0]).requestHash));
        _at(HB + 1);
        fund.latchMissedHeartbeat(ids[0]);
        vm.recordLogs();
        vm.prank(STRANGER);
        hw.recordQuarantine(ids[0]);
        assertEq(_count(vm.getRecordedLogs(), RECORDED), 1, "PC: a latched book records");
    }

    /// The first latch stands: a checkpoint never overwrites an existing latch, and DRAWDOWN (step 2) comes before
    /// MISSED_HEARTBEAT (step 3) in the same checkpoint.
    function test_GF_first_latch_stands() public {
        uint256 snap = vm.snapshotState();
        _liveWithHbar(0, 5e6);
        _at(HB + 1);
        fund.latchMissedHeartbeat(ids[0]);
        uint64 q0 = _book(0).qBlock;
        _at(1);
        _serve(_pct(-3000));
        fund.checkpoint();
        assertEq(_book(0).qReason, R_MHB, "an existing latch is never overwritten");
        assertEq(_book(0).qBlock, q0);
        _restore(snap);
        // late AND fallen in one checkpoint: step 2's DRAWDOWN first
        _liveWithHbar(0, 5e6);
        _at(HB + 1);
        _serve(_pct(-3000));
        fund.checkpoint();
        assertEq(_book(0).qReason, R_DD, "step 2 before step 3");
    }

    /// A VOID latched on time is never judged late afterwards (its terms are frozen at voidAt), even at a checkpoint
    /// past HEARTBEAT that still sees its shares. PC: the unlatched live book at that time is late.
    function test_GF_void_on_time_is_never_late() public {
        _liveWithHbar(0, 0);
        _liveWithHbar(1, 0);
        _at(10 minutes);
        vm.prank(CURATOR[0]);
        IDENTITY.unsetAgentWallet(ids[0]);
        fund.latchVoid(ids[0]);
        _at(HB);
        _serve(P0);
        fund.checkpoint();
        assertEq(_book(0).qBlock, 0, "VOID on time: no MISSED_HEARTBEAT");
        assertEq(_book(0).shares, 0, "recalled");
        assertEq(_book(1).qReason, R_MHB, "PC: the live book is late");
    }

    /// A late book whose full exit settles in the same checkpoint latches on its snapshot shares.
    function test_GF_late_book_with_a_full_exit_latches_on_the_snapshot() public {
        _liveWithHbar(0, 0);
        _at(HB + 1);
        _exit(1e18);
        _serve(P0);
        fund.checkpoint();
        assertEq(_book(0).qReason, R_MHB, "judged on the step-0 snapshot");
    }

    /// The peak never moves at a stale checkpoint, even when a VOID book is valued there at its stored fresh answer.
    function test_GF_peak_never_moves_at_a_stale_checkpoint() public {
        _liveWithHbar(0, 5e6);
        _at(10 minutes);
        _serve(_pct(2000));
        vm.prank(CURATOR[0]);
        IDENTITY.unsetAgentWallet(ids[0]);
        fund.latchVoid(ids[0]);
        assertGt(_bnps(0, _pct(2000)), 1e18, "fixture: above the peak at voidAt");
        _serveStale(_pct(2000));
        fund.checkpoint();
        assertGt(fund.mark(ids[0]).nps, 1e18, "valued at voidAt");
        assertEq(fund.mark(ids[0]).peak, 1e18, "the peak moves only at a fresh price");
    }

    /// A stale checkpoint leaves no pending observation for a live (unemptied) book, and an unfunded book survives a
    /// stale checkpoint and is then funded (PC).
    function test_GF_stale_checkpoints_leave_no_pending_for_live_or_empty_books() public {
        _liveWithHbar(0, 5e6);
        _bindOpen(1);
        _at(10 minutes);
        _heartbeat(0);
        _serveStale(P0);
        fund.checkpoint();
        assertFalse(fund.mark(ids[0]).pending, "a live book is not pending");
        assertFalse(fund.mark(ids[1]).pending, "an empty book is not pending");
        // a trade after the stale checkpoint is valued at the next fresh one (not an old snapshot)
        _at(31 minutes);
        _serve(P0);
        _trade(0, SELL, _book(0).hbar / 2);
        _serve(_pct(-300));
        uint256 want = _bnps(0, _pct(-300));
        _deposit(2e6);
        _weigh(1);
        fund.checkpoint();
        assertEq(fund.mark(ids[0]).nps, want, "valued on the current holdings");
        assertEq(_book(1).tusd, 2e6, "PC: the empty book is funded");
    }

    /// withdrawExit reverts (and keeps the bucket) if OPS refuses the HBAR.
    function test_GF_withdrawExit_keeps_the_bucket_when_ops_refuses() public {
        _liveWithHbar(0, 5e6);
        _exit(5e17);
        fund.checkpoint();
        (uint256 t, uint256 h) = (fund.exitTusd(), fund.exitHbar());
        assertGt(h, 0, "fixture: HBAR owed");
        vm.etch(OPS, address(new GFReverter()).code);
        vm.prank(OPS);
        vm.expectRevert(WarrantFund.BadAmount.selector);
        fund.withdrawExit();
        assertEq(fund.exitTusd(), t);
        assertEq(fund.exitHbar(), h);
    }

    /// withdrawExit reverts (and keeps the bucket) if the tUSD transfer returns false (a pair on a token that can).
    function test_GF_withdrawExit_keeps_the_bucket_when_the_transfer_fails() public {
        GFFalseToken tok = new GFFalseToken(OPS, 1_000_000e6);
        _redeploy(address(tok), C_STEP);
        _serve(P0);
        _bindOpen(0);
        _fundBook(0, 5e6);
        _exit(5e17);
        fund.checkpoint();
        uint256 t = fund.exitTusd();
        assertGt(t, 0, "fixture: tUSD owed");
        tok.setFail(true);
        vm.prank(OPS);
        vm.expectRevert(WarrantFund.BadAmount.selector);
        fund.withdrawExit();
        assertEq(fund.exitTusd(), t, "the bucket is kept");
        // PC: the transfer works again, OPS is paid
        tok.setFail(false);
        uint256 b0 = tok.balanceOf(OPS);
        vm.prank(OPS);
        fund.withdrawExit();
        assertEq(tok.balanceOf(OPS) - b0, t);
    }

    /// H10: a checkpoint cannot run inside another locked entry (here withdrawExit, re-entered from the HBAR payee),
    /// so step 0 never runs while a lock-holding call is half-way. PC: the same payee's checkpoint runs outside.
    function test_H10_reentrant_checkpoint_inside_withdrawExit_reverts() public {
        GFReenterOps ops = new GFReenterOps();
        address predicted = vm.computeCreateAddress(address(this), vm.getNonce(address(this)) + 1);
        OracleSwap v = new OracleSwap(predicted, FEED, address(tusd), address(ops), MAX_PRICE_AGE, END, G_FEED);
        WarrantFund.Config memory c = _config(address(v), address(tusd), END);
        c.ops = address(ops);
        WarrantFund f = new WarrantFundHarness(c);
        assertEq(address(f), predicted);
        ops.setFund(f);
        ops.pull();
        assertTrue(ops.tried(), "fixture: the payee was called");
        assertFalse(ops.ran(), "the re-entrant checkpoint reverted");
        // PC: outside a locked call, the same caller's checkpoint runs
        vm.prank(address(ops));
        f.checkpoint();
        assertEq(f.lastCheck(), vm.getBlockTimestamp());
    }
}
