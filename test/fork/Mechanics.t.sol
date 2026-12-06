// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {ForkBase, IBundlerT} from "./ForkBase.sol";
import {CuratorBundler} from "touchstone/periphery/CuratorBundler.sol";
import {PreSwap} from "touchstone/types/PreSwap.sol";
import {TickMath} from "@uniswap/v4-core/src/libraries/TickMath.sol";
import {console2} from "forge-std/console2.sol";

/// @notice The fork kit can produce the two kinds of measured conduct the registry tests need, through the real contracts
///         only: a bond burn (a curator action's charge) and a breach (observed out-of-range time, refreshed by the
///         keeper path).
contract MechanicsTest is ForkBase {
    function test_a_curator_action_burns_bond_in_the_open_record() public {
        (address[] memory hooks, address[] memory vaults) = _both();
        _advance(2, hooks, vaults);
        uint32 e = _epochOf(M_VAULT);
        uint256 b0 = _bondBurned(M_VAULT, e);
        uint256 bond0 = _bond(M_VAULT);
        int24 ref = _obs(M_HOOK).refTick;
        vm.prank(M_OWNER);
        CuratorBundler(M_BUNDLER).setPositions(
            201_420, 203_420, PreSwap(false, false, 0), TickMath.getSqrtPriceAtTick(ref - 55), type(uint256).max
        );
        uint256 burned = _bondBurned(M_VAULT, e) - b0;
        console2.log("bond burned by one placement whose move ends 55 ticks off the reference", burned);
        assertGt(burned, 0, "a curator action burns bond");
        assertLe(bond0 - _bond(M_VAULT), burned + uint128(_ld(M_VAULT, 20)), "bond = burned + its reserve part");
    }

    function test_out_of_range_time_latches_breaches() public {
        (address[] memory hooks, address[] memory vaults) = _both();
        (, int24 t0,,,,,) = IV3(REF_POOL).slot0();
        _moveRef(TickMath.getSqrtPriceAtTick(t0 + 1600)); // above both vaults' ranges (+-1000 around ~202.4k)
        uint32 s0 = _obs(M_HOOK).breachSeq;
        uint256 n;
        while (_obs(M_HOOK).breachSeq < s0 + 2 && n < 60) {
            _advance(1, hooks, vaults);
            ++n;
        }
        console2.log("grids to 2 breaches", n);
        assertGe(_obs(M_HOOK).breachSeq, s0 + 2, "two breaches latched");
    }
}

interface IV3 {
    function slot0() external view returns (uint160, int24, uint16, uint16, uint16, uint8, bool);
}
