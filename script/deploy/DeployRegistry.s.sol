// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Script, console2} from "forge-std/Script.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {Tier} from "touchstone/types/Tier.sol";
import {Tiers} from "../../lib/touchstone/script/Tiers.sol";

/// @notice Deploys WarrantRegistry with every referee constant fixed (spec §3.3, §4.2 decisions 1, 2, 8).
///         Env: REF_INIT_BLOCK (the reference pool's Initialize block, read from chain by the caller).
///         Refuses unless the masked code of BOTH live bundlers hashes to the constant it deploys with.
contract DeployRegistry is Script {
    address internal constant FACTORY = 0x2A8F5c8B455aacDCB4Aeddf41986f4A60B24a05d;
    address internal constant IDENTITY = 0x8004A818BFB912233c491871b3d84c89A494BD9e;
    address internal constant VALIDATION = 0x8004Cb1BF31DAf7788923b405b754f57acEB4272;
    address internal constant REF_POOL = 0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12;
    address internal constant K_BUNDLER = 0x35AB2086dE43a305Ce8aD1a9A8796b4c2629f446;
    address internal constant M_BUNDLER = 0x8946919A41f3298441565292575d599Cc9Af5a4F;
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

    function run() external returns (WarrantRegistry reg) {
        require(masked(K_BUNDLER) == BUNDLER_CODE_HASH && masked(M_BUNDLER) == BUNDLER_CODE_HASH, "bundler hash");
        (Tier memory t,) = Tiers.testing();
        t.REF_POOL = REF_POOL;
        t.REF_SQRT_PRICE = 0;
        uint256 init = vm.envUint("REF_INIT_BLOCK");
        vm.startBroadcast();
        reg = new WarrantRegistry(FACTORY, IDENTITY, VALIDATION, t, init, BUNDLER_CODE_HASH, FEE, SPACING);
        vm.stopBroadcast();
        console2.log("WarrantRegistry", address(reg));
    }
}
