// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {RegistryBase} from "../fork/RegistryBase.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {Vm} from "forge-std/Vm.sol";

/// @notice The isolation caps (spec §4.2 decision 5) against the fork-measured cost of each ERC-8004 call, cold, and
///         the gas guard at single-gas resolution around its threshold: no caller-chosen gas limit yields a latch with
///         a pending record (T-Q2).
contract RegistryGasTest is RegistryBase {
    address internal constant IDENTITY_IMPL = 0x7274e874CA62410a93Bd8bf61c69d8045E399c02;
    address internal constant VALIDATION_IMPL = 0xDB31f5d9167f8ebc8B30FbBF814c4d297c2D7F99;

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
        assertGe(reg.G_ID(), 4 * (wallet > owner_ ? wallet : owner_), "G_ID");
        assertGe(reg.G_VAL(), 4 * st, "G_VAL");
        assertGe(reg.G_REC(), 4 * resp, "G_REC");
        // the caps were set at 4x the WORST cold cost measured (validationResponse 111,990 on a first write, s2); here
        // the costs only have to fit under them with the 4x margin, and the whole quarantine under 1M gas
        assertLe(reg.G_REC() + reg.G_VAL() + 2 * reg.G_ID() + reg.G_POST(), 1_000_000, "bounded");
    }

    function test_TQ2_single_gas_resolution_around_the_guard() public {
        Agent memory a = _live(false);
        _bind(a);
        _breach(M_HOOK, 2);
        bytes memory call_ = abi.encodeCall(WarrantRegistry.quarantine, (a.id));
        // coarse: the lowest succeeding limit, in 1,000s
        uint256 lo = 300_000;
        uint256 hi = 1_400_000;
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
            (bool ok,) = address(reg).call{gas: g}(call_);
            Vm.Log[] memory logs = vm.getRecordedLogs();
            for (uint256 i; i < logs.length; ++i) {
                assertTrue(logs[i].topics[0] != WarrantRegistry.RecordPending.selector, "pending at a caller's gas");
            }
            if (ok) assertTrue(reg.responded(a.rh), "a success records");
            vm.revertToState(snap);
        }
    }
}
