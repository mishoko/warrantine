// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

// Adapted from Touchstone Reagent `script/deploy/TsDeploy.s.sol` @ 606efac (lib/touchstone-reagent; MIT, (c) 2026
// Mishoko), itself ported from Touchstone `script/demo/DeployDemo.s.sol` @ b893fc6. An early Warrantine spike.
// Changes from the source, and only these:
//   1. The bundler's OWNER is env CURATOR (our curator key), not the signer: the deployer (the mock tokens' minter)
//      deploys `new CuratorBundler(CURATOR, FACTORY)` and pays the seed into it; `deployAndPlace` is `onlyOwner`, so
//      this script does NOT broadcast it. It logs the calldata, which the curator key sends with an explicit gas limit
//      (as Reagent did on 11155111: Glamsterdam pricing, and the RPC caps eth_estimateGas at 50M).
//   2. The vault, extension and hook creation codes come from env VAULT_CODE / EXT_CODE / HOOK_CODE (hex) and are
//      checked against the existing factory's VAULT/EXTENSION/HOOK_CODE_HASH, instead of `type(...).creationCode`:
//      Warrantine's build (other remappings, so other metadata) need not reproduce the hashes the factory pins.
//      The codes are taken from Reagent's X_B `deployAndPlace` calldata on Sepolia (tx 0x6bb6248a…cb49).
//   3. FACTORY is required (the existing Sepolia factory); no new factory, DEPLOY_VAULT and the BUNDLER-of-signer path
//      are dropped. Optional BUNDLER: an existing bundler (OWNER == CURATOR, unused) to rebuild the calldata only.
//   4. Chain constants inlined from Reagent `script/deploy/Chains.sol` (its `touchstone-script/` remapping is not ours).
import {Script, console2} from "forge-std/Script.sol";
import {TickMath} from "@uniswap/v4-core/src/libraries/TickMath.sol";
import {Currency} from "@uniswap/v4-core/src/types/Currency.sol";
import {LiquidityAmounts} from "@uniswap/v4-periphery/src/libraries/LiquidityAmounts.sol";
import {SqrtPriceMath} from "@uniswap/v4-core/src/libraries/SqrtPriceMath.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ITouchstoneFactory, HookArgs, SeedParams} from "touchstone/interfaces/ITouchstoneFactory.sol";
import {IUniswapV3PoolOracle} from "touchstone/interfaces/IUniswapV3PoolOracle.sol";
import {CuratorBundler, DeployArgs} from "touchstone/periphery/CuratorBundler.sol";
import {PreSwap} from "touchstone/types/PreSwap.sol";
import {Tier} from "touchstone/types/Tier.sol";
import {HookMining} from "../../../lib/touchstone/script/Mine.s.sol";
import {Tiers} from "../../../lib/touchstone/script/Tiers.sol";
import {DemoToken} from "../../../lib/touchstone/script/demo/DemoKit.sol";

interface IV3Slot0 {
    function slot0() external view returns (uint160, int24, uint16, uint16, uint16, uint8, bool);
}

interface IFactoryHashes {
    function VAULT_CODE_HASH() external view returns (bytes32);
    function EXTENSION_CODE_HASH() external view returns (bytes32);
    function HOOK_CODE_HASH() external view returns (bytes32);
    function POOL_MANAGER() external view returns (address);
}

contract WtTsDeploy is Script {
    address internal constant SEPOLIA_POOL_MANAGER = 0xE03A1074c86CFeDd5C142C4F04F1a1536e203543;
    uint24 internal constant FEE = 500;
    int24 internal constant SPACING = 10;
    uint256 internal constant SEED1 = 2e18;
    // script storage, not locals (the source's stack-limit note)
    uint256 internal pk;
    address internal me;
    address internal curatorKey;
    bytes internal vaultCode;
    bytes internal extCode;
    bytes internal hookCode;

    error History();
    error NotDemoToken();
    error Decimals();
    error Cardinality(uint16 have, uint16 want);

    function run() external {
        require(block.chainid == 11155111, "Sepolia only");
        address refPool = vm.envAddress("REF_POOL");
        address factory = vm.envAddress("FACTORY");
        curatorKey = vm.envAddress("CURATOR");
        vaultCode = vm.envBytes("VAULT_CODE");
        extCode = vm.envBytes("EXT_CODE");
        hookCode = vm.envBytes("HOOK_CODE");
        IFactoryHashes fh = IFactoryHashes(factory);
        require(keccak256(vaultCode) == fh.VAULT_CODE_HASH(), "vault code hash");
        require(keccak256(extCode) == fh.EXTENSION_CODE_HASH(), "extension code hash");
        require(keccak256(hookCode) == fh.HOOK_CODE_HASH(), "hook code hash");
        require(fh.POOL_MANAGER() == SEPOLIA_POOL_MANAGER, "pool manager");

        (Tier memory t, uint256 blocktime) = Tiers.testing();
        t.REF_POOL = refPool;
        int24 refTick = _twap(refPool, t.REF_WINDOW);
        uint32[] memory ago = new uint32[](2);
        ago[0] = t.GRID_SEC + t.REF_WINDOW;
        try IUniswapV3PoolOracle(refPool).observe(ago) {} catch {
            revert History();
        }
        uint160 seedSqrt = TickMath.getSqrtPriceAtTick(refTick);
        t.REF_SQRT_PRICE = seedSqrt;
        Tiers.check(t, blocktime);

        IUniswapV3PoolOracle r = IUniswapV3PoolOracle(refPool);
        IERC20 t0 = IERC20(r.token0());
        IERC20 t1 = IERC20(r.token1());
        pk = vm.envUint("BROADCAST_PK");
        me = vm.addr(pk);
        if (DemoToken(address(t0)).minter() != me || DemoToken(address(t1)).minter() != me) revert NotDemoToken();
        if (DemoToken(address(t0)).decimals() != 6 || DemoToken(address(t1)).decimals() != 18) revert Decimals();
        (,,, uint16 card,,,) = IV3Slot0(refPool).slot0();
        if (card < t.MIN_CARD) revert Cardinality(card, t.MIN_CARD);

        address eb = vm.envOr("BUNDLER", address(0));
        bool fresh = eb == address(0);
        vm.startBroadcast(pk);
        CuratorBundler bundler = fresh ? new CuratorBundler(curatorKey, ITouchstoneFactory(factory)) : CuratorBundler(eb);
        vm.stopBroadcast();
        require(bundler.OWNER() == curatorKey && address(bundler.FACTORY()) == factory, "bundler owner/factory");
        require(address(bundler.vault()) == address(0), "bundler already deployed its vault");
        console2.log("factory", factory);
        console2.log("bundler (curator)", address(bundler));
        console2.log("bundler OWNER", bundler.OWNER());

        bytes32 saltV = bytes32(uint256(1));
        HookArgs memory args = HookArgs({
            poolManager: SEPOLIA_POOL_MANAGER,
            vault: HookMining.vaultAddress(factory, address(bundler), saltV, vaultCode),
            currency0: Currency.wrap(address(t0)),
            currency1: Currency.wrap(address(t1)),
            fee: FEE,
            tickSpacing: SPACING,
            seedSqrtPriceX96: seedSqrt,
            tier: t
        });
        (bytes32 saltH, address hookAddr) = HookMining.mine(factory, address(bundler), hookCode, args, 0);

        int24 cc = refTick / SPACING * SPACING;
        if (refTick < 0 && refTick % SPACING != 0) cc -= SPACING;
        int24 lo = cc - t.W_TICKS / 2;
        int24 hi = cc + t.W_TICKS / 2;
        SeedParams memory seed = _seed(seedSqrt, lo, hi, address(bundler));
        if (fresh) {
            vm.startBroadcast(pk);
            t0.transfer(address(bundler), seed.a0 + seed.wit0);
            t1.transfer(address(bundler), seed.a1 + seed.wit1);
            vm.stopBroadcast();
        }
        require(t0.balanceOf(address(bundler)) >= seed.a0 + seed.wit0, "bundler token0");
        require(t1.balanceOf(address(bundler)) >= seed.a1 + seed.wit1, "bundler token1");
        bytes memory data = abi.encodeCall(
            CuratorBundler.deployAndPlace,
            (DeployArgs(vaultCode, extCode, hookCode, args, saltV, saltH, seed), lo, hi, PreSwap(false, false, 0), type(uint256).max)
        );

        console2.log("vault (predicted)", args.vault);
        console2.log("hook (predicted)", hookAddr);
        console2.log("TIER_HASH (predicted)");
        console2.logBytes32(keccak256(abi.encode(t)));
        console2.log("m_perBlock", uint256(t.m_perBlock));
        console2.log("reference tick", int256(refTick));
        console2.log("range lo", int256(lo));
        console2.log("range hi", int256(hi));
        console2.log("seed a0", seed.a0);
        console2.log("seed a1", seed.a1);
        console2.log("DEPLOY_CALLDATA_BEGIN");
        console2.logBytes(data);
        console2.log("DEPLOY_CALLDATA_END");
    }

    function _seed(uint160 seedSqrt, int24 lo, int24 hi, address bundler) internal pure returns (SeedParams memory) {
        uint160 sa = TickMath.getSqrtPriceAtTick(lo);
        uint160 sb = TickMath.getSqrtPriceAtTick(hi);
        uint128 l = LiquidityAmounts.getLiquidityForAmount1(sa, seedSqrt, SEED1);
        uint256 a0 = SqrtPriceMath.getAmount0Delta(seedSqrt, sb, l, true);
        uint256 a1 = SqrtPriceMath.getAmount1Delta(sa, seedSqrt, l, true);
        return SeedParams({a0: a0 * 101 / 100 + 1, a1: a1 * 101 / 100 + 1, curator: bundler, wit0: 1e6, wit1: 1e12});
    }

    function _twap(address pool, uint32 window) internal view returns (int24) {
        uint32[] memory ago = new uint32[](2);
        ago[0] = window;
        (int56[] memory cum,) = IUniswapV3PoolOracle(pool).observe(ago);
        int56 d = cum[1] - cum[0];
        int24 tick = int24(d / int56(uint56(window)));
        if (d < 0 && d % int56(uint56(window)) != 0) --tick;
        return tick;
    }
}
