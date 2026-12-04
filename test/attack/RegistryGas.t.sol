// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {RegistryBase} from "../fork/RegistryBase.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {Vm} from "forge-std/Vm.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";

/// @dev Failure injection (like vm.mockCallRevert): a Validation registry that burns every unit of gas it is given.
contract Burner {
    fallback() external {
        assembly {
            invalid()
        }
    }
}

/// @notice A Validation registry that re-enters `quarantine` from inside the terminal write, once (g1-evidence e-m6).
contract ReEnterer {
    uint256 public calls;
    address public reg;
    uint256 public id;
    bool public reentered;
    bool public innerOk;

    /// etched over the live registry, this contract sees that registry's storage: every slot it uses is reset here
    function arm(address r, uint256 i) external {
        (calls, reg, id, reentered, innerOk) = (0, r, i, false, false);
    }

    fallback() external {
        ++calls;
        if (calls == 1 && reg != address(0)) {
            (innerOk,) = reg.call(abi.encodeWithSignature("quarantine(uint256)", id));
            reentered = true;
        }
    }
}

/// @notice The isolation caps (spec §4.2 decision 5) against the fork-measured cost of each ERC-8004 call, cold, and
///         the gas guard at single-gas resolution around its threshold: no caller-chosen gas limit yields a latch with
///         a pending record (T-Q2).
contract RegistryGasTest is RegistryBase {
    address internal constant IDENTITY_IMPL = 0x7274e874CA62410a93Bd8bf61c69d8045E399c02;
    address internal constant VALIDATION_IMPL = 0xDB31f5d9167f8ebc8B30FbBF814c4d297c2D7F99;
    // live Sepolia execution costs (eth_estimateGas - the empty-call intrinsic - standard calldata; script/ops/gas_caps.py), s2
    uint256 internal constant LIVE_REC = 368_016;
    uint256 internal constant LIVE_VAL = 21_963;
    uint256 internal constant LIVE_ID = 8_506;

    function _cool() internal {
        vm.cool(address(IDENTITY));
        vm.cool(address(VALIDATION));
        vm.cool(IDENTITY_IMPL);
        vm.cool(VALIDATION_IMPL);
    }

    function test_caps_are_at_least_4x_the_measured_cold_cost() public {
        Agent memory a = _live(false);
        vm.roll(vm.getBlockNumber() + 1);
        _cool();
        uint256 g = gasleft();
        IDENTITY.getAgentWallet(a.id);
        uint256 wallet = g - gasleft();
        _cool();
        g = gasleft();
        IDENTITY.ownerOf(a.id);
        uint256 owner_ = g - gasleft();
        _cool();
        g = gasleft();
        VALIDATION.getValidationStatus(a.rh);
        uint256 st = g - gasleft();
        _cool();
        g = gasleft();
        vm.prank(address(reg));
        VALIDATION.validationResponse(a.rh, 0, "warrantine:quarantine:v1", keccak256("r"), "warrant:v1");
        uint256 resp = g - gasleft();
        // the fork (cancun) costs: a floor only; live Sepolia prices a first state write ~4x higher (c-M1)
        assertGe(reg.G_ID(), 4 * (wallet > owner_ ? wallet : owner_), "G_ID (fork)");
        assertGe(reg.G_VAL(), 4 * st, "G_VAL (fork)");
        assertGe(reg.G_REC(), 4 * resp, "G_REC (fork)");
        // the LIVE costs, pinned from script/ops/gas_caps.py (audits/g1/gas-caps.json, s2); that script refuses a
        // deploy below 4x and is re-run at G4
        assertGe(reg.G_ID(), 4 * LIVE_ID, "G_ID (live)");
        assertGe(reg.G_VAL(), 4 * LIVE_VAL, "G_VAL (live)");
        assertGe(reg.G_REC(), 4 * LIVE_REC, "G_REC (live)");
        // a whole quarantine stays far under the per-transaction gas cap (EIP-7825: 2^24)
        assertLe(reg.G_REC() + reg.G_VAL() + 2 * reg.G_ID() + reg.G_POST(), 2_000_000, "bounded");
    }

    /// r2 c-m1: below the threshold the ONLY revert is the guard itself (never a callee- or post-call out of gas);
    /// at and above it, success
    function _guardOrSuccess(uint256 g, uint256 hi, bool ok, bytes memory ret) internal pure {
        if (g < hi) {
            assertFalse(ok);
            assertEq(ret.length, 4, "a selector, not an out-of-gas");
            assertEq(bytes4(ret), WarrantCore.GasGuard.selector, "the guard reverts");
        } else {
            assertTrue(ok, "at and above the threshold every limit succeeds");
        }
    }

    function test_TQ2_single_gas_resolution_around_the_guard() public {
        Agent memory a = _live(false);
        _bind(a);
        _breach(M_HOOK, 2);
        bytes memory call_ = abi.encodeCall(WarrantRegistry.quarantine, (a.id));
        // the lowest succeeding limit, by bisection
        uint256 lo = 300_000;
        uint256 hi = 4_000_000;
        while (hi - lo > 1) {
            uint256 mid = (lo + hi) / 2;
            uint256 snap = vm.snapshotState();
            (bool ok,) = address(reg).call{gas: mid}(call_);
            vm.revertToState(snap);
            if (ok) hi = mid;
            else lo = mid;
        }
        // every limit from 400 below the threshold to 400 above: revert, or latch AND record; never pending
        for (uint256 g = hi - 400; g <= hi + 400; ++g) {
            uint256 snap = vm.snapshotState();
            vm.recordLogs();
            (bool ok, bytes memory ret) = address(reg).call{gas: g}(call_);
            Vm.Log[] memory logs = vm.getRecordedLogs();
            for (uint256 i; i < logs.length; ++i) {
                assertTrue(logs[i].topics[0] != WarrantRegistry.RecordPending.selector, "pending at a caller's gas");
            }
            _guardOrSuccess(g, hi, ok, ret);
            if (ok) assertTrue(reg.responded(a.rh), "a success records");
            vm.revertToState(snap);
        }
    }

    /// @notice c-M4: a callee that burns its whole cap, at every gas limit around the guard's threshold (single-gas
    ///         resolution): a call either reverts with nothing latched, or latches with RecordPending and
    ///         responded == false; the callee can never make a quarantine revert once the guard passed. Then the
    ///         honest registry is restored and anyone's retry writes exactly one 0.
    /// @notice A re-entrant quarantine from inside the terminal write sees `responded` already set and returns at
    ///         once, writing nothing: one write in all. (With `responded` set after the call instead, MU-106, the
    ///         re-entrant call would reach the gas guard with less than G_REC left and revert: still one write, but
    ///         `innerOk` tells the two apart.) PC: an unarmed callee is called exactly once by the same quarantine.
    function test_a_reentrant_quarantine_writes_nothing_more() public {
        Agent memory a = _live(false);
        _bind(a);
        _breach(M_HOOK, 2);
        uint256 snap = vm.snapshotState();
        vm.etch(address(VALIDATION), type(ReEnterer).runtimeCode);
        ReEnterer(payable(address(VALIDATION))).arm(address(reg), a.id);
        reg.quarantine{gas: 20_000_000}(a.id);
        ReEnterer r = ReEnterer(payable(address(VALIDATION)));
        assertTrue(r.reentered(), "the callee re-entered");
        assertTrue(r.innerOk(), "the re-entrant quarantine returned early (responded was already set)");
        assertEq(r.calls(), 1, "one write in all");
        assertTrue(reg.responded(a.rh));
        vm.revertToState(snap); // PC: unarmed, the same quarantine calls the registry once
        vm.etch(address(VALIDATION), type(ReEnterer).runtimeCode);
        ReEnterer(payable(address(VALIDATION))).arm(address(0), 0);
        reg.quarantine{gas: 20_000_000}(a.id);
        assertEq(ReEnterer(payable(address(VALIDATION))).calls(), 1);
        assertFalse(ReEnterer(payable(address(VALIDATION))).reentered());
    }

    function test_TQ2_a_burning_callee_never_blocks_the_latch() public {
        Agent memory a = _live(false);
        _bind(a);
        _breach(M_HOOK, 2);
        bytes memory honest = address(VALIDATION).code;
        vm.etch(address(VALIDATION), type(Burner).runtimeCode);
        bytes memory call_ = abi.encodeCall(WarrantRegistry.quarantine, (a.id));
        uint256 lo = 300_000;
        uint256 hi = 4_000_000;
        while (hi - lo > 1) {
            uint256 mid = (lo + hi) / 2;
            uint256 snap = vm.snapshotState();
            (bool ok,) = address(reg).call{gas: mid}(call_);
            vm.revertToState(snap);
            if (ok) hi = mid;
            else lo = mid;
        }
        assertGe(hi, reg.G_REC() * 64 / 63 + reg.G_POST(), "the guard is the threshold, not the callee");
        // r3 c-m2: the post-call work W, measured at the threshold. There gasleft at the guard is the threshold
        // (within a gas: hi is minimal); the callee burns exactly G_REC; the frame returns
        // G_POST + G_REC*64/63 - G_REC - W. `used` includes this test's own CALL overhead, so W is an upper bound.
        {
            uint256 snap = vm.snapshotState();
            uint256 b = gasleft();
            (bool okT,) = address(reg).call{gas: hi}(call_);
            uint256 used = b - gasleft();
            vm.revertToState(snap);
            assertTrue(okT);
            uint256 leftover = hi > used ? hi - used : 0;
            uint256 w = reg.G_POST() + reg.G_REC() * 64 / 63 - reg.G_REC() - leftover;
            emit log_named_uint("post-call work at the threshold (upper bound)", w);
            assertGe(reg.G_POST(), 2 * w, "G_POST >= 2x the measured post-call work");
        }
        uint256 pending;
        for (uint256 g = hi - 400; g <= hi + 400; ++g) {
            uint256 snap = vm.snapshotState();
            vm.recordLogs();
            (bool ok, bytes memory ret) = address(reg).call{gas: g}(call_);
            Vm.Log[] memory logs = vm.getRecordedLogs();
            _guardOrSuccess(g, hi, ok, ret);
            (, uint8 r) = _status(a.id);
            if (ok) {
                ++pending;
                assertEq(r, WarrantCore.R_BREACHES, "latched");
                assertFalse(reg.responded(a.rh), "not recorded");
                bool sawPending;
                for (uint256 i; i < logs.length; ++i) {
                    if (logs[i].topics[0] == WarrantRegistry.RecordPending.selector) sawPending = true;
                }
                assertTrue(sawPending, "RecordPending");
            } else {
                assertEq(r, WarrantCore.R_UNLATCHED_BREACHES, "a revert latched nothing");
            }
            vm.revertToState(snap);
        }
        assertGt(pending, 0, "PC: above the threshold the latch is taken despite the callee");
        // ample gas: latch + pending; then the honest registry is back and a retry writes exactly one 0
        reg.quarantine(a.id);
        assertFalse(reg.responded(a.rh));
        vm.etch(address(VALIDATION), honest);
        vm.recordLogs();
        reg.quarantine(a.id);
        Vm.Log[] memory l2 = vm.getRecordedLogs();
        uint256 n;
        for (uint256 i; i < l2.length; ++i) {
            if (l2[i].emitter == address(VALIDATION)) ++n;
        }
        assertEq(n, 1, "exactly one write");
        assertTrue(reg.responded(a.rh));
        (,, uint8 resp,, string memory tag,) = VALIDATION.getValidationStatus(a.rh);
        assertEq(resp, 0);
        assertEq(tag, "warrant:v1");
    }
}
