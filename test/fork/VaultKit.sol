// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {ForkBase} from "./ForkBase.sol";
import {TickMath} from "@uniswap/v4-core/src/libraries/TickMath.sol";
import {Currency} from "@uniswap/v4-core/src/types/Currency.sol";
import {PoolKey} from "@uniswap/v4-core/src/types/PoolKey.sol";
import {IHooks} from "@uniswap/v4-core/src/interfaces/IHooks.sol";
import {LiquidityAmounts} from "@uniswap/v4-periphery/src/libraries/LiquidityAmounts.sol";
import {SqrtPriceMath} from "@uniswap/v4-core/src/libraries/SqrtPriceMath.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ITouchstoneFactory, HookArgs, SeedParams} from "touchstone/interfaces/ITouchstoneFactory.sol";
import {IUniswapV3PoolOracle} from "touchstone/interfaces/IUniswapV3PoolOracle.sol";
import {CuratorBundler, DeployArgs} from "touchstone/periphery/CuratorBundler.sol";
import {PreSwap} from "touchstone/types/PreSwap.sol";
import {Tier} from "touchstone/types/Tier.sol";
import {HookMining} from "../../lib/touchstone/script/Mine.s.sol";
import {Tiers} from "../../lib/touchstone/script/Tiers.sol";

interface IMintable {
    function mint(address to, uint256 amount) external;
}

/// @notice Deploys fresh Touchstone vaults on the fork through the REAL factory, by the path our live vaults took
///         (script/spike/sepolia/WtTsDeploy.s.sol): a CuratorBundler owned by `owner`, seeded by the minter, then the
///         owner's `deployAndPlace`. Variants (another tier, another reference pool, another deployer contract) build
///         the outsiders' vaults the attack cells need.
abstract contract VaultKit is ForkBase {
    uint24 internal constant FEE = 500;
    int24 internal constant SPACING = 10;
    // the next deploy's pool fee and tick spacing (an outsider may pick its own)
    uint24 internal kitFee = FEE;
    int24 internal kitSpacing = SPACING;

    struct Deployed {
        address vault;
        address hook;
        address bundler;
        Tier tier;
        PoolKey key;
        bytes32 saltV;
    }

    function _codes() internal view returns (bytes memory v, bytes memory x, bytes memory h) {
        v = vm.parseBytes(vm.readFile("test/fixtures/touchstone/vault.hex"));
        x = vm.parseBytes(vm.readFile("test/fixtures/touchstone/extension.hex"));
        h = vm.parseBytes(vm.readFile("test/fixtures/touchstone/hook.hex"));
    }

    /// @notice The TEST tier on `refPool` with the reference price at the pool's TWAP (what our live vaults use).
    function _testTier(address refPool) internal view returns (Tier memory t) {
        (t,) = Tiers.testing();
        t.REF_POOL = refPool;
        t.REF_SQRT_PRICE = TickMath.getSqrtPriceAtTick(_twap(refPool, t.REF_WINDOW));
    }

    function _deploy(address owner, Tier memory t) internal returns (Deployed memory d) {
        vm.prank(DEPLOYER);
        CuratorBundler b = new CuratorBundler(owner, ITouchstoneFactory(FACTORY));
        d = _deployVia(address(b), owner, t);
    }

    /// @notice `deployer` is the factory's caller (a CuratorBundler, or an outsider's own contract with the same
    ///         `deployAndPlace` entry); `owner` sends it.
    /// @notice One deploy's working values, kept in memory (not on the stack).
    struct Plan {
        bytes vc;
        bytes xc;
        bytes hc;
        HookArgs args;
        bytes32 saltH;
        address hook;
        int24 lo;
        int24 hi;
        SeedParams seed;
    }

    function _deployVia(address deployer, address owner, Tier memory t) internal returns (Deployed memory d) {
        Plan memory pl;
        (pl.vc, pl.xc, pl.hc) = _codes();
        pl.args = _hookArgs(deployer, t, pl.vc);
        (pl.saltH, pl.hook) = HookMining.mine(FACTORY, deployer, pl.hc, pl.args, 0);
        (pl.lo, pl.hi) = _range(t);
        pl.seed = _seed(t.REF_SQRT_PRICE, pl.lo, pl.hi, deployer);
        _fund(t.REF_POOL, deployer, pl.seed);
        _place(deployer, owner, pl);
        d.tier = t;
        d.bundler = deployer;
        d.saltV = bytes32(uint256(1));
        d.vault = pl.args.vault;
        d.hook = pl.hook;
        d.key = PoolKey(pl.args.currency0, pl.args.currency1, kitFee, kitSpacing, IHooks(pl.hook));
    }

    function _place(address deployer, address owner, Plan memory pl) internal {
        vm.prank(owner);
        CuratorBundler(deployer).deployAndPlace(
            DeployArgs(pl.vc, pl.xc, pl.hc, pl.args, bytes32(uint256(1)), pl.saltH, pl.seed),
            pl.lo,
            pl.hi,
            PreSwap(false, false, 0),
            type(uint256).max
        );
    }

    function _hookArgs(address deployer, Tier memory t, bytes memory vc) internal view returns (HookArgs memory) {
        IUniswapV3PoolOracle r = IUniswapV3PoolOracle(t.REF_POOL);
        return HookArgs({
            poolManager: POOL_MANAGER,
            vault: HookMining.vaultAddress(FACTORY, deployer, bytes32(uint256(1)), vc),
            currency0: Currency.wrap(r.token0()),
            currency1: Currency.wrap(r.token1()),
            fee: kitFee,
            tickSpacing: kitSpacing,
            seedSqrtPriceX96: t.REF_SQRT_PRICE,
            tier: t
        });
    }

    function _range(Tier memory t) internal view returns (int24 lo, int24 hi) {
        int24 refTick = TickMath.getTickAtSqrtPrice(t.REF_SQRT_PRICE);
        int24 cc = refTick / kitSpacing * kitSpacing;
        if (refTick < 0 && refTick % kitSpacing != 0) cc -= kitSpacing;
        lo = cc - t.W_TICKS / 2;
        hi = cc + t.W_TICKS / 2;
    }

    function _fund(address refPool, address deployer, SeedParams memory seed) internal {
        IUniswapV3PoolOracle r = IUniswapV3PoolOracle(refPool);
        vm.startPrank(DEPLOYER);
        IMintable(r.token0()).mint(deployer, seed.a0 + seed.wit0);
        IMintable(r.token1()).mint(deployer, seed.a1 + seed.wit1);
        vm.stopPrank();
    }

    function _seed(uint160 seedSqrt, int24 lo, int24 hi, address bundler) internal pure returns (SeedParams memory) {
        uint160 sa = TickMath.getSqrtPriceAtTick(lo);
        uint160 sb = TickMath.getSqrtPriceAtTick(hi);
        uint128 l = LiquidityAmounts.getLiquidityForAmount1(sa, seedSqrt, 2e18);
        uint256 a0 = SqrtPriceMath.getAmount0Delta(seedSqrt, sb, l, true);
        uint256 a1 = SqrtPriceMath.getAmount1Delta(sa, seedSqrt, l, true);
        return SeedParams({a0: a0 * 101 / 100 + 1, a1: a1 * 101 / 100 + 1, curator: bundler, wit0: 1e6, wit1: 1e12});
    }

    function _twap(address pool, uint32 window) internal view returns (int24) {
        uint32[] memory ago = new uint32[](2);
        ago[0] = window;
        (int56[] memory cum,) = IUniswapV3PoolOracle(pool).observe(ago);
        int56 dlt = cum[1] - cum[0];
        int24 tick = int24(dlt / int56(uint56(window)));
        if (dlt < 0 && dlt % int56(uint56(window)) != 0) --tick;
        return tick;
    }
}
