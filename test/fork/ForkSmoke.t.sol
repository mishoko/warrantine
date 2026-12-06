// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {ForkBase, IVaultT, IBundlerT} from "./ForkBase.sol";
import {Obs} from "touchstone/types/Obs.sol";

/// @notice The fixture's reads agree with the deployed code: the slots the tests rely on decode to the values the
///         contracts themselves report, and the keeper loop rolls epochs.
contract ForkSmokeTest is ForkBase {
    function test_slots_match_the_deployed_vaults() public view {
        for (uint256 i; i < 2; ++i) {
            (address v, address h, address b, address o) =
                i == 0 ? (K_VAULT, K_HOOK, K_BUNDLER, K_OWNER) : (M_VAULT, M_HOOK, M_BUNDLER, M_OWNER);
            assertEq(IVaultT(v).HOOK(), h, "vault.HOOK");
            assertEq(IVaultT(v).curator(), b, "vault.curator (slot 10)");
            assertEq(address(uint160(_ld(v, 10))), b, "slot 10 = curator");
            assertEq(IBundlerT(b).OWNER(), o, "bundler.OWNER");
            assertEq(IBundlerT(b).vault(), v, "bundler.vault");
            Obs memory o_ = _obs(h);
            assertEq(_epochOf(v), o_.epoch, "slot 8 epoch = hook epoch while poked");
            assertEq(_mode(v), 0, "NORMAL");
            assertGt(_bond(v), SEED_BOND / 2, "bond");
            assertLe(_bond(v), SEED_BOND, "bond <= seed bond");
            // the seed record: start = the seed block, inside its own epoch's block range
            uint32 e = _epochOf(v);
            uint32 first;
            for (uint32 x = uint32(REF_POOL_INIT_BLOCK / EPOCH); x <= e; ++x) {
                if (_recordStart(v, x) != 0) {
                    first = x;
                    break;
                }
            }
            assertGt(first, 0, "a seed record exists");
            assertEq(uint256(_recordStart(v, first)) / EPOCH, first, "the seed record opens in its own epoch");
            // every bond share burned since seed is in the records (the open one included)
            uint256 burned;
            for (uint32 x = first; x <= e; ++x) {
                burned += _bondBurned(v, x);
            }
            assertEq(SEED_BOND - _bond(v), burned, "seed bond - bond = sum of recorded bond burns (no top-up yet)");
        }
    }

    function test_keeper_loop_rolls_epochs() public {
        (address[] memory hooks, address[] memory vaults) = _both();
        uint32 e0 = _epochOf(K_VAULT);
        _advance(EPOCH / GRID + 1, hooks, vaults);
        assertGt(_epochOf(K_VAULT), e0, "the epoch advanced");
        assertTrue(_obs(K_HOOK).refFresh, "fresh after the keeper");
        assertEq(_obs(K_HOOK).breachSeq, 0, "no breach from keeping alone");
    }
}

import {VaultKit} from "./VaultKit.sol";

/// @notice A fresh vault deployed through the real factory on the fork has the live vaults' shape.
contract VaultKitSmokeTest is VaultKit {
    function test_fresh_vault_through_the_real_factory() public {
        address owner = address(0xA11CE5);
        Deployed memory d = _deploy(owner, _testTier(REF_POOL));
        assertEq(IVaultT(d.vault).HOOK(), d.hook);
        assertEq(IVaultT(d.vault).curator(), d.bundler);
        assertEq(IBundlerT(d.bundler).OWNER(), owner);
        assertEq(IVaultT(d.vault).TIER_HASH(), keccak256(abi.encode(d.tier)));
        // only the OWNER words differ from kestrel's bundler code (the masked-code check's premise)
        bytes memory a = d.bundler.code;
        bytes memory b = K_BUNDLER.code;
        assertEq(a.length, b.length, "same bundler code length");
    }
}
