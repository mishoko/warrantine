// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Vm} from "forge-std/Vm.sol";
import {HederaBase} from "../HederaBase.sol";
import {HssMock} from "../HssMock.sol";
import {FundClock} from "../../../src/hedera/FundClock.sol";

/// @dev A fund stand-in whose checkpoint can revert or burn every unit of gas it is given (failure injection).
contract ClockStubFund {
    uint256 public constant CHECK_INTERVAL = 90 minutes;
    uint256 public mode; // 0 ok | 1 revert | 2 burn all gas
    uint256 public checks;

    function setMode(uint256 m) external {
        mode = m;
    }

    function checkpoint() external {
        if (mode == 1) revert("checkpoint failed");
        if (mode == 2) {
            while (true) {}
        }
        ++checks;
    }

    function lastCheck() external view returns (uint256) {
        return checks;
    }
}

/// @notice FundClock cells (spec §4.3 FundClock; §9.1 H7, H11 clock half; §9.4 row "The clock cannot be hijacked or
///         killed by checkpoint": the m1 seq cell, the reverting-checkpoint cell, self-only reschedule, the order),
///         on the 296 fork with the real fund. HSS 0x16b is a reverting stub on the fork, so it is etched with
///         `HssMock` (a model; HSS's real behaviour is proven only by labelled live runs). A scheduled call is fired as
///         HSS does it (G0): `msg.sender == tx.origin == the clock`, with the scheduled gas limit, 1-2 s BEFORE expiry.
contract HederaClockTest is HederaBase {
    address internal constant HSS = address(0x16b);
    uint256 internal constant GAS = 6_000_000;
    uint256 internal constant GRACE = 10 minutes;
    uint256 internal constant TINYBAR_PER_GAS = 169; // G0: 296 gas price (audits/g0/hedera.json deploy.evidence)
    address internal OUTSIDER = makeAddr("clock-outsider");

    HssMock internal hss;
    FundClock internal clock;

    function setUp() public override {
        super.setUp();
        vm.etch(HSS, address(new HssMock()).code);
        hss = HssMock(HSS);
        hss.setFund(address(fund));
        clock = new FundClock(address(fund), GAS, GRACE);
        vm.deal(address(clock), 150e8);
    }

    // ------------------------------------------------------------------ helpers

    function _start(FundClock c) internal {
        vm.prank(OUTSIDER);
        c.tick(c.currentSeq());
    }

    /// @notice Fires schedule k as HSS does: at expiry - `early` s, from the clock itself, with its gas limit. The fee
    ///         model: the clock pays gasLimit x 169 tinybar up front (G0 balance_inside_scheduled_call) and a 0 balance
    ///         means HSS never runs it (G0 low_balance: INSUFFICIENT_PAYER_BALANCE, silent).
    function _fire(uint256 k, uint256 early) internal returns (bool ran, bool ok) {
        HssMock.Sched memory s = hss.get(k);
        assertFalse(s.done, "fixture: schedule not yet run");
        hss.markDone(k);
        vm.warp(s.expiry - early);
        vm.roll(vm.getBlockNumber() + 1);
        uint256 fee = s.gasLimit * TINYBAR_PER_GAS;
        if (s.to.balance < fee) return (false, false);
        vm.deal(s.to, s.to.balance - fee);
        vm.prank(s.to, s.to);
        (ok,) = s.to.call{gas: s.gasLimit}(s.data);
        ran = true;
    }

    function _last() internal view returns (uint256) {
        return hss.count() - 1;
    }

    // ------------------------------------------------------------------ the loop

    function test_PC_CLK_outsider_starts_then_the_loop_runs_itself() public {
        _start(clock);
        assertEq(clock.currentSeq(), 1);
        assertEq(hss.count(), 1);
        assertEq(hss.seqOf(0), 1, "schedules tick(1)");
        assertEq(clock.nextCheck(), hss.get(0).expiry);
        assertEq(hss.get(0).expiry, vm.getBlockTimestamp() + CHECK_INTERVAL);
        for (uint256 k; k < 3; ++k) {
            (bool ran, bool ok) = _fire(k, 1);
            assertTrue(ran && ok, "the scheduled tick runs");
            assertEq(fund.lastCheck(), vm.getBlockTimestamp(), "the checkpoint ran");
            assertEq(hss.count(), k + 2, "rescheduled itself");
            assertEq(clock.currentSeq(), k + 2);
        }
    }

    /// The scheduled call reads block.timestamp 1-2 s BEFORE its expiry (G0): it still reschedules.
    function test_CLK_scheduled_call_two_seconds_early_reschedules() public {
        _start(clock);
        (bool ran, bool ok) = _fire(0, 2);
        assertTrue(ran && ok);
        assertEq(clock.currentSeq(), 2, "rescheduled at expiry - 2 s");
        assertEq(hss.count(), 2);
    }

    /// m1: a delayed OLD call cannot start a second chain.
    function test_CLK_m1_old_call_cannot_start_a_second_chain() public {
        _start(clock); // schedule 0 -> tick(1)
        // schedule 0 is late: past nextCheck + GRACE an outsider restarts the loop
        vm.warp(clock.nextCheck() + GRACE + 1);
        vm.prank(OUTSIDER);
        clock.tick(1); // schedule 1 -> tick(2)
        assertEq(clock.currentSeq(), 2);
        assertEq(hss.count(), 2);
        // the old schedule fires late: seq 1 != currentSeq, so no new schedule
        HssMock.Sched memory s = hss.get(0);
        hss.markDone(0);
        vm.prank(address(clock), address(clock));
        clock.tick{gas: s.gasLimit}(1);
        assertEq(hss.count(), 2, "the old call started no second chain");
        assertEq(clock.currentSeq(), 2);
        assertEq(fund.lastCheck(), vm.getBlockTimestamp(), "the old call still ran the (open) checkpoint");
        // PC: the live chain's call reschedules
        (bool ran, bool ok) = _fire(1, 1);
        assertTrue(ran && ok);
        assertEq(hss.count(), 3, "the current seq reschedules");
        assertEq(clock.currentSeq(), 3);
    }

    /// Only the scheduled call reschedules; an outside tick restarts only a dead loop, only at currentSeq.
    function test_CLK_outsider_cannot_reschedule_while_a_schedule_is_pending() public {
        _start(clock);
        uint256 seq = clock.currentSeq();
        // before nextCheck, at nextCheck, at nextCheck + GRACE: a schedule may still be pending
        uint256[3] memory at = [vm.getBlockTimestamp() + 1, clock.nextCheck(), clock.nextCheck() + GRACE];
        for (uint256 k; k < 3; ++k) {
            vm.warp(at[k]);
            vm.prank(OUTSIDER);
            vm.expectRevert(FundClock.NotDue.selector);
            clock.tick(seq);
        }
        // a wrong seq is refused even once the loop is dead
        vm.warp(clock.nextCheck() + GRACE + 1);
        vm.prank(OUTSIDER);
        vm.expectRevert(FundClock.NotDue.selector);
        clock.tick(seq + 1);
        vm.prank(OUTSIDER);
        vm.expectRevert(FundClock.NotDue.selector);
        clock.tick(seq - 1);
        assertEq(hss.count(), 1, "no parallel chain");
        // PC: past nextCheck + GRACE at currentSeq, the restart works
        vm.prank(OUTSIDER);
        clock.tick(seq);
        assertEq(hss.count(), 2);
        assertEq(clock.currentSeq(), seq + 1);
    }

    /// A failed schedule never reverts the tick: both fields stay, ScheduleFailed, and the checkpoint still runs; an
    /// outside restart is then allowed after GRACE (not before).
    function test_CLK_failed_schedule_leaves_the_fields_and_allows_a_restart() public {
        // scheduleCall: 1 reverts, 2 short return, 3 rc 21, 4 zero address, 5 dirty address word, 6 reverts with a
        // success-shaped payload; 7 no capacity; the probe: 8 reverts with a word 1, 9 returns two words
        for (uint256 mode = 1; mode <= 9; ++mode) {
            uint256 snap = vm.snapshotState();
            _start(clock);
            if (mode == 7) hss.setNoCapacity(true);
            else if (mode == 8) hss.setProbeMode(1);
            else if (mode == 9) hss.setProbeMode(2);
            else hss.setMode(mode);
            (uint256 seq0, uint256 next0) = (clock.currentSeq(), clock.nextCheck());
            vm.recordLogs();
            (bool ran, bool ok) = _fire(0, 1);
            assertTrue(ran && ok, "a failed schedule never reverts the tick");
            assertEq(clock.currentSeq(), seq0, "currentSeq stays");
            assertEq(clock.nextCheck(), next0, "nextCheck stays");
            assertEq(hss.count(), 1, "nothing scheduled");
            assertEq(fund.lastCheck(), vm.getBlockTimestamp(), "the checkpoint still ran");
            assertTrue(_emitted(keccak256("ScheduleFailed(uint256,uint256,address)")), "ScheduleFailed");
            // before GRACE: refused; after: the restart is allowed
            vm.prank(OUTSIDER);
            vm.expectRevert(FundClock.NotDue.selector);
            clock.tick(seq0);
            hss.setMode(0);
            hss.setProbeMode(0);
            hss.setNoCapacity(false);
            vm.warp(next0 + GRACE + 1);
            vm.prank(OUTSIDER);
            clock.tick(seq0);
            assertEq(clock.currentSeq(), seq0 + 1, "restarted");
            vm.revertToState(snap);
        }
    }

    /// H11: the clock reschedules BEFORE it runs the checkpoint (the schedule saw the fund's previous lastCheck).
    function test_H11_clock_reschedules_before_the_checkpoint() public {
        _start(clock);
        uint256 before = fund.lastCheck();
        (bool ran, bool ok) = _fire(0, 1);
        assertTrue(ran && ok);
        assertEq(fund.lastCheck(), vm.getBlockTimestamp(), "PC: the checkpoint ran in this tick");
        assertEq(hss.get(1).fundLastCheck, before, "the schedule was created before the checkpoint ran");
        assertTrue(hss.get(1).fundLastCheck != vm.getBlockTimestamp());
    }

    /// H11: a reverting checkpoint, or one burning every unit of its gas, never kills the loop.
    function test_H11_reverting_or_burning_checkpoint_does_not_kill_the_clock() public {
        for (uint256 mode = 1; mode <= 2; ++mode) {
            ClockStubFund f = new ClockStubFund();
            FundClock c = new FundClock(address(f), 2_000_000, GRACE);
            vm.deal(address(c), 150e8);
            hss.setFund(address(f));
            _start(c);
            f.setMode(mode);
            uint256 n = hss.count();
            vm.recordLogs();
            (bool ran, bool ok) = _fire(n - 1, 1);
            assertTrue(ran && ok, "the tick survives its checkpoint");
            assertEq(hss.count(), n + 1, "rescheduled");
            assertEq(c.currentSeq(), 2);
            assertTrue(_emitted(keccak256("CheckpointFailed(uint256)")), "CheckpointFailed");
        }
    }

    /// H7: HSS fees are charged to the clock, never to the fund; the books and I-SOLV are untouched. PC: a clock with
    /// 0 HBAR stops ticking (silently) while the books stay intact and anyone's checkpoint still runs.
    function test_H7_the_clock_pays_the_fees_and_books_stay_intact() public {
        _bindOpen(0);
        _fundBook(0, 10e6);
        uint256 fundBal = address(fund).balance;
        uint256 clockBal = address(clock).balance;
        (uint256 bt, uint256 bh) = (fund.bookTusd(), fund.bookHbar());
        _start(clock);
        for (uint256 k; k < 3; ++k) {
            (bool ran, bool ok) = _fire(k, 1);
            assertTrue(ran && ok);
        }
        assertEq(address(fund).balance, fundBal, "the fund paid nothing");
        assertEq(address(clock).balance, clockBal - 3 * GAS * TINYBAR_PER_GAS, "the clock paid every tick");
        assertEq(fund.bookTusd(), bt);
        assertEq(fund.bookHbar(), bh);
        assertGe(address(fund).balance, fund.bookHbar() + fund.idleHbar() + fund.exitHbar(), "I-SOLV HBAR");
    }

    function test_PC_H7_a_clock_with_zero_hbar_stops_and_books_stay_intact() public {
        _bindOpen(0);
        _fundBook(0, 10e6);
        _start(clock);
        vm.deal(address(clock), 0);
        Snapshot memory s0 = _books3();
        (bool ran,) = _fire(0, 1);
        assertFalse(ran, "HSS does not run a schedule its payer cannot pay");
        assertEq(hss.count(), 1, "the loop stopped");
        Snapshot memory s1 = _books3();
        assertEq(keccak256(abi.encode(s0)), keccak256(abi.encode(s1)), "books intact");
        // anyone's checkpoint still runs
        fund.checkpoint();
        assertEq(fund.lastCheck(), vm.getBlockTimestamp());
    }

    struct Snapshot {
        uint256 bt;
        uint256 bh;
        uint256 shares;
        uint256 bal;
        uint256 tbal;
    }

    function _books3() internal view returns (Snapshot memory) {
        return Snapshot(
            fund.bookTusd(), fund.bookHbar(), fund.totalShares(), address(fund).balance, tusd.balanceOf(address(fund))
        );
    }

    function _emitted(bytes32 topic) internal returns (bool) {
        Vm.Log[] memory l = vm.getRecordedLogs();
        for (uint256 i; i < l.length; ++i) {
            if (l[i].topics.length > 0 && l[i].topics[0] == topic) return true;
        }
        return false;
    }
}
