// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Script, console2} from "forge-std/Script.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {Tier} from "touchstone/types/Tier.sol";
import {Tiers} from "../../lib/touchstone/script/Tiers.sol";

/// @notice Deploys WarrantRegistry with every referee constant fixed (spec §3.3, §4.2 decisions 1, 2, 8). Refuses
///         unless: the chain is Sepolia; the masked code of BOTH live bundlers hashes to the constant it deploys with;
///         the floor epoch (from the reference pool's Initialize block, pinned below and re-checked against an optional
///         env REF_INIT_BLOCK) is at or below each live vault's first record, with nothing recorded under it.
///         Live gas is priced above forge's local simulation (a ~19M deploy, s2): run script/ops/gas_caps.py first
///         and broadcast with an explicit gas limit of at least 22M (spec §4.2 decision 5; TRAPS).
interface ITsFactoryReads {
    function POOL_MANAGER() external view returns (address);
    function VAULT_CODE_HASH() external view returns (bytes32);
}

interface IExtsload {
    function extsload(bytes32 slot) external view returns (bytes32);
}

contract DeployRegistry is Script {
    address internal constant FACTORY = 0x2A8F5c8B455aacDCB4Aeddf41986f4A60B24a05d;
    address internal constant IDENTITY = 0x8004A818BFB912233c491871b3d84c89A494BD9e;
    address internal constant VALIDATION = 0x8004Cb1BF31DAf7788923b405b754f57acEB4272;
    address internal constant REF_POOL = 0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12;
    address internal constant K_BUNDLER = 0x35AB2086dE43a305Ce8aD1a9A8796b4c2629f446;
    address internal constant M_BUNDLER = 0x8946919A41f3298441565292575d599Cc9Af5a4F;
    address internal constant K_VAULT = 0x731aD0fCA264f784C812d91580bE4c747f54F1b9;
    address internal constant M_VAULT = 0x1A1a9A8eaE9f621ed373A2740220a255C3d041e1;
    // the reference pool's Initialize log: block 12,265,249, tx 0x5fd6129e…bdba95f (checked by cast logs, s2)
    uint256 internal constant REF_INIT_BLOCK = 12_265_249;
    bytes32 internal constant BUNDLER_CODE_HASH = 0xb3c5eb11aabd864c3e89226891eec4b0c3d7b816b32de89fd788c1e2d35d7d87;
    uint24 internal constant FEE = 500;
    int24 internal constant SPACING = 10;
    bytes internal constant OWNER_OFFSETS =
        hex"013401ba028e033703ec04dd0dae0e670f4f172f17a91826186d196d1e32";

    function masked(address b) internal view returns (bytes32) {
        bytes memory c = b.code;
        for (uint256 i; i < 15; ++i) {
            uint256 o = uint16(bytes2(abi.encodePacked(OWNER_OFFSETS[2 * i], OWNER_OFFSETS[2 * i + 1])));
            for (uint256 j; j < 32; ++j) {
                c[o + j] = 0;
            }
        }
        return keccak256(c);
    }

    function ld(address v, uint256 slot) internal view returns (uint256) {
        return uint256(IExtsload(v).extsload(bytes32(slot)));
    }

    /// nothing recorded below the floor, and the vault's epoch at or above it (c-M2; the fork test's check, live)
    function floorBelowRecords(address v, uint32 floor_) internal view {
        require(uint32(ld(v, 8) >> 40) >= floor_, "vault epoch below the floor");
        for (uint32 e = floor_ - 200; e < floor_; ++e) {
            uint256 r = uint256(keccak256(abi.encode(uint256(e), uint256(29))));
            require(uint40(ld(v, r)) == 0 && uint128(ld(v, r + 4)) == 0, "a record below the floor");
        }
    }

    function run() external returns (WarrantRegistry reg) {
        require(block.chainid == 11_155_111, "Sepolia only");
        require(vm.envOr("REF_INIT_BLOCK", REF_INIT_BLOCK) == REF_INIT_BLOCK, "REF_INIT_BLOCK differs from the log");
        require(masked(K_BUNDLER) == BUNDLER_CODE_HASH && masked(M_BUNDLER) == BUNDLER_CODE_HASH, "bundler hash");
        (Tier memory t,) = Tiers.testing();
        t.REF_POOL = REF_POOL;
        t.REF_SQRT_PRICE = 0;
        uint32 floor_ = uint32(REF_INIT_BLOCK / t.EPOCH);
        floorBelowRecords(K_VAULT, floor_);
        floorBelowRecords(M_VAULT, floor_);
        vm.startBroadcast();
        reg = new WarrantRegistry(FACTORY, IDENTITY, VALIDATION, t, REF_INIT_BLOCK, BUNDLER_CODE_HASH, FEE, SPACING);
        vm.stopBroadcast();
        require(reg.EPOCH_FLOOR() == floor_ && reg.G_REC() == 1_600_000, "deployed constants");
        console2.log("WarrantRegistry", address(reg));
        console2.log("EPOCH_FLOOR", floor_);
        // (g1-evidence r2 e-M2) the runtime code hash of this simulation: its immutables come from these constants and
        // the factory's reads, so the live deploy of the same initcode must have exactly this code hash. The expected
        // immutables below are computed here, not read from the registry, for script/ops/registry_live.py to compare.
        console2.log("SIM_CODEHASH");
        console2.logBytes32(address(reg).codehash);
        console2.log("EXPECT_MANAGER", ITsFactoryReads(FACTORY).POOL_MANAGER());
        console2.log("EXPECT_VAULT_CODE_HASH");
        console2.logBytes32(ITsFactoryReads(FACTORY).VAULT_CODE_HASH());
        console2.log("EXPECT_TIER_MASKED");
        console2.logBytes32(keccak256(abi.encode(t)));
        console2.log("EXPECT_EPOCH", t.EPOCH);
        console2.log("EXPECT_GRID", t.GRID);
    }
}
