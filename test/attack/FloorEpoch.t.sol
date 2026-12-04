// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {RegistryBase} from "../fork/RegistryBase.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {CuratorBundler} from "touchstone/periphery/CuratorBundler.sol";
import {PreSwap} from "touchstone/types/PreSwap.sol";
import {TickMath} from "@uniswap/v4-core/src/libraries/TickMath.sol";
import {ITouchstoneHook} from "touchstone/interfaces/ITouchstoneHook.sol";
import {IVaultT} from "../fork/ForkBase.sol";

/// @notice g-m2's standing check: a vault seeded IN the floor epoch (the reference pool's initialisation epoch, the
///         earliest any vault on it can be seeded) with a burn in that epoch has the burn counted. Forks Sepolia
///         inside that epoch, 13 blocks after the pool's initialisation; time is moved past the hook constructor's
///         TWAP window (GRID_SEC + REF_WINDOW = 840 s) while the block stays in the epoch.
contract FloorEpochTest is RegistryBase {
    uint256 internal constant FORK_IN_FLOOR = 12_265_262;

    function setUp() public override {
        vm.createSelectFork("sepolia", FORK_IN_FLOOR);
        vm.warp(vm.getBlockTimestamp() + 900); // past the TWAP windows; the block stays in the floor epoch
        vm.roll(vm.getBlockNumber() + 1);
        reg = _newRegistry();
    }

    function test_a_burn_in_the_floor_epoch_is_counted() public {
        uint32 floor_ = reg.EPOCH_FLOOR();
        assertEq(vm.getBlockNumber() / EPOCH, floor_, "the fork is in the floor epoch");
        Deployed memory d = _deploy(address(0xF100), _testTier(REF_POOL));
        // a placement whose move ends off the reference, still inside the floor epoch
        vm.roll(vm.getBlockNumber() + 20);
        vm.warp(vm.getBlockTimestamp() + 240);
        ITouchstoneHook(d.hook).refreshRef();
        int24 ref = _obs(d.hook).refTick;
        int24 cc = ref / SPACING * SPACING;
        vm.prank(address(0xF100));
        CuratorBundler(d.bundler).setPositions(
            cc - 1000, cc + 1000, PreSwap(false, false, 0), TickMath.getSqrtPriceAtTick(ref - 55), type(uint256).max
        );
        assertEq(_epochOf(d.vault), floor_, "still the floor epoch");
        uint256 burned = _bondBurned(d.vault, floor_);
        assertGt(burned, 0, "a burn recorded in the floor epoch");
        // bind, then roll into the next epoch and sync: the floor epoch is counted
        uint256 id = _registerAgent(address(0xF100));
        WarrantRegistry.Policy memory p = _policy(d.tier);
        bytes32 salt = keccak256("floor");
        _file(address(0xF100), reg, id, d.vault, p, salt);
        vm.prank(address(0xF100));
        reg.bind(id, d.vault, SV, p, d.key, salt);
        while (_epochOf(d.vault) == floor_) {
            vm.roll(vm.getBlockNumber() + GRID);
            vm.warp(vm.getBlockTimestamp() + GRID * 12);
            ITouchstoneHook(d.hook).refreshRef();
            IVaultT(d.vault).poke();
        }
        reg.sync(id, 100);
        uint256 closed;
        for (uint32 e = floor_; e < _epochOf(d.vault); ++e) {
            closed += _bondBurned(d.vault, e);
        }
        assertGe(_bondBurned(d.vault, floor_), burned, "the floor record kept the burn (its markout may add)");
        assertEq(reg.warrant(id).acc, closed, "the floor epoch's record is in the sum");
        (uint256 lb,) = reg.bondBurnedLowerBound(id);
        assertEq(lb, SEED_BOND - _bond(d.vault) - uint128(_ld(d.vault, 20)), "every burn since the seed");
    }
}
