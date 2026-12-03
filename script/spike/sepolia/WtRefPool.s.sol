// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

// Adapted from Touchstone Reagent `script/deploy/RefPool.s.sol` @ 606efac (lib/touchstone-reagent; MIT, (c) 2026
// Mishoko), itself ported from Touchstone `script/demo/DemoRef.s.sol` @ b893fc6. G0 spike (f), Warrantine.
// Changes from the source, and only these:
//   1. The mock tokens are NOT deployed: the existing Sepolia mUSDC/mWETH (env MUSDC, MWETH; minter = our deployer)
//      are reused, so the new pool prices the same pair a Touchstone vault on these tokens trades.
//   2. The v3 fee is env REF_FEE (default 100): the 500 pool on this pair is Reagent's shared reference 0x7e7d…8610,
//      which Warrantine must never touch (R-02), so a fresh pool needs another fee tier. Full range follows its spacing.
//   3. The start price is env START_SQRT (sqrtPriceX96 in mUSDC/mWETH orientation), seeded from the mainnet v4
//      ETH/USDC reading (G0 e), instead of the fixed 3,000 USDC tick.
//   4. The key is read from env BROADCAST_PK (as Reagent's TsDeploy), not passed on argv.
//   5. No minting to the deployer (it already holds the mock tokens) and no new tokens.
// Run (dry run first, then add --broadcast --skip-simulation --slow under the deployer lock).
import {Script, console2} from "forge-std/Script.sol";
import {DemoToken, IV3Factory, IV3Pool, RefDriver} from "../../../lib/touchstone/script/demo/DemoKit.sol";
import {Tiers} from "../../../lib/touchstone/script/Tiers.sol";
import {Tier} from "touchstone/types/Tier.sol";

interface IV3FactorySpacing {
    function feeAmountTickSpacing(uint24 fee) external view returns (int24);
}

contract WtRefPool is Script {
    // Reagent script/deploy/Chains.sol (Sepolia v3 factory, checked live there in its s2)
    address internal constant SEPOLIA_V3_FACTORY = 0x0227628f3F023bb0B980b67D528571c95c6DaC1c;
    int24 internal constant MAX_TICK = 887_272;
    uint128 internal constant DEPTH_L = 5.5e16; // as the source

    function run() external {
        require(block.chainid == 11155111, "Sepolia only");
        DemoToken usdc = DemoToken(vm.envAddress("MUSDC"));
        DemoToken weth = DemoToken(vm.envAddress("MWETH"));
        uint24 fee = uint24(vm.envOr("REF_FEE", uint256(100)));
        uint160 startSqrt = uint160(vm.envUint("START_SQRT"));
        (Tier memory tier_,) = Tiers.testing();
        uint16 minCard = tier_.MIN_CARD;
        require(address(usdc) < address(weth), "order");
        require(usdc.decimals() == 6 && weth.decimals() == 18, "decimals");
        int24 spacing = IV3FactorySpacing(SEPOLIA_V3_FACTORY).feeAmountTickSpacing(fee);
        require(spacing > 0, "fee not enabled");
        require(IV3Factory(SEPOLIA_V3_FACTORY).getPool(address(usdc), address(weth), fee) == address(0), "pool exists");
        int24 fullHi = MAX_TICK / spacing * spacing;

        uint256 pk = vm.envUint("BROADCAST_PK"); // the key stays in the environment, never on argv (as Reagent s6)
        address me = vm.addr(pk);
        vm.startBroadcast(pk);
        require(usdc.minter() == me && weth.minter() == me, "minter");
        IV3Pool pool = IV3Pool(IV3Factory(SEPOLIA_V3_FACTORY).createPool(address(usdc), address(weth), fee));
        pool.initialize(startSqrt);
        for (uint16 k = 250; k < minCard; k += 250) {
            pool.increaseObservationCardinalityNext(k);
        }
        pool.increaseObservationCardinalityNext(minCard);
        RefDriver driver = new RefDriver(me, pool);
        usdc.mint(address(driver), 10_000_000e6);
        weth.mint(address(driver), 5_000e18);
        // an in-range mint in a later block writes an observation, which also activates the grown cardinality
        driver.addLiquidity(-fullHi, fullHi, DEPTH_L);
        vm.stopBroadcast();

        console2.log("mUSDC (token0)", address(usdc));
        console2.log("mWETH (token1)", address(weth));
        console2.log("fee", uint256(fee));
        console2.log("v3 reference pool", address(pool));
        console2.log("RefDriver", address(driver));
    }
}
