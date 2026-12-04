// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Test} from "forge-std/Test.sol";
import {Obs} from "touchstone/types/Obs.sol";
import {ITouchstoneHook} from "touchstone/interfaces/ITouchstoneHook.sol";
import {IIdentityRegistry, IValidationRegistry} from "../../src/interfaces/IERC8004.sol";

interface IVaultT {
    function HOOK() external view returns (address);
    function TIER_HASH() external view returns (bytes32);
    function curator() external view returns (address);
    function EXTENSION() external view returns (address);
    function poke() external;
    function totalSupply() external view returns (uint256);
    function extsload(bytes32 slot) external view returns (bytes32);
}

interface IBundlerT {
    function OWNER() external view returns (address);
    function FACTORY() external view returns (address);
    function vault() external view returns (address);
    function retire() external;
}

interface IRefDriverT {
    function swap(bool zeroForOne, uint256 amountIn, uint160 limit) external;
}

interface IV3PoolT {
    function slot0() external view returns (uint160, int24, uint16, uint16, uint16, uint8, bool);
}

/// @notice A Sepolia fork pinned at a block where the real Touchstone factory, our reference pool and both curators'
///         real vaults exist (kestrel since block 12265321, magpie since 12266063), with the real ERC-8004 registries.
///         Nothing here is a mock: every call goes to the deployed code through the fork. Override the block with
///         env FORK_BLOCK.
abstract contract ForkBase is Test {
    uint256 internal constant DEFAULT_FORK_BLOCK = 12_266_140;

    IIdentityRegistry internal constant IDENTITY = IIdentityRegistry(0x8004A818BFB912233c491871b3d84c89A494BD9e);
    IValidationRegistry internal constant VALIDATION = IValidationRegistry(0x8004Cb1BF31DAf7788923b405b754f57acEB4272);

    address internal constant FACTORY = 0x2A8F5c8B455aacDCB4Aeddf41986f4A60B24a05d;
    address internal constant POOL_MANAGER = 0xE03A1074c86CFeDd5C142C4F04F1a1536e203543;
    address internal constant REF_POOL = 0x206a7412eC32c2DEfdEe8e2C2185413AeeB5Fb12;
    uint256 internal constant REF_POOL_INIT_BLOCK = 12_265_249;
    address internal constant MIRROR_DRIVER = 0x5C79950039a5Ee6551dd430078F8735504Dc83C3;
    address internal constant RELAYER = 0x8c53DdcD411E7a6FF2A8cc061329AAbc4EbfdC81;
    address internal constant DEPLOYER = 0x07F30b8e65938aBC2F728878e8AFc51FfEdB8213;
    address internal constant MUSDC = 0xdDe7E4F51fA544dd3F23e60E8c258fA6868ebcfE;
    address internal constant MWETH = 0xE47C05E3c8013221508eAe78628DfCf623DC93fb;

    // kestrel (SEP_CURATOR1)
    address internal constant K_VAULT = 0x731aD0fCA264f784C812d91580bE4c747f54F1b9;
    address internal constant K_HOOK = 0x72EF34fBf99f4Dae3A3e933bC5623fef57f2e0a0;
    address internal constant K_BUNDLER = 0x35AB2086dE43a305Ce8aD1a9A8796b4c2629f446;
    address internal constant K_OWNER = 0x04039D5CE50180f638D267a70B9D1e1425B72799;
    // magpie (SEP_CURATOR2)
    address internal constant M_VAULT = 0x1A1a9A8eaE9f621ed373A2740220a255C3d041e1;
    address internal constant M_HOOK = 0xE0AB65831D7Bb2612c6dC83Ec53c1Cf0797620a0;
    address internal constant M_BUNDLER = 0x8946919A41f3298441565292575d599Cc9Af5a4F;
    address internal constant M_OWNER = 0x47b62112fb9dc5f51738bbD44d6395AF51b5D168;

    uint256 internal constant EPOCH = 120;
    uint256 internal constant GRID = 20;
    uint256 internal constant SEED_BOND = 1e24 - 1e15;

    // vault storage (lib/touchstone/test/storage/TouchstoneVault.txt)
    uint256 internal constant SLOT_EPOCH = 8; // _epoch u32 @ byte 5
    uint256 internal constant SLOT_BOND = 17; // _bank.bondShares u128 @ 0
    uint256 internal constant SLOT_MODE = 19; // _bank.breaches u32 @0, _bank.mode u8 @4
    uint256 internal constant SLOT_RECORDS = 29; // mapping(uint32 => EpochRecord), 6 slots; bondBurned = slot+4 low 128

    function setUp() public virtual {
        vm.createSelectFork("sepolia", vm.envOr("FORK_BLOCK", DEFAULT_FORK_BLOCK));
    }

    // ------------------------------------------------------------------ reads

    function _obs(address hook) internal view returns (Obs memory) {
        return ITouchstoneHook(hook).obs();
    }

    function _ld(address vault, uint256 slot) internal view returns (uint256) {
        return uint256(IVaultT(vault).extsload(bytes32(slot)));
    }

    function _epochOf(address vault) internal view returns (uint32) {
        return uint32(_ld(vault, SLOT_EPOCH) >> 40);
    }

    function _bond(address vault) internal view returns (uint256) {
        return uint128(_ld(vault, SLOT_BOND));
    }

    function _mode(address vault) internal view returns (uint8) {
        return uint8(_ld(vault, SLOT_MODE) >> 32);
    }

    function _recordSlot(uint32 e) internal pure returns (uint256) {
        return uint256(keccak256(abi.encode(uint256(e), SLOT_RECORDS)));
    }

    function _bondBurned(address vault, uint32 e) internal view returns (uint256) {
        return uint128(_ld(vault, _recordSlot(e) + 4));
    }

    function _recordStart(address vault, uint32 e) internal view returns (uint40) {
        return uint40(_ld(vault, _recordSlot(e)));
    }

    // ------------------------------------------------------------------ time and the keeper

    /// @notice Advances `grids` GRID windows, refreshing each hook and poking each vault once per window (what our
    ///         keeper does live), so references stay fresh and epochs roll.
    function _advance(uint256 grids, address[] memory hooks, address[] memory vaults) internal {
        for (uint256 i; i < grids; ++i) {
            // the cheatcode reads, not block.number/timestamp: via_ir may read those once per test and reuse the value
            vm.roll(vm.getBlockNumber() + GRID);
            vm.warp(vm.getBlockTimestamp() + GRID * 12);
            for (uint256 j; j < hooks.length; ++j) {
                ITouchstoneHook(hooks[j]).refreshRef();
            }
            for (uint256 j; j < vaults.length; ++j) {
                IVaultT(vaults[j]).poke();
            }
        }
    }

    function _both() internal pure returns (address[] memory hooks, address[] memory vaults) {
        hooks = new address[](2);
        vaults = new address[](2);
        (hooks[0], hooks[1], vaults[0], vaults[1]) = (K_HOOK, M_HOOK, K_VAULT, M_VAULT);
    }

    /// @notice Moves the reference pool's price through the mirror's own driver (impersonating the relayer, on the fork
    ///         only), stopped at `sqrtTarget`.
    function _moveRef(uint160 sqrtTarget) internal {
        (uint160 s,,,,,,) = IV3PoolT(REF_POOL).slot0();
        bool down = sqrtTarget < s;
        vm.prank(RELAYER);
        IRefDriverT(MIRROR_DRIVER).swap(down, down ? 2_000_000e6 : 1_000e18, sqrtTarget);
    }

    // ------------------------------------------------------------------ ERC-8004

    /// @notice Registers an ERC-8004 agent owned by `owner` (the registry sets its wallet to the caller).
    function _registerAgent(address owner) internal returns (uint256 id) {
        vm.prank(owner);
        id = IDENTITY.register("warrantine:test-agent");
    }
}
