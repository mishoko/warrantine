// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Script, console2} from "forge-std/Script.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {IIdentityRegistry, IValidationRegistry} from "../../src/interfaces/IERC8004.sol";
import {Tier} from "touchstone/types/Tier.sol";
import {Tiers} from "../../lib/touchstone/script/Tiers.sol";
import {TickMath} from "@uniswap/v4-core/src/libraries/TickMath.sol";
import {PoolKey} from "@uniswap/v4-core/src/types/PoolKey.sol";
import {Currency} from "@uniswap/v4-core/src/types/Currency.sol";
import {IHooks} from "@uniswap/v4-core/src/interfaces/IHooks.sol";

/// @notice PLAN ONLY (never broadcast): for one live curator whose agent is already registered, computes the
///         pre-registered policy (spec §3.6: maxBreaches 2, maxBondBurn 5% and minBond 50% of the seed bond, version 1,
///         the vault's own tier), the request hash, and the calldata of `validationRequest` and `bind`. It then runs
///         both, in this simulation only, as the agent's owner, and checks the result (bound to this vault, these
///         terms, not UNBOUND). script/ops/registry_live.py sends the printed calldata from the curator's keystore.
///         Env: REGISTRY, AGENT_ID, OWNER (the curator key = the NFT owner, ruling s2), VAULT, HOOK, REF_TICK, SALT.
contract BindLive is Script {
    IIdentityRegistry internal constant IDENTITY = IIdentityRegistry(0x8004A818BFB912233c491871b3d84c89A494BD9e);
    IValidationRegistry internal constant VALIDATION = IValidationRegistry(0x8004Cb1BF31DAf7788923b405b754f57acEB4272);
    address internal constant REF_POOL = 0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12;
    address internal constant MUSDC = 0xdDe7E4F51fA544dd3F23e60E8c258fA6868ebcfE;
    address internal constant MWETH = 0xE47C05E3c8013221508eAe78628DfCf623DC93fb;
    string internal constant REQUEST_URI = "warrantine:bind";

    function run() external {
        require(block.chainid == 11_155_111, "Sepolia only");
        WarrantRegistry reg = WarrantRegistry(vm.envAddress("REGISTRY"));
        uint256 id = vm.envUint("AGENT_ID");
        address owner = vm.envAddress("OWNER");
        address vault = vm.envAddress("VAULT");
        address hook = vm.envAddress("HOOK");
        int24 refTick = int24(vm.envInt("REF_TICK"));
        bytes32 salt = vm.envBytes32("SALT");
        require(salt != bytes32(0), "a fresh random salt");
        require(IDENTITY.ownerOf(id) == owner, "the agent's owner is the curator key");
        require(IDENTITY.getAgentWallet(id) == owner, "the agent wallet is the curator key");

        (Tier memory t,) = Tiers.testing();
        t.REF_POOL = REF_POOL;
        t.REF_SQRT_PRICE = TickMath.getSqrtPriceAtTick(refTick);
        WarrantRegistry.Policy memory p = WarrantRegistry.Policy({
            maxBreaches: 2,
            maxBondBurn: uint128(reg.MAX_BOND_BURN()),
            minBond: uint128(reg.SEED_BOND() / 2),
            version: 1,
            tier: t
        });
        // the pre-registered terms as literals (audits/preregistration.json warrant_parameters.sepolia: 2 breaches, 5%
        // and 50% of the seed bond), never only the deployed registry's own getters (g1-evidence r2 e-M2)
        uint256 seed = 1e24 - 1e15;
        require(reg.SEED_BOND() == seed && p.maxBondBurn == seed * 5 / 100 && p.minBond == seed / 2, "pre-registered terms");
        require(reg.POLICY_TYPEHASH() == keccak256("warrantine-v1/sepolia-policy"), "policy typehash");
        PoolKey memory key = PoolKey(Currency.wrap(MUSDC), Currency.wrap(MWETH), 500, 10, IHooks(hook));
        bytes32 ph = keccak256(abi.encode(reg.POLICY_TYPEHASH(), p));
        bytes32 rh = keccak256(
            abi.encode("warrantine-v1/bind", block.chainid, address(reg), address(VALIDATION), id, vault, ph, salt)
        );
        bytes memory reqData = abi.encodeCall(IValidationRegistry.validationRequest, (address(reg), id, REQUEST_URI, rh));
        bytes memory bindData = abi.encodeCall(WarrantRegistry.bind, (id, vault, bytes32(uint256(1)), p, key, salt));

        // the simulation: file, bind, and check (state here is never broadcast)
        vm.startPrank(owner);
        // FILED: the request is on chain already (registry_live.py `send` re-simulates the bind just before sending it)
        if (!vm.envOr("FILED", false)) {
            (bool ok1,) = address(VALIDATION).call(reqData);
            require(ok1, "validationRequest simulation");
        }
        (bool ok2, bytes memory err) = address(reg).call(bindData);
        if (!ok2) {
            console2.logBytes(err);
            revert("bind simulation");
        }
        vm.stopPrank();
        WarrantRegistry.Warrant memory w = reg.warrant(id);
        require(reg.agentOf(vault) == id && w.vault == vault && w.requestHash == rh && w.policyHash == ph, "bound");
        require(w.maxBondBurn == p.maxBondBurn && w.minBond == p.minBond && w.maxBreaches == 2, "terms");
        (WarrantCore.Status s, uint8 r,) = reg.status(id);
        require(s != WarrantCore.Status.UNBOUND, "status");

        console2.log("PLAN_STATUS", uint256(uint8(s)), uint256(r));
        console2.log("PLAN_BLOCK", block.number);
        console2.log("PLAN_POLICY_HASH");
        console2.logBytes32(ph);
        console2.log("PLAN_REQUEST_HASH");
        console2.logBytes32(rh);
        console2.log("PLAN_REQUEST_CALLDATA");
        console2.logBytes(reqData);
        console2.log("PLAN_BIND_CALLDATA");
        console2.logBytes(bindData);
        console2.log("PLAN_MAX_BOND_BURN", uint256(p.maxBondBurn));
        console2.log("PLAN_MIN_BOND", uint256(p.minBond));
    }
}
