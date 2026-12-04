// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Script, console2} from "forge-std/Script.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {IIdentityRegistry, IValidationRegistry} from "../../src/interfaces/IERC8004.sol";
import {Tier} from "touchstone/types/Tier.sol";
import {Tiers} from "../../lib/touchstone/script/Tiers.sol";
import {TickMath} from "@uniswap/v4-core/src/libraries/TickMath.sol";
import {PoolKey} from "@uniswap/v4-core/src/types/PoolKey.sol";
import {Currency} from "@uniswap/v4-core/src/types/Currency.sol";
import {IHooks} from "@uniswap/v4-core/src/interfaces/IHooks.sol";

/// @notice LOCAL FORK ONLY (anvil --auto-impersonate): registers an agent for each live curator owner, files its bind
///         request and binds it, so `model/warrant.py check` can compare the model with the registry. Refuses on a
///         chain id other than anvil's fork of Sepolia unless the node is local (127.0.0.1 RPC is the caller's job).
contract ForkBindScenario is Script {
    IIdentityRegistry internal constant IDENTITY = IIdentityRegistry(0x8004A818BFB912233c491871b3d84c89A494BD9e);
    IValidationRegistry internal constant VALIDATION = IValidationRegistry(0x8004Cb1BF31DAf7788923b405b754f57acEB4272);
    address internal constant REF_POOL = 0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12;
    address internal constant MUSDC = 0xdDe7E4F51fA544dd3F23e60E8c258fA6868ebcfE;
    address internal constant MWETH = 0xE47C05E3c8013221508eAe78628DfCf623DC93fb;

    function one(WarrantRegistry reg, address owner, address vault, address hook, int24 refTick, uint128 maxBurn)
        internal
    {
        (Tier memory t,) = Tiers.testing();
        t.REF_POOL = REF_POOL;
        t.REF_SQRT_PRICE = TickMath.getSqrtPriceAtTick(refTick);
        WarrantRegistry.Policy memory p = WarrantRegistry.Policy({
            maxBreaches: 2, maxBondBurn: maxBurn, minBond: uint128(reg.SEED_BOND() / 2), version: 1, tier: t
        });
        PoolKey memory key = PoolKey(Currency.wrap(MUSDC), Currency.wrap(MWETH), 500, 10, IHooks(hook));
        bytes32 salt = keccak256(abi.encode("fork-model", owner));
        bytes32 ph = keccak256(abi.encode(reg.POLICY_TYPEHASH(), p));
        bytes32 rh = keccak256(
            abi.encode("warrantine-v1/bind", block.chainid, address(reg), address(VALIDATION), uint256(0), vault, ph, salt)
        );
        vm.startBroadcast(owner);
        uint256 id = IDENTITY.register("warrantine:fork-model");
        rh = keccak256(abi.encode("warrantine-v1/bind", block.chainid, address(reg), address(VALIDATION), id, vault, ph, salt));
        VALIDATION.validationRequest(address(reg), id, "warrantine:bind", rh);
        reg.bind(id, vault, bytes32(uint256(1)), p, key, salt);
        vm.stopBroadcast();
        console2.log("bound agent", id, vault);
    }

    function run() external {
        require(block.chainid == 11_155_111, "a Sepolia fork");
        WarrantRegistry reg = WarrantRegistry(vm.envAddress("REGISTRY"));
        one(reg, 0x04039D5CE50180f638D267a70B9D1e1425B72799, 0x731aD0fCA264f784C812d91580bE4c747f54F1b9,
            0x72EF34fBf99f4Dae3A3e933bC5623fef57f2e0a0, 202_544, 12e18); // small: one placement crosses it
        one(reg, 0x47b62112fb9dc5f51738bbD44d6395AF51b5D168, 0x1A1a9A8eaE9f621ed373A2740220a255C3d041e1,
            0xE0AB65831D7Bb2612c6dC83Ec53c1Cf0797620a0, 202_423, uint128(reg.MAX_BOND_BURN()));
    }
}
