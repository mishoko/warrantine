// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Vm} from "forge-std/Vm.sol";
import {HederaBase, IFeed} from "../HederaBase.sol";
import {WarrantCore} from "../../../src/WarrantCore.sol";
import {WarrantFund} from "../../../src/hedera/WarrantFund.sol";
import {HederaWarrant} from "../../../src/hedera/HederaWarrant.sol";
import {Book} from "../../../src/hedera/IHedera.sol";
import {IIdentityRegistry, IValidationRegistry} from "../../../src/interfaces/IERC8004.sol";

/// @dev Failure injection: a Validation registry that burns every unit of gas it is given (etched only after bind).
contract LatchBurner {
    fallback() external payable {
        assembly {
            invalid()
        }
    }
}

/// @dev Measurement only: records the gas it receives in a fixed slot, then succeeds (etched only after bind).
contract LatchGasProbe {
    fallback() external payable {
        assembly {
            sstore(0x5ea15ea1, gas())
        }
    }
}

/// @dev A Validation registry whose `validationResponse` costs `BURN` more gas than the real one: it burns, then runs
///      the real registry's code (copied to IMPL) in the registry's own storage. Models a record that needs more than
///      the floor G_REC, so only a richer retry cures it.
contract LatchHeavyValidation {
    address internal immutable IMPL;
    uint256 internal immutable BURN;

    constructor(address impl, uint256 burn) {
        (IMPL, BURN) = (impl, burn);
    }

    fallback() external payable {
        if (msg.sig == IValidationRegistry.validationResponse.selector) {
            uint256 g0 = gasleft();
            while (g0 - gasleft() < BURN) {}
        }
        (bool ok, bytes memory r) = IMPL.delegatecall(msg.data);
        assembly {
            if iszero(ok) { revert(add(r, 0x20), mload(r)) }
            return(add(r, 0x20), mload(r))
        }
    }
}

/// @notice The Hedera latch, quarantine and status cells of spec §4.3 GH1 items 6-10 and 14 (§9.1: A15/V-S analogue,
///         H12 heartbeat half, H13 trade half, H15, H16 for quarantine, T-Q Hedera, every call order, LATE 8a, the open
///         latches, status item 10), on the 296 fork with the real Identity and Validation registries and the real
///         feed. Shares come from the harness (harness; re-run on the real checkpoint at GF). Expected behaviour is
///         derived from the spec; the LATE formula and the call-order model below are written here, not read back.
contract HederaLatchTest is HederaBase {
    uint256 internal constant HB = 6 hours; // _policy().heartbeat
    uint256 internal constant HEDERA_TX_GAS = 15_000_000;
    bytes32 internal constant PROBE_SLOT = bytes32(uint256(0x5ea15ea1));
    address internal STRANGER = makeAddr("stranger");
    address internal NEW_OWNER = makeAddr("new-owner");

    uint8 internal constant R_MHB = 13;
    uint8 internal constant R_UNLATCHED = 14;
    uint8 internal constant R_ENDED = 15;
    uint8 internal constant R_STALE_CHECK = 17;

    uint256 internal t0; // bind = fund time of book 0

    // ------------------------------------------------------------------ helpers

    /// @notice Book 0 filed, bound, opened and funded at one timestamp (so lastHeartbeat == bindTime == t0).
    function _live() internal returns (bytes32 rh) {
        rh = _bindOpen(0);
        _fundBook(0, 10e6);
        t0 = vm.getBlockTimestamp();
        assertEq(_book(0).lastHeartbeat, t0, "fixture: minted at bind");
    }

    /// @dev Every state but a latched quarantine reports `since` = the bind block (item 10; gh1-fix r1 f1).
    function _assertSinceBind(string memory m) internal view {
        (,, uint64 since) = hw.status(ids[0]);
        uint64 bb = hw.terms(ids[0]).bindBlock;
        assertTrue(bb != 0, "fixture: bound");
        assertEq(since, bb, string.concat(m, ": since is the bind block"));
    }

    function _late() internal {
        vm.warp(t0 + HB + 1);
        vm.roll(vm.getBlockNumber() + 1);
    }

    function _reset() internal {
        vm.prank(CURATOR[0]);
        IDENTITY.unsetAgentWallet(ids[0]);
    }

    function _transferNft() internal {
        vm.prank(CURATOR[0]);
        IDENTITY.transferFrom(CURATOR[0], NEW_OWNER, ids[0]);
    }

    function _q() internal {
        vm.prank(STRANGER);
        hw.quarantine(ids[0]);
    }

    function _count(Vm.Log[] memory logs, address emitter, bytes32 topic) internal pure returns (uint256 n) {
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].emitter != emitter) continue;
            if (topic == bytes32(0) || (logs[i].topics.length > 0 && logs[i].topics[0] == topic)) ++n;
        }
    }

    function _validationLogs(Vm.Log[] memory logs) internal view returns (uint256) {
        return _count(logs, address(VALIDATION), bytes32(0));
    }

    function _assertNoResponse(bytes32 rh) internal view {
        (address validator, uint256 aid, uint8 resp, bytes32 h, string memory tag,) = VALIDATION.getValidationStatus(rh);
        assertEq(validator, address(hw), "the request names the warrant");
        assertEq(aid, ids[0]);
        assertEq(resp, 0);
        assertEq(h, bytes32(0), "no response hash: no response");
        assertEq(bytes(tag).length, 0, "no tag: no response");
        assertFalse(hw.responded(rh), "responded is clear");
    }

    function _assertZero(bytes32 rh) internal view {
        Book memory b = _book(0);
        (address validator, uint256 aid, uint8 resp, bytes32 h, string memory tag,) = VALIDATION.getValidationStatus(rh);
        assertEq(validator, address(hw));
        assertEq(aid, ids[0]);
        assertEq(resp, 0, "the terminal 0");
        assertTrue(b.qBlock != 0, "a 0 only behind a latch");
        assertEq(h, keccak256(abi.encode(ids[0], address(fund), b.qReason, b.qBlock)), "responseHash (item 9)");
        assertEq(tag, "warrant:v1");
        assertTrue(hw.responded(rh));
    }

    function _assertStatus(WarrantCore.Status es, uint8 er, string memory m) internal view {
        (WarrantCore.Status s, uint8 r) = _status(0);
        assertEq(uint8(s), uint8(es), m);
        assertEq(r, er, m);
    }

    function _etchIdentityDown() internal returns (bytes memory orig) {
        orig = address(IDENTITY).code;
        vm.etch(address(IDENTITY), hex"60006000fd"); // revert(0, 0)
    }

    function _mockValidationDown() internal {
        vm.mockCallRevert(
            address(VALIDATION), abi.encodeWithSelector(IValidationRegistry.validationResponse.selector), "down"
        );
    }

    // ================================================================== A15 / V-S analogue

    function test_A15_void_by_wallet_reset_alone_is_not_breached() public {
        bytes32 rh = _live();
        vm.warp(t0 + 1 hours);
        _reset();
        vm.recordLogs();
        vm.expectRevert(HederaWarrant.NotBreached.selector);
        _q();
        assertEq(_validationLogs(vm.getRecordedLogs()), 0, "no 0 for a VOID alone");
        _assertNoResponse(rh);
        // also once the VOID is latched, and long after (the frozen 8a terms keep it not LATE)
        fund.latchVoid(ids[0]);
        assertGt(_book(0).voidAt, 0);
        vm.warp(t0 + 20 hours);
        vm.expectRevert(HederaWarrant.NotBreached.selector);
        _q();
        _assertNoResponse(rh);
        _assertStatus(WarrantCore.Status.VOID, WarrantCore.R_VOID_WALLET, "VOID, not QUARANTINED");
    }

    function test_A15_void_by_nft_transfer_alone_is_not_breached() public {
        bytes32 rh = _live();
        vm.warp(t0 + 1 hours);
        _transferNft();
        vm.recordLogs();
        vm.expectRevert(HederaWarrant.NotBreached.selector);
        _q();
        assertEq(_validationLogs(vm.getRecordedLogs()), 0);
        _assertNoResponse(rh);
        _assertStatus(WarrantCore.Status.VOID, WarrantCore.R_VOID_OWNER, "VOID by owner");
    }

    function test_PC_A15_void_then_late_writes_exactly_one_zero() public {
        bytes32 rh = _live();
        vm.warp(t0 + 1 hours);
        _reset(); // live VOID, not latched: the curator can no longer heartbeat
        vm.expectRevert(WarrantFund.Void.selector);
        _heartbeat(0);
        _late(); // the book goes late while VOID; the VOID latch is taken now, after the deadline
        vm.recordLogs();
        _q();
        Vm.Log[] memory logs = vm.getRecordedLogs();
        assertEq(_validationLogs(logs), 1, "exactly one 0");
        Book memory b = _book(0);
        assertTrue(b.voidShares, "voidShares");
        assertGt(b.voidAt, uint64(t0 + HB), "voidAt > ref + HEARTBEAT");
        assertEq(b.qReason, R_MHB);
        _assertZero(rh);
        vm.recordLogs();
        _q();
        assertEq(_validationLogs(vm.getRecordedLogs()), 0, "still one");
    }

    function test_PC_A15_void_by_transfer_then_late_writes_exactly_one_zero() public {
        bytes32 rh = _live();
        vm.warp(t0 + 1 hours);
        _transferNft();
        _late();
        vm.recordLogs();
        _q();
        assertEq(_validationLogs(vm.getRecordedLogs()), 1);
        _assertZero(rh);
        assertEq(_book(0).voidReason, WarrantCore.R_VOID_OWNER);
    }

    function test_PC_A15_late_then_void_writes_exactly_one_zero() public {
        bytes32 rh = _live();
        _late();
        _reset();
        vm.recordLogs();
        _q();
        assertEq(_validationLogs(vm.getRecordedLogs()), 1, "exactly one 0");
        _assertZero(rh);
        assertGt(_book(0).voidAt, 0, "the VOID latch was taken too");
    }

    function test_PC_A15_late_latched_then_void_writes_exactly_one_zero() public {
        bytes32 rh = _live();
        _late();
        fund.latchMissedHeartbeat(ids[0]);
        vm.warp(vm.getBlockTimestamp() + 1 hours);
        _reset();
        vm.recordLogs();
        _q();
        assertEq(_validationLogs(vm.getRecordedLogs()), 1);
        _assertZero(rh);
    }

    // ================================================================== H12 (heartbeat-path half)

    function test_H12_no_latch_at_or_after_end() public {
        bytes32 rh = _live();
        // late since t0+HB, nobody acted; at END no latch can be taken any more
        for (uint256 k; k < 2; ++k) {
            vm.warp(k == 0 ? END : END + 5 hours);
            assertFalse(fund.isLate(ids[0]), "not LATE at/after END");
            vm.expectRevert(WarrantFund.Ended.selector);
            _heartbeat(0);
            vm.expectRevert(WarrantFund.Ended.selector);
            _trade(0, BUY, 1e6);
            vm.expectRevert(WarrantFund.NotLate.selector);
            fund.latchMissedHeartbeat(ids[0]);
            vm.expectRevert(HederaWarrant.NotBreached.selector);
            _q();
            assertEq(_book(0).qBlock, 0, "no latch after END");
            _assertNoResponse(rh);
            _assertStatus(WarrantCore.Status.LAPSED, R_ENDED, "LAPSED/ENDED");
        }
    }

    function test_H12_no_latch_at_zero_shares() public {
        bytes32 rh = _bindOpen(0);
        t0 = vm.getBlockTimestamp();
        vm.warp(t0 + HB + 1 hours);
        assertFalse(fund.isLate(ids[0]), "0 shares: never LATE");
        vm.expectRevert(WarrantFund.NotLate.selector);
        fund.latchMissedHeartbeat(ids[0]);
        vm.expectRevert(HederaWarrant.NotBreached.selector);
        _q();
        _heartbeat(0); // no latch: it raises
        Book memory b = _book(0);
        assertEq(b.qBlock, 0, "no latch at 0 shares");
        assertEq(b.lastHeartbeat, vm.getBlockTimestamp(), "the heartbeat raised");
        _assertNoResponse(rh);
    }

    function test_H12_no_latch_right_after_bind() public {
        bytes32 rh = _live();
        vm.expectRevert(HederaWarrant.NotBreached.selector);
        _q();
        vm.expectRevert(WarrantFund.NotLate.selector);
        fund.latchMissedHeartbeat(ids[0]);
        _assertNoResponse(rh);
    }

    function test_H12_book_funded_after_heartbeat_window_is_not_late_until_it_is() public {
        bytes32 rh = _bindOpen(0);
        uint256 bt = vm.getBlockTimestamp();
        vm.warp(bt + HB + 4 hours); // funded 10 h after bind
        _fundBook(0, 10e6);
        uint256 tf = vm.getBlockTimestamp();
        assertEq(_book(0).lastHeartbeat, tf, "_mint raises lastHeartbeat on 0 -> >0");
        assertFalse(fund.isLate(ids[0]), "not LATE on funding");
        vm.expectRevert(WarrantFund.NotLate.selector);
        fund.latchMissedHeartbeat(ids[0]);
        vm.expectRevert(HederaWarrant.NotBreached.selector);
        _q();
        vm.warp(tf + HB); // exactly HEARTBEAT: not yet (now > ref + HEARTBEAT)
        assertFalse(fund.isLate(ids[0]));
        vm.expectRevert(WarrantFund.NotLate.selector);
        fund.latchMissedHeartbeat(ids[0]);
        // PC: one second later it is actually late, and latches
        vm.warp(tf + HB + 1);
        assertTrue(fund.isLate(ids[0]));
        _q();
        _assertZero(rh);
    }

    function test_PC_H12_late_book_latches_through_heartbeat() public {
        _live();
        _late();
        vm.recordLogs();
        _heartbeat(0); // no revert: a revert would undo the latch
        assertEq(_count(vm.getRecordedLogs(), address(fund), WarrantFund.Latched.selector), 1);
        Book memory b = _book(0);
        assertEq(b.qReason, R_MHB);
        assertEq(b.qBlock, vm.getBlockNumber());
        assertEq(b.lastHeartbeat, t0, "not raised");
    }

    function test_PC_H12_late_book_latches_through_trade() public {
        _live();
        _late();
        uint256 out = _trade(0, BUY, 1e6);
        assertEq(out, 0, "no fill");
        Book memory b = _book(0);
        assertEq(b.qReason, R_MHB);
        assertTrue(b.qBlock != 0);
        assertEq(b.tusd, 10e6, "nothing traded");
        assertEq(b.hbar, 0);
        assertEq(b.lastHeartbeat, t0);
        assertEq(b.lastTrade, 0);
    }

    function test_PC_H12_late_book_latches_through_latchMissedHeartbeat() public {
        _live();
        _late();
        vm.prank(STRANGER);
        fund.latchMissedHeartbeat(ids[0]);
        Book memory b = _book(0);
        assertEq(b.qReason, R_MHB);
        assertEq(b.qBlock, vm.getBlockNumber());
        _assertStatus(WarrantCore.Status.QUARANTINED, R_MHB, "latched");
    }

    // ================================================================== H13 (trade half)

    function test_H13_latch_alone_stops_trade_and_heartbeat_while_record_pending() public {
        bytes32 rh = _live();
        _late();
        _mockValidationDown();
        vm.recordLogs();
        _q();
        assertEq(_count(vm.getRecordedLogs(), address(hw), HederaWarrant.RecordPending.selector), 1, "pending");
        assertFalse(hw.responded(rh));
        assertTrue(_book(0).qBlock != 0, "latched");
        vm.warp(vm.getBlockTimestamp() + 1 hours);
        vm.expectRevert(WarrantFund.IsLatched.selector);
        _trade(0, BUY, 1e6);
        vm.expectRevert(WarrantFund.IsLatched.selector);
        _trade(0, SELL, 0);
        vm.expectRevert(WarrantFund.IsLatched.selector);
        _heartbeat(0);
        assertEq(_book(0).lastHeartbeat, t0);
    }

    function test_H13_mhb_latch_without_record_stops_trade() public {
        _live();
        _late();
        fund.latchMissedHeartbeat(ids[0]);
        vm.expectRevert(WarrantFund.IsLatched.selector);
        _trade(0, BUY, 1e6);
        vm.expectRevert(WarrantFund.IsLatched.selector);
        _heartbeat(0);
    }

    /// @dev The wallet change is mocked and then cleared, because the fork cannot restore a bound wallet without the
    ///      agent wallet's signature: this isolates the VOID LATCH from the live VOID read.
    function test_H13_void_latch_alone_stops_trade() public {
        _live();
        vm.mockCall(
            address(IDENTITY), abi.encodeCall(IIdentityRegistry.getAgentWallet, (ids[0])), abi.encode(STRANGER)
        );
        fund.latchVoid(ids[0]);
        vm.clearMockedCalls();
        assertGt(_book(0).voidAt, 0);
        vm.expectRevert(WarrantFund.IsLatched.selector);
        _trade(0, BUY, 1e6);
        vm.expectRevert(WarrantFund.IsLatched.selector);
        _heartbeat(0);
    }

    function test_PC_H13_unlatched_book_trades() public {
        _live();
        uint256 out = _trade(0, BUY, 1e6);
        assertGt(out, 0, "filled");
        assertEq(_book(0).tusd, 9e6);
    }

    // ================================================================== H15

    function test_H15_late_heartbeat_latches_and_does_not_raise() public {
        _live();
        _late();
        _heartbeat(0); // returns, no revert
        Book memory b = _book(0);
        assertEq(b.qReason, R_MHB);
        assertEq(b.lastHeartbeat, t0, "lastHeartbeat not raised");
        _assertStatus(WarrantCore.Status.QUARANTINED, R_MHB, "the deadline is not erased");
    }

    function test_H15_heartbeat_after_wallet_reset_reverts_void() public {
        _live();
        vm.warp(t0 + 1 hours);
        _reset();
        vm.expectRevert(WarrantFund.Void.selector);
        _heartbeat(0);
        assertEq(_book(0).lastHeartbeat, t0);
    }

    function test_H15_heartbeat_after_nft_transfer_reverts_void() public {
        _live();
        vm.warp(t0 + 1 hours);
        _transferNft();
        vm.expectRevert(WarrantFund.Void.selector);
        _heartbeat(0);
    }

    function test_H15_heartbeat_after_void_latch_reverts() public {
        _live();
        vm.warp(t0 + 1 hours);
        _reset();
        fund.latchVoid(ids[0]);
        uint64 va = _book(0).voidAt;
        vm.warp(t0 + 2 hours);
        vm.expectRevert(WarrantFund.Void.selector);
        _heartbeat(0);
        assertLe(_book(0).lastHeartbeat, va, "lastHeartbeat never passes voidAt");
    }

    function test_PC_H15_on_time_heartbeat_raises() public {
        _live();
        vm.warp(t0 + HB); // exactly on the deadline: on time
        _heartbeat(0);
        Book memory b = _book(0);
        assertEq(b.lastHeartbeat, vm.getBlockTimestamp(), "raised");
        assertEq(b.qBlock, 0);
        vm.warp(vm.getBlockTimestamp() + HB);
        _heartbeat(0);
        assertEq(_book(0).lastHeartbeat, vm.getBlockTimestamp());
    }

    // ================================================================== T-Q (Hedera)

    function test_TQ_terminal_zero_is_idempotent() public {
        bytes32 rh = _live();
        _late();
        vm.recordLogs();
        _q();
        Vm.Log[] memory logs = vm.getRecordedLogs();
        assertEq(_validationLogs(logs), 1);
        assertEq(_count(logs, address(hw), HederaWarrant.Recorded.selector), 1);
        _assertZero(rh);
        Book memory b1 = _book(0);
        (,,,,, uint256 lu1) = VALIDATION.getValidationStatus(rh);
        for (uint256 k; k < 3; ++k) {
            vm.warp(vm.getBlockTimestamp() + (k == 2 ? END : 1 hours)); // the last retry is after END
            vm.roll(vm.getBlockNumber() + 5);
            vm.recordLogs();
            _q();
            logs = vm.getRecordedLogs();
            assertEq(_validationLogs(logs), 0, "nothing new");
            assertEq(_count(logs, address(hw), bytes32(0)), 0, "no Recorded/RecordPending");
        }
        Book memory b2 = _book(0);
        assertEq(b2.qBlock, b1.qBlock);
        assertEq(b2.qReason, b1.qReason);
        (,,,,, uint256 lu2) = VALIDATION.getValidationStatus(rh);
        assertEq(lu2, lu1, "the response is not rewritten");
    }

    function test_TQ_callee_failure_is_pending_then_retry_records_once() public {
        bytes32 rh = _live();
        _late();
        _mockValidationDown();
        vm.recordLogs();
        _q();
        Vm.Log[] memory logs = vm.getRecordedLogs();
        assertEq(_count(logs, address(hw), HederaWarrant.RecordPending.selector), 1, "RecordPending");
        assertEq(_count(logs, address(hw), HederaWarrant.Recorded.selector), 0);
        assertFalse(hw.responded(rh), "responded cleared");
        Book memory b = _book(0);
        assertEq(b.qReason, R_MHB, "the latch persists");
        vm.clearMockedCalls();
        _assertNoResponse(rh);
        vm.recordLogs();
        _q();
        logs = vm.getRecordedLogs();
        assertEq(_count(logs, address(hw), HederaWarrant.Recorded.selector), 1, "Recorded once");
        assertEq(_validationLogs(logs), 1);
        _assertZero(rh);
        assertEq(_book(0).qBlock, b.qBlock, "the latch did not move");
        vm.recordLogs();
        _q();
        assertEq(_validationLogs(vm.getRecordedLogs()), 0);
    }

    function test_TQ_pending_retry_after_end_records() public {
        bytes32 rh = _live();
        _late();
        _mockValidationDown();
        _q();
        assertFalse(hw.responded(rh));
        vm.clearMockedCalls();
        vm.warp(END + 1 hours);
        _q(); // once latched, a retry works at any time (item 9.2)
        _assertZero(rh);
    }

    function _bisectMin(bytes memory call_, uint256 lo, uint256 hi) internal returns (uint256) {
        while (hi - lo > 1) {
            uint256 mid = (lo + hi) / 2;
            uint256 snap = vm.snapshotState();
            (bool ok,) = address(hw).call{gas: mid}(call_);
            vm.revertToState(snap);
            if (ok) hi = mid;
            else lo = mid;
        }
        return hi;
    }

    function _sweepOne(uint256 g, bytes memory call_, bytes32 rh, uint256 gMin) internal returns (bool ok) {
        uint256 snap = vm.snapshotState();
        vm.recordLogs();
        bytes memory ret;
        (ok, ret) = address(hw).call{gas: g}(call_);
        Vm.Log[] memory logs = vm.getRecordedLogs();
        assertEq(_count(logs, address(hw), HederaWarrant.RecordPending.selector), 0, "pending at a caller's gas");
        if (ok) {
            assertTrue(hw.responded(rh), "a success records");
            assertEq(_validationLogs(logs), 1, "one 0");
            assertTrue(_book(0).qBlock != 0);
        } else {
            assertEq(_validationLogs(logs), 0);
        }
        if (g >= gMin) {
            assertTrue(ok, "no GasGuard (or other revert) above the threshold");
        }
        if (!ok && g + 1 == gMin) {
            assertEq(bytes4(ret), WarrantCore.GasGuard.selector, "the threshold is the guard");
        }
        vm.revertToState(snap);
    }

    function test_TQ_gas_sweep_reverts_or_records_up_to_15M() public {
        bytes32 rh = _live();
        _late();
        bytes memory call_ = abi.encodeCall(HederaWarrant.quarantine, (ids[0]));
        uint256 snap = vm.snapshotState();
        (bool okHi,) = address(hw).call{gas: HEDERA_TX_GAS}(call_);
        vm.revertToState(snap);
        assertTrue(okHi, "15M records");
        uint256 gMin = _bisectMin(call_, 30_000, HEDERA_TX_GAS);
        emit log_named_uint("quarantine threshold gas", gMin);
        // single-gas resolution around the threshold
        for (uint256 g = gMin - 300; g <= gMin + 300; ++g) {
            _sweepOne(g, call_, rh, gMin);
        }
        // coarse from far below to 400k above, then geometric to 15M
        for (uint256 g = gMin > 200_000 ? gMin - 200_000 : 30_000; g < gMin + 400_000; g += 997) {
            _sweepOne(g, call_, rh, gMin);
        }
        for (uint256 g = gMin + 400_000; g < HEDERA_TX_GAS; g = g * 11 / 10) {
            _sweepOne(g, call_, rh, gMin);
        }
        _sweepOne(HEDERA_TX_GAS, call_, rh, gMin);
        // PC: an honest default call records
        _q();
        _assertZero(rh);
    }

    /// @notice The gas between quarantine's gasleft() read and writeZero's guard (X), measured on the fork.
    ///         g_read(g) = g - k, with k found from what the probe callee receives in the forwarding regime
    ///         (cap = (g_read - G_POST - C_FRAME)*63/64). The guard boundary in the floor regime is
    ///         g_read - X = G_REC*64/63 + G_POST, so X = gMin - k - (G_REC*64/63 + G_POST).
    function test_TQ_C_FRAME_covers_twice_the_measured_frame() public {
        _live();
        _late();
        bytes memory call_ = abi.encodeCall(HederaWarrant.quarantine, (ids[0]));
        uint256 k1 = 2_000_000 - _gRead(2_000_000, call_);
        uint256 k2 = 9_000_000 - _gRead(9_000_000, call_);
        assertApproxEqAbs(k1, k2, 2, "the pre-read cost does not depend on the gas limit");
        uint256 gMin = _bisectMin(call_, 30_000, HEDERA_TX_GAS);
        uint256 boundary = G_REC * 64 / 63 + G_POST;
        uint256 gReadAtMin = gMin - k1;
        assertLt(gReadAtMin, G_REC * 64 / 63 + G_POST + C_FRAME, "the threshold lies in the floor regime");
        uint256 x = gReadAtMin - boundary;
        uint256 xConservative = x + 150; // the probe's own prelude and the 63/64 floor make k an over-estimate
        emit log_named_uint("k (gas before the read)", k1);
        emit log_named_uint("threshold gas", gMin);
        emit log_named_uint("measured frame X", x);
        emit log_named_uint("X conservative", xConservative);
        emit log_named_uint("C_FRAME", C_FRAME);
        assertGe(C_FRAME, 2 * xConservative, "C_FRAME >= 2x the measured frame");
        // the guard is what fails one gas below
        uint256 snap = vm.snapshotState();
        (bool ok, bytes memory ret) = address(hw).call{gas: gMin - 1}(call_);
        vm.revertToState(snap);
        assertFalse(ok);
        assertEq(bytes4(ret), WarrantCore.GasGuard.selector);
    }

    function _gRead(uint256 g, bytes memory call_) internal returns (uint256) {
        uint256 snap = vm.snapshotState();
        bytes memory probe = address(new LatchGasProbe()).code;
        bytes memory orig = address(VALIDATION).code;
        vm.etch(address(VALIDATION), probe);
        (bool ok,) = address(hw).call{gas: g}(call_);
        uint256 seen = uint256(vm.load(address(VALIDATION), PROBE_SLOT));
        vm.etch(address(VALIDATION), orig);
        vm.revertToState(snap);
        assertTrue(ok, "probe run records");
        assertGt(seen, G_REC, "forwarding regime");
        // the callee received cap = floor((g_read - G_POST - C_FRAME) * 63 / 64) >= seen
        return seen * 64 / 63 + G_POST + C_FRAME;
    }

    function test_TQ_richer_retry_cures_pending_record() public {
        bytes32 rh = _live();
        _late();
        bytes memory call_ = abi.encodeCall(HederaWarrant.quarantine, (ids[0]));
        uint256 gMin = _bisectMin(call_, 30_000, HEDERA_TX_GAS); // the guard threshold, honest registry
        // a registry whose record costs more than the floor G_REC (etched after bind)
        address copy = makeAddr("validation-copy");
        bytes memory orig = address(VALIDATION).code;
        vm.etch(copy, orig);
        vm.etch(address(VALIDATION), address(new LatchHeavyValidation(copy, 2 * G_REC)).code);
        vm.recordLogs();
        (bool ok,) = address(hw).call{gas: gMin}(call_); // the floor regime: cap = G_REC
        assertTrue(ok, "the latch is kept");
        assertEq(_count(vm.getRecordedLogs(), address(hw), HederaWarrant.RecordPending.selector), 1, "pending");
        assertFalse(hw.responded(rh));
        assertTrue(_book(0).qBlock != 0, "latched");
        // PC: the richer retry
        vm.recordLogs();
        (ok,) = address(hw).call{gas: HEDERA_TX_GAS}(call_);
        assertTrue(ok);
        Vm.Log[] memory logs = vm.getRecordedLogs();
        assertEq(_count(logs, address(hw), HederaWarrant.Recorded.selector), 1, "cured");
        vm.etch(address(VALIDATION), orig);
        _assertZero(rh);
    }

    // ================================================================== H16 for quarantine

    function test_H16_identity_outage_quarantine_latches_and_records() public {
        bytes32 rh = _live();
        vm.warp(t0 + 1 hours);
        _reset(); // undetectable during the outage below (disclosed)
        _late();
        bytes memory orig = _etchIdentityDown();
        fund.latchVoid(ids[0]);
        assertEq(_book(0).voidAt, 0, "an outage latches no VOID");
        _assertStatus(WarrantCore.Status.QUARANTINED, R_UNLATCHED, "LATE shows during an outage");
        vm.recordLogs();
        _q();
        assertEq(_validationLogs(vm.getRecordedLogs()), 1);
        assertEq(_book(0).voidAt, 0, "still no VOID latch");
        vm.etch(address(IDENTITY), orig);
        _assertZero(rh);
    }

    function test_H16_burning_validation_is_pending_and_latch_persists() public {
        bytes32 rh = _live();
        _late();
        bytes memory orig = address(VALIDATION).code;
        vm.etch(address(VALIDATION), address(new LatchBurner()).code); // after the request is filed and bound
        vm.recordLogs();
        vm.prank(STRANGER);
        hw.quarantine{gas: HEDERA_TX_GAS}(ids[0]);
        assertEq(_count(vm.getRecordedLogs(), address(hw), HederaWarrant.RecordPending.selector), 1);
        assertFalse(hw.responded(rh));
        assertEq(_book(0).qReason, R_MHB, "the latch persists");
        vm.prank(STRANGER);
        hw.quarantine{gas: 1_000_000}(ids[0]); // a smaller burn: still pending, never a revert
        assertFalse(hw.responded(rh));
        // PC: honest callee again, anyone's retry records
        vm.etch(address(VALIDATION), orig);
        _q();
        _assertZero(rh);
    }

    function test_H16_reverting_validation_is_pending_and_latch_persists() public {
        bytes32 rh = _live();
        _late();
        _mockValidationDown();
        _q();
        assertFalse(hw.responded(rh));
        assertTrue(_book(0).qBlock != 0);
        vm.clearMockedCalls();
        _q();
        _assertZero(rh);
    }

    function test_PC_H16_honest_callees_record() public {
        bytes32 rh = _live();
        _late();
        vm.recordLogs();
        _q();
        assertEq(_count(vm.getRecordedLogs(), address(hw), HederaWarrant.Recorded.selector), 1);
        _assertZero(rh);
    }

    // ================================================================== open latches (8b, 8c)

    function test_OL_latchVoid_noop_on_unbound_and_never_reverts() public {
        vm.prank(STRANGER);
        fund.latchVoid(ids[1]); // never bound
        assertEq(fund.book(ids[1]).voidAt, 0);
        fund.latchVoid(424242); // not an agent
        // bound, not VOID: no-op
        _live();
        fund.latchVoid(ids[0]);
        assertEq(_book(0).voidAt, 0);
    }

    function test_OL_latchVoid_noop_on_already_latched() public {
        _live();
        vm.warp(t0 + 1 hours);
        _reset();
        fund.latchVoid(ids[0]);
        Book memory b1 = _book(0);
        assertEq(b1.voidAt, vm.getBlockTimestamp());
        vm.warp(t0 + 9 hours);
        _transferNft(); // a second change does not move the latch
        vm.prank(STRANGER);
        fund.latchVoid(ids[0]);
        Book memory b2 = _book(0);
        assertEq(b2.voidAt, b1.voidAt, "voidAt frozen");
        assertEq(b2.voidReason, b1.voidReason);
        assertEq(b2.voidShares, b1.voidShares);
        assertEq(b2.voidAnswer, b1.voidAnswer);
    }

    function test_OL_latchVoid_runs_at_and_after_end() public {
        _live();
        vm.warp(END);
        _reset();
        fund.latchVoid(ids[0]);
        assertEq(_book(0).voidAt, END, "VOID latches at END");
        _assertStatus(WarrantCore.Status.VOID, WarrantCore.R_VOID_WALLET, "VOID outranks ENDED");
    }

    function test_OL_latchVoid_runs_after_end_by_transfer() public {
        _live();
        vm.warp(END + 3 hours);
        _transferNft();
        fund.latchVoid(ids[0]);
        assertEq(_book(0).voidAt, END + 3 hours);
        assertEq(_book(0).voidReason, WarrantCore.R_VOID_OWNER);
    }

    function test_OL_latchMissedHeartbeat_reverts_when_not_late() public {
        _live();
        vm.warp(t0 + HB);
        vm.expectRevert(WarrantFund.NotLate.selector);
        fund.latchMissedHeartbeat(ids[0]);
    }

    function test_OL_latchMissedHeartbeat_reverts_after_end() public {
        _live();
        vm.warp(END);
        vm.expectRevert(WarrantFund.NotLate.selector);
        fund.latchMissedHeartbeat(ids[0]);
    }

    function test_OL_latchMissedHeartbeat_reverts_when_already_latched() public {
        _live();
        _late();
        fund.latchMissedHeartbeat(ids[0]);
        uint64 qb = _book(0).qBlock;
        vm.roll(vm.getBlockNumber() + 3);
        vm.expectRevert(WarrantFund.NotLate.selector);
        fund.latchMissedHeartbeat(ids[0]);
        assertEq(_book(0).qBlock, qb);
    }

    function test_OL_latchMissedHeartbeat_on_void_latched_late_book() public {
        // 8c runs _latchVoid first: a VOID taken after the deadline is LATE and latches
        _live();
        vm.warp(t0 + 1 hours);
        _reset();
        _late();
        fund.latchMissedHeartbeat(ids[0]);
        Book memory b = _book(0);
        assertGt(b.voidAt, 0);
        assertEq(b.qReason, R_MHB);
    }

    function test_OL_failed_identity_read_latches_nothing() public {
        _live();
        vm.warp(t0 + 1 hours);
        _reset();
        bytes memory orig = _etchIdentityDown();
        fund.latchVoid(ids[0]);
        assertEq(_book(0).voidAt, 0, "a failed Identity read latches nothing");
        vm.expectRevert(WarrantFund.NotLate.selector);
        fund.latchMissedHeartbeat(ids[0]);
        assertEq(_book(0).voidAt, 0);
        _assertStatus(WarrantCore.Status.STALE, WarrantCore.R_IDENTITY_UNKNOWN, "outage");
        // PC: the registry back, the VOID latches
        vm.etch(address(IDENTITY), orig);
        fund.latchVoid(ids[0]);
        assertEq(_book(0).voidAt, vm.getBlockTimestamp());
    }

    // ================================================================== status, item 10's order

    function test_ST_unbound() public view {
        (WarrantCore.Status s, uint8 r) = _status(1);
        assertEq(uint8(s), uint8(WarrantCore.Status.UNBOUND));
        assertEq(r, 0);
    }

    function test_ST_latched_quarantined() public {
        _live();
        _late();
        fund.latchMissedHeartbeat(ids[0]);
        (WarrantCore.Status s, uint8 r, uint64 since) = hw.status(ids[0]);
        assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED));
        assertEq(r, R_MHB);
        assertEq(since, _book(0).qBlock);
        // outranks a later VOID, END and staleness
        _reset();
        fund.latchVoid(ids[0]);
        vm.warp(END + 1 days);
        _assertStatus(WarrantCore.Status.QUARANTINED, R_MHB, "a latched quarantine never changes");
    }

    function test_ST_unlatched_heartbeat_before_end_while_late() public {
        _live();
        _late();
        _assertStatus(WarrantCore.Status.QUARANTINED, R_UNLATCHED, "shown before anyone latches it");
        _assertSinceBind("unlatched heartbeat");
        vm.warp(END - 1);
        _assertStatus(WarrantCore.Status.QUARANTINED, R_UNLATCHED, "until END");
    }

    function test_ST_live_unlatched_void_judged_as_if_latched_now() public {
        _live();
        vm.warp(t0 + 1 hours);
        _reset();
        _assertStatus(WarrantCore.Status.VOID, WarrantCore.R_VOID_WALLET, "not late: VOID");
        _late();
        // voidAt = now > ref + HEARTBEAT, voidShares: LATE
        _assertStatus(WarrantCore.Status.QUARANTINED, R_UNLATCHED, "live VOID judged now");
    }

    function test_ST_void_latched() public {
        _live();
        vm.mockCall(
            address(IDENTITY), abi.encodeCall(IIdentityRegistry.getAgentWallet, (ids[0])), abi.encode(STRANGER)
        );
        fund.latchVoid(ids[0]);
        vm.clearMockedCalls(); // the live read agrees with bind again: only the latch remains
        _assertStatus(WarrantCore.Status.VOID, WarrantCore.R_VOID_WALLET, "VOID latched");
        _assertSinceBind("VOID latched");
        // a VOID latched before the deadline is never LATE, however long after
        vm.warp(t0 + 20 hours);
        _assertStatus(WarrantCore.Status.VOID, WarrantCore.R_VOID_WALLET, "VOID latched, frozen terms");
    }

    function test_ST_void_live() public {
        _live();
        vm.warp(t0 + 1 hours);
        _transferNft();
        _assertStatus(WarrantCore.Status.VOID, WarrantCore.R_VOID_OWNER, "VOID live (owner)");
        _assertSinceBind("VOID live");
        assertEq(_book(0).voidAt, 0);
    }

    function test_ST_lapsed_ended() public {
        _live();
        vm.warp(t0 + 1 hours);
        _heartbeat(0);
        vm.warp(END);
        _assertStatus(WarrantCore.Status.LAPSED, R_ENDED, "LAPSED/ENDED at END");
        vm.warp(END + 2 days);
        _assertStatus(WarrantCore.Status.LAPSED, R_ENDED, "after END");
        _assertSinceBind("LAPSED");
    }

    function test_ST_stale_check() public {
        _live();
        vm.warp(t0 + 2 * CHECK_INTERVAL);
        _assertStatus(WarrantCore.Status.ACTIVE, 0, "exactly 2*CHECK_INTERVAL: still ACTIVE");
        vm.warp(t0 + 2 * CHECK_INTERVAL + 1);
        _assertStatus(WarrantCore.Status.STALE, R_STALE_CHECK, "no checkpoint within 2*CHECK_INTERVAL");
        _assertSinceBind("STALE check");
    }

    function test_ST_stale_identity_unknown() public {
        _live();
        vm.warp(t0 + 1 hours);
        bytes memory orig = _etchIdentityDown();
        _assertStatus(WarrantCore.Status.STALE, WarrantCore.R_IDENTITY_UNKNOWN, "outage");
        _assertSinceBind("STALE identity");
        vm.etch(address(IDENTITY), orig);
        _assertStatus(WarrantCore.Status.ACTIVE, 0, "back");
    }

    function test_ST_stale_identity_unknown_wallet_read_only() public {
        _live();
        vm.mockCallRevert(
            address(IDENTITY), abi.encodeWithSelector(IIdentityRegistry.getAgentWallet.selector), "outage"
        );
        _assertStatus(WarrantCore.Status.STALE, WarrantCore.R_IDENTITY_UNKNOWN, "wallet half");
    }

    function test_PC_ST_active() public {
        _live();
        _assertStatus(WarrantCore.Status.ACTIVE, 0, "ACTIVE");
        _assertSinceBind("ACTIVE at bind");
        vm.warp(t0 + 1 hours);
        vm.roll(vm.getBlockNumber() + 5);
        _assertStatus(WarrantCore.Status.ACTIVE, 0, "ACTIVE");
        _assertSinceBind("ACTIVE later");
    }

    function test_ST_end_exception_unlatched_becomes_lapsed() public {
        _live();
        _late();
        _assertStatus(WarrantCore.Status.QUARANTINED, R_UNLATCHED, "before END");
        vm.warp(END);
        _assertStatus(WarrantCore.Status.LAPSED, R_ENDED, "the disclosed END tail");
    }

    function test_ST_end_exception_unlatched_becomes_void() public {
        _live();
        _late();
        _reset(); // live VOID while late: shown as unlatched heartbeat
        _assertStatus(WarrantCore.Status.QUARANTINED, R_UNLATCHED, "before END");
        vm.warp(END);
        _assertStatus(WarrantCore.Status.VOID, WarrantCore.R_VOID_WALLET, "VOID outranks ENDED");
    }

    function test_ST_end_exception_void_latched_late_becomes_void() public {
        _live();
        _late();
        _reset();
        fund.latchVoid(ids[0]); // LATE on frozen terms, unlatched quarantine
        _assertStatus(WarrantCore.Status.QUARANTINED, R_UNLATCHED, "before END");
        vm.warp(END);
        _assertStatus(WarrantCore.Status.VOID, WarrantCore.R_VOID_WALLET, "at END");
    }

    function test_ST_latched_never_changes_at_end() public {
        _live();
        _late();
        _heartbeat(0); // latches
        vm.warp(END);
        _assertStatus(WarrantCore.Status.QUARANTINED, R_MHB, "at END");
        vm.warp(END + 10 days);
        _assertStatus(WarrantCore.Status.QUARANTINED, R_MHB, "long after");
    }

    // ================================================================== LATE (item 8a), fuzzed

    function _lateFormula(
        uint256 now_,
        uint256 bindTime,
        uint256 lastHb,
        uint256 shares,
        uint256 voidAt,
        bool voidShares
    ) internal view returns (bool) {
        uint256 ref = lastHb > bindTime ? lastHb : bindTime;
        if (voidAt != 0) return voidShares && voidAt < END && voidAt > ref + HB;
        return bindTime != 0 && shares > 0 && now_ < END && now_ > ref + HB;
    }

    struct FuzzTimes {
        uint256 bindOff;
        uint256 fundOff;
        uint256 hb1Off;
        uint256 voidOff;
        uint256 hb2Off;
        uint256 qOff;
    }

    function testFuzz_LATE_8a_matches_the_formula(
        uint32 bindOff,
        uint32 fundOff,
        bool funded,
        uint32 hb1Off,
        bool doHb1,
        uint32 voidOff,
        bool voided,
        bool viaTransfer,
        uint32 hb2Off,
        uint32 qOff
    ) public {
        FuzzTimes memory f = FuzzTimes(
            bound(bindOff, 0, 10 hours),
            bound(fundOff, 0, 20 hours),
            bound(hb1Off, 0, 12 hours),
            bound(voidOff, 0, 25 hours),
            bound(hb2Off, 0, 20 hours),
            bound(qOff, 0, 20 hours)
        );
        vm.warp(vm.getBlockTimestamp() + f.bindOff);
        _bindOpen(0);
        uint256 bindTime = vm.getBlockTimestamp();
        uint256 lastHb; // my own record of lastHeartbeat
        uint256 shares;
        bool latched;
        vm.warp(vm.getBlockTimestamp() + f.fundOff);
        if (funded) {
            _fundBook(0, 10e6);
            shares = 10e6 * 1e12;
            lastHb = vm.getBlockTimestamp(); // 0 -> >0
        }
        assertEq(fund.isLate(ids[0]), _lateFormula(vm.getBlockTimestamp(), bindTime, lastHb, shares, 0, false), "8a: fund");
        vm.warp(vm.getBlockTimestamp() + f.hb1Off);
        assertEq(fund.isLate(ids[0]), _lateFormula(vm.getBlockTimestamp(), bindTime, lastHb, shares, 0, false), "8a: hb1");
        if (doHb1) {
            bool lateNow = _lateFormula(vm.getBlockTimestamp(), bindTime, lastHb, shares, 0, false);
            vm.prank(CURATOR[0]);
            (bool ok,) = address(fund).call(abi.encodeCall(WarrantFund.heartbeat, (ids[0])));
            if (vm.getBlockTimestamp() >= END) {
                assertFalse(ok, "heartbeat at/after END reverts");
            } else {
                assertTrue(ok, "heartbeat never reverts on a live, unVOIDed, unlatched book");
                if (lateNow) latched = true;
                else lastHb = vm.getBlockTimestamp();
            }
            assertEq(_book(0).qBlock != 0, latched, "a late heartbeat latches");
        }
        assertEq(uint256(_book(0).lastHeartbeat), lastHb, "lastHeartbeat");
        uint256 voidAt;
        if (voided) {
            vm.warp(vm.getBlockTimestamp() + f.voidOff);
            if (viaTransfer) _transferNft();
            else _reset();
            fund.latchVoid(ids[0]);
            voidAt = vm.getBlockTimestamp();
            assertEq(_book(0).voidAt, voidAt, "VOID latched");
            assertEq(_book(0).voidShares, shares > 0, "voidShares");
            // attempts to push lastHeartbeat past voidAt
            vm.warp(vm.getBlockTimestamp() + f.hb2Off);
            vm.prank(CURATOR[0]);
            (bool ok2,) = address(fund).call(abi.encodeCall(WarrantFund.heartbeat, (ids[0])));
            assertFalse(ok2, "a heartbeat after the VOID latch reverts");
            vm.prank(CURATOR[0]);
            (ok2,) = address(fund).call(abi.encodeCall(WarrantFund.trade, (ids[0], SELL, 0, 0)));
            assertFalse(ok2, "a trade after the VOID latch reverts");
            assertLe(uint256(_book(0).lastHeartbeat), voidAt, "lastHeartbeat never passes voidAt");
        }
        vm.warp(vm.getBlockTimestamp() + f.qOff);
        assertEq(
            fund.isLate(ids[0]),
            _lateFormula(vm.getBlockTimestamp(), bindTime, lastHb, shares, voidAt, shares > 0),
            "8a at the query"
        );
    }

    /// @dev The fuzzer's counterexample (seed 0x7a11), kept as a regression.
    function test_LATE_fuzz_counterexample_1() public {
        testFuzz_LATE_8a_matches_the_formula(1105, 6471515, true, 1178005768, false, 264491247, true, true, 321, 239138);
    }

    function test_LATE_end_boundary() public {
        _live();
        vm.warp(END - 1);
        assertTrue(fund.isLate(ids[0]), "END-1: LATE");
        vm.warp(END);
        assertFalse(fund.isLate(ids[0]), "END: not LATE");
    }

    function test_LATE_void_latched_end_boundary() public {
        // voidAt = END - 1: LATE, frozen, even after END
        uint256 snap = vm.snapshotState();
        _live();
        vm.warp(END - 1);
        _reset();
        fund.latchVoid(ids[0]);
        vm.warp(END + 1 days);
        assertTrue(fund.isLate(ids[0]), "voidAt < END: LATE frozen");
        vm.expectRevert(HederaWarrant.NotBreached.selector); // but no new latch after END (9.2)
        _q();
        vm.revertToState(snap);
        // voidAt = END: not LATE
        _live();
        vm.warp(END);
        _reset();
        fund.latchVoid(ids[0]);
        assertFalse(fund.isLate(ids[0]), "voidAt == END: not LATE");
    }

    // ================================================================== every call order (h-B1, h2-M1, h2-M2)

    uint8 internal constant OP_TRADE = 0;
    uint8 internal constant OP_HB = 1;
    uint8 internal constant OP_LV = 2;
    uint8 internal constant OP_LMH = 3;
    uint8 internal constant OP_Q = 4;

    /// @notice The spec's rules (items 6-9) as a model: written from §4.3, not from the code.
    struct Model {
        bool reset;
        uint64 voidAt;
        bool voidShares;
        uint64 qBlock;
        uint64 lastHb;
        uint256 records;
    }

    struct Term {
        uint8 status;
        uint8 reason;
        uint64 qBlock;
        uint8 qReason;
        uint64 voidAt;
        bool voidShares;
        uint256 records;
    }

    function _mLate(Model memory m, uint256 t) internal view returns (bool) {
        uint256 ref = m.lastHb > t0 ? m.lastHb : t0;
        if (m.voidAt != 0) return m.voidShares && m.voidAt < END && m.voidAt > ref + HB;
        return t < END && t > ref + HB;
    }

    function _mLatchVoid(Model memory m) internal view {
        if (m.reset && m.voidAt == 0) (m.voidAt, m.voidShares) = (uint64(vm.getBlockTimestamp()), true);
    }

    /// @return ok whether the call should succeed; `m` is updated only on success.
    function _mOp(Model memory m, uint8 op) internal view returns (bool ok) {
        uint256 t = vm.getBlockTimestamp();
        if (op == OP_TRADE || op == OP_HB) {
            if (m.reset) return false; // live VOID
            if (m.qBlock != 0 || m.voidAt != 0) return false;
            if (t >= END) return false;
            if (_mLate(m, t)) m.qBlock = uint64(vm.getBlockNumber());
            else m.lastHb = uint64(t);
            return true;
        }
        if (op == OP_LV) {
            _mLatchVoid(m);
            return true;
        }
        Model memory c = _copy(m);
        _mLatchVoid(c);
        if (op == OP_LMH) {
            if (t >= END || c.qBlock != 0 || !_mLate(c, t)) return false;
            c.qBlock = uint64(vm.getBlockNumber());
        } else {
            if (c.qBlock == 0) {
                if (t >= END || !_mLate(c, t)) return false;
                c.qBlock = uint64(vm.getBlockNumber());
            }
            if (c.records == 0) c.records = 1;
        }
        _assign(m, c);
        return true;
    }

    function _copy(Model memory m) internal pure returns (Model memory c) {
        c = Model(m.reset, m.voidAt, m.voidShares, m.qBlock, m.lastHb, m.records);
    }

    function _assign(Model memory m, Model memory c) internal pure {
        (m.reset, m.voidAt, m.voidShares, m.qBlock, m.lastHb, m.records) =
            (c.reset, c.voidAt, c.voidShares, c.qBlock, c.lastHb, c.records);
    }

    function _mTerm(Model memory m) internal view returns (Term memory t) {
        t.qBlock = m.qBlock;
        t.qReason = m.qBlock != 0 ? R_MHB : 0;
        t.voidAt = m.voidAt;
        t.voidShares = m.voidShares;
        t.records = m.records;
        uint256 now_ = vm.getBlockTimestamp();
        if (m.qBlock != 0) (t.status, t.reason) = (uint8(WarrantCore.Status.QUARANTINED), R_MHB);
        else if (now_ < END && _mLate(m, now_)) (t.status, t.reason) = (uint8(WarrantCore.Status.QUARANTINED), R_UNLATCHED);
        else if (m.voidAt != 0 || m.reset) (t.status, t.reason) = (uint8(WarrantCore.Status.VOID), WarrantCore.R_VOID_WALLET);
        else if (now_ >= END) (t.status, t.reason) = (uint8(WarrantCore.Status.LAPSED), R_ENDED);
        else if (now_ > t0 + 2 * CHECK_INTERVAL) (t.status, t.reason) = (uint8(WarrantCore.Status.STALE), R_STALE_CHECK);
        else (t.status, t.reason) = (uint8(WarrantCore.Status.ACTIVE), 0);
    }

    function _op(uint8 op) internal returns (bool ok) {
        uint256 id = ids[0];
        if (op == OP_TRADE) {
            vm.prank(CURATOR[0]);
            (ok,) = address(fund).call(abi.encodeCall(WarrantFund.trade, (id, BUY, 1e6, 0)));
        } else if (op == OP_HB) {
            vm.prank(CURATOR[0]);
            (ok,) = address(fund).call(abi.encodeCall(WarrantFund.heartbeat, (id)));
        } else if (op == OP_LV) {
            (ok,) = address(fund).call(abi.encodeCall(WarrantFund.latchVoid, (id)));
        } else if (op == OP_LMH) {
            (ok,) = address(fund).call(abi.encodeCall(WarrantFund.latchMissedHeartbeat, (id)));
        } else {
            (ok,) = address(hw).call(abi.encodeCall(HederaWarrant.quarantine, (id)));
        }
    }

    function _perm(uint256 n) internal pure returns (uint8[5] memory o) {
        uint8[5] memory pool = [0, 1, 2, 3, 4];
        uint256 len = 5;
        uint256[5] memory fact = [uint256(24), 6, 2, 1, 1];
        for (uint256 i; i < 5; ++i) {
            uint256 j = n / fact[i];
            n %= fact[i];
            o[i] = pool[j];
            for (uint256 q = j; q + 1 < len; ++q) {
                pool[q] = pool[q + 1];
            }
            --len;
        }
    }

    struct Sc {
        uint256 t1; // time of the first k slots
        uint256 t2; // time of the rest (and the settle) when k < 5
        uint256 k;
    }

    /// @dev Moves to slot time `t` and serves the fork's HBAR/USD answer as fresh at `t`, so an on-time trade fills
    ///      at the venue and every trade is held to the model (gh1-fix r1 f4: no assertion is skipped).
    function _goto(uint256 t) internal {
        if (vm.getBlockTimestamp() != t) {
            vm.warp(t);
            vm.roll(vm.getBlockNumber() + 7);
        }
        (uint256 a,) = _price();
        vm.mockCall(
            FEED, abi.encodeWithSelector(IFeed.latestRoundData.selector), abi.encode(uint80(7), int256(a), t, t, uint80(7))
        );
    }

    /// @notice One sequence: ops in order `o`, a wallet reset before slot `p` (p == 5: after the last op), then the
    ///         settle (anyone's latchVoid and quarantine). Every call is checked against the model.
    function _runSeq(Sc memory sc, uint8[5] memory o, uint256 p) internal returns (Term memory t, Term memory mt) {
        Model memory m = Model(false, 0, false, 0, uint64(t0), 0);
        uint256 t2 = sc.k >= 5 ? sc.t1 : sc.t2;
        vm.recordLogs();
        for (uint256 j; j <= 5; ++j) {
            _goto(j < sc.k ? sc.t1 : t2);
            if (j == p) {
                _reset();
                m.reset = true;
            }
            if (j == 5) break;
            bool mok = _mOp(m, o[j]);
            bool ok = _op(o[j]);
            assertEq(ok, mok, "call result vs the spec model");
            if (o[j] == OP_TRADE && ok && _book(0).qBlock == 0) {
                assertEq(_book(0).lastTrade, vm.getBlockTimestamp(), "an unlatched trade that succeeds filled");
            }
        }
        // settle
        assertEq(_op(OP_LV), _mOp(m, OP_LV), "settle latchVoid");
        assertEq(_op(OP_Q), _mOp(m, OP_Q), "settle quarantine");
        Vm.Log[] memory logs = vm.getRecordedLogs();
        t.records = _validationLogs(logs);
        Book memory b = _book(0);
        (WarrantCore.Status s, uint8 r) = _status(0);
        (t.status, t.reason, t.qBlock, t.qReason, t.voidAt, t.voidShares) =
            (uint8(s), r, b.qBlock, b.qReason, b.voidAt, b.voidShares);
        mt = _mTerm(m);
        assertLe(t.records, 1, "at most one record");
    }

    function _eq(Term memory a, Term memory b, string memory m) internal pure {
        assertEq(a.status, b.status, string.concat(m, ": status"));
        assertEq(a.reason, b.reason, string.concat(m, ": reason"));
        assertEq(a.qBlock, b.qBlock, string.concat(m, ": qBlock"));
        assertEq(a.qReason, b.qReason, string.concat(m, ": qReason"));
        assertEq(a.voidAt, b.voidAt, string.concat(m, ": voidAt"));
        assertEq(a.voidShares, b.voidShares, string.concat(m, ": voidShares"));
        assertEq(a.records, b.records, string.concat(m, ": records"));
    }

    /// @param same true: every order must reach one terminal state (all slots at one time)
    function _allOrders(Sc memory sc, bool same) internal returns (Term memory first) {
        uint256 base = vm.snapshotState();
        bool have;
        for (uint256 n; n < 120; ++n) {
            uint8[5] memory o = _perm(n);
            for (uint256 p; p <= 5; ++p) {
                (Term memory t, Term memory mt) = _runSeq(sc, o, p);
                _eq(t, mt, "vs model");
                if (same) {
                    if (!have) (first, have) = (t, true);
                    else _eq(t, first, "vs the first order");
                }
                vm.revertToState(base);
            }
        }
    }

    function test_ORD_late_before_end_same_terminal() public {
        _live();
        Term memory t = _allOrders(Sc(t0 + HB + 1 hours, 0, 5), true);
        assertEq(t.status, uint8(WarrantCore.Status.QUARANTINED));
        assertEq(t.qReason, R_MHB);
        assertEq(t.records, 1, "exactly one 0");
        assertEq(t.voidAt, t0 + HB + 1 hours);
    }

    function test_ORD_on_time_same_terminal() public {
        _live();
        Term memory t = _allOrders(Sc(t0 + 2 hours, 0, 5), true);
        assertEq(t.status, uint8(WarrantCore.Status.VOID));
        assertEq(t.qBlock, 0);
        assertEq(t.records, 0);
    }

    function test_ORD_all_after_end_same_terminal() public {
        _live();
        Term memory t = _allOrders(Sc(END + 1 hours, 0, 5), true);
        assertEq(t.status, uint8(WarrantCore.Status.VOID));
        assertEq(t.qBlock, 0, "no latch after END");
        assertEq(t.records, 0);
    }

    function test_ORD_at_end_exactly_same_terminal() public {
        _live();
        Term memory t = _allOrders(Sc(END, 0, 5), true);
        assertEq(t.qBlock, 0);
        assertEq(t.records, 0);
    }

    function test_ORD_cross_end_k1() public {
        _live();
        _allOrders(Sc(t0 + HB + 1 hours, END + 1 hours, 1), false);
    }

    function test_ORD_cross_end_k2() public {
        _live();
        _allOrders(Sc(t0 + HB + 1 hours, END + 1 hours, 2), false);
    }

    function test_ORD_cross_end_k3() public {
        _live();
        _allOrders(Sc(t0 + HB + 1 hours, END + 1 hours, 3), false);
    }

    function test_ORD_cross_end_k4() public {
        _live();
        _allOrders(Sc(t0 + HB + 1 hours, END + 1 hours, 4), false);
    }

    function test_ORD_on_time_then_late_k2() public {
        // first slots on time (heartbeats raise), the rest later, after the raised deadline
        _live();
        _allOrders(Sc(t0 + 2 hours, t0 + 2 hours + HB + 1 hours, 2), false);
    }
}
