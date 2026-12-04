// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {VaultKit} from "./VaultKit.sol";
import {IV3PoolT} from "./ForkBase.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {Tier} from "touchstone/types/Tier.sol";
import {TickMath} from "@uniswap/v4-core/src/libraries/TickMath.sol";
import {PoolKey} from "@uniswap/v4-core/src/types/PoolKey.sol";
import {Currency} from "@uniswap/v4-core/src/types/Currency.sol";
import {IHooks} from "@uniswap/v4-core/src/interfaces/IHooks.sol";
import {IUniswapV3PoolOracle} from "touchstone/interfaces/IUniswapV3PoolOracle.sol";

/// @notice A WarrantRegistry deployed on the Sepolia fork against the real factory and the real ERC-8004 registries,
///         plus the owner-side steps of a bind (register, file the request) done the way an owner does them.
abstract contract RegistryBase is VaultKit {
    // keccak256 of the pinned CuratorBundler runtime with its 15 OWNER words zeroed (kestrel's bundler, s2; equal for
    // magpie's, whose OWNER differs: asserted in Bind.t.sol)
    bytes32 internal constant BUNDLER_CODE_HASH = 0xb3c5eb11aabd864c3e89226891eec4b0c3d7b816b32de89fd788c1e2d35d7d87;
    // the live vaults' tiers differ only in REF_SQRT_PRICE, at these ticks (recovered from TIER_HASH, s2)
    int24 internal constant K_REF_TICK = 202_544;
    int24 internal constant M_REF_TICK = 202_423;
    bytes32 internal constant SV = bytes32(uint256(1));

    uint128 internal constant MAX_BURN = uint128(SEED_BOND * 5 / 100);
    uint128 internal constant MIN_BOND = uint128(SEED_BOND / 2);

    WarrantRegistry internal reg;

    function setUp() public virtual override {
        super.setUp();
        reg = _newRegistry();
    }

    function _newRegistry() internal returns (WarrantRegistry) {
        Tier memory t = _testTier(REF_POOL);
        t.REF_SQRT_PRICE = 0;
        return new WarrantRegistry(
            FACTORY, address(IDENTITY), address(VALIDATION), t, REF_POOL_INIT_BLOCK, BUNDLER_CODE_HASH, FEE, SPACING
        );
    }

    function _tierAt(int24 tick) internal view returns (Tier memory t) {
        t = _testTier(REF_POOL);
        t.REF_SQRT_PRICE = TickMath.getSqrtPriceAtTick(tick);
    }

    function _key(address hook) internal view returns (PoolKey memory) {
        IUniswapV3PoolOracle r = IUniswapV3PoolOracle(REF_POOL);
        return PoolKey(Currency.wrap(r.token0()), Currency.wrap(r.token1()), FEE, SPACING, IHooks(hook));
    }

    function _policy(Tier memory t) internal pure returns (WarrantRegistry.Policy memory) {
        return WarrantRegistry.Policy({maxBreaches: 2, maxBondBurn: MAX_BURN, minBond: MIN_BOND, version: 1, tier: t});
    }

    /// @notice The request hash, computed here from spec §3.2 (not by the registry's own code).
    function _rh(WarrantRegistry r, uint256 id, address vault, WarrantRegistry.Policy memory p, bytes32 salt)
        internal
        view
        returns (bytes32)
    {
        bytes32 ph = keccak256(abi.encode(keccak256("warrantine-v1/sepolia-policy"), p));
        return keccak256(
            abi.encode("warrantine-v1/bind", block.chainid, address(r), address(VALIDATION), id, vault, ph, salt)
        );
    }

    /// @notice The owner files the bind request with the Validation registry, naming `r` as validator.
    function _file(address owner, WarrantRegistry r, uint256 id, address vault, WarrantRegistry.Policy memory p, bytes32 salt)
        internal
        returns (bytes32 rh)
    {
        rh = _rh(r, id, vault, p, salt);
        vm.prank(owner);
        VALIDATION.validationRequest(address(r), id, "warrantine:bind", rh);
    }

    struct Agent {
        uint256 id;
        address owner;
        address vault;
        address hook;
        WarrantRegistry.Policy p;
        PoolKey key;
        bytes32 salt;
        bytes32 rh;
    }

    /// @notice A registered agent for a live vault, its request filed (not yet bound).
    function _live(bool kestrel) internal returns (Agent memory a) {
        a.owner = kestrel ? K_OWNER : M_OWNER;
        a.vault = kestrel ? K_VAULT : M_VAULT;
        a.hook = kestrel ? K_HOOK : M_HOOK;
        a.p = _policy(_tierAt(kestrel ? K_REF_TICK : M_REF_TICK));
        a.key = _key(a.hook);
        a.salt = keccak256(abi.encode("salt", a.owner));
        a.id = _registerAgent(a.owner);
        a.rh = _file(a.owner, reg, a.id, a.vault, a.p, a.salt);
    }

    /// @notice A registered agent for a FRESH vault deployed through the real factory by `owner`'s own bundler.
    function _fresh(address owner) internal returns (Agent memory a, Deployed memory d) {
        d = _deploy(owner, _testTier(REF_POOL));
        a.owner = owner;
        a.vault = d.vault;
        a.hook = d.hook;
        a.p = _policy(d.tier);
        a.key = d.key;
        a.salt = keccak256(abi.encode("salt", owner));
        a.id = _registerAgent(owner);
        a.rh = _file(owner, reg, a.id, a.vault, a.p, a.salt);
    }

    function _bind(Agent memory a) internal {
        reg.bind(a.id, a.vault, SV, a.p, a.key, a.salt);
    }

    function _status(uint256 id) internal view returns (WarrantCore.Status s, uint8 r) {
        (s, r,) = reg.status(id);
    }
}
