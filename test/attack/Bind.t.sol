// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {RegistryBase} from "../fork/RegistryBase.sol";
import {WarrantRegistry} from "../../src/WarrantRegistry.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {IVaultT} from "../fork/ForkBase.sol";
import {IIdentityRegistry} from "../../src/interfaces/IERC8004.sol";
import {Tier} from "touchstone/types/Tier.sol";
import {PoolKey} from "@uniswap/v4-core/src/types/PoolKey.sol";
import {IHooks} from "@uniswap/v4-core/src/interfaces/IHooks.sol";
import {CuratorBundler} from "touchstone/periphery/CuratorBundler.sol";
import {ITouchstoneFactory} from "touchstone/interfaces/ITouchstoneFactory.sol";

/// @notice An outsider's bundler: the pinned CuratorBundler plus one extra function (any code change).
contract EvilBundler is CuratorBundler {
    constructor(address o, ITouchstoneFactory f) CuratorBundler(o, f) {}

    function backdoor() external pure returns (uint256) {
        return 1;
    }
}

/// @notice A contract that answers every view a vault answers with kestrel's values.
contract FakeVault {
    function curator() external pure returns (address) {
        return 0x35AB2086dE43a305Ce8aD1a9A8796b4c2629f446;
    }

    function TIER_HASH() external view returns (bytes32) {
        return IVaultT(0x731aD0fCA264f784C812d91580bE4c747f54F1b9).TIER_HASH();
    }

    function HOOK() external pure returns (address) {
        return 0x72EF34fBf99f4Dae3A3e933bC5623fef57f2e0a0;
    }

    function EXTENSION() external view returns (address) {
        return IVaultT(0x731aD0fCA264f784C812d91580bE4c747f54F1b9).EXTENSION();
    }
}

/// @notice B1 (bind front-run), A1 (fake vault), A2 (own tier / key), A5 (request squatting), A9 (borrowed agentId),
///         plus the bind bounds. Each cell asserts the attack fails AND has a positive control.
contract BindTest is RegistryBase {
    // ------------------------------------------------------------------ positive controls

    function test_PC_both_live_vaults_bind() public {
        Agent memory k = _live(true);
        Agent memory m = _live(false);
        _bind(k);
        _bind(m);
        assertEq(reg.agentOf(K_VAULT), k.id);
        assertEq(reg.agentOf(M_VAULT), m.id);
        WarrantRegistry.Warrant memory w = reg.warrant(k.id);
        assertEq(w.requestHash, k.rh, "the stored request hash is the one the owner filed");
        assertEq(w.synced, uint32(REF_POOL_INIT_BLOCK / EPOCH), "synced starts at EPOCH_FLOOR");
        assertEq(w.wallet, K_OWNER);
        (WarrantCore.Status s,) = _status(k.id);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE), "kestrel is ACTIVE");
    }

    function test_PC_fresh_vault_with_another_owner_binds() public {
        (Agent memory a,) = _fresh(address(0xB0B));
        _bind(a);
        assertEq(reg.agentOf(a.vault), a.id);
    }

    function test_PC_masked_bundler_hash_is_owner_independent() public view {
        // the two live bundlers have different OWNERs and the same masked hash (the constant in RegistryBase)
        assertTrue(IVaultT(K_VAULT).curator() != IVaultT(M_VAULT).curator());
        assertEq(K_BUNDLER.code.length, M_BUNDLER.code.length);
        assertTrue(keccak256(K_BUNDLER.code) != keccak256(M_BUNDLER.code), "the raw codes differ (OWNER)");
    }

    // ------------------------------------------------------------------ B1: front-run with other terms

    function test_B1_other_policy_reverts() public {
        Agent memory a = _live(true);
        WarrantRegistry.Policy memory p2 = _copy(a.p);
        p2.maxBreaches = 1; // a stricter-looking but different policy
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        reg.bind(a.id, a.vault, SV, p2, a.key, a.salt);
        p2 = _copy(a.p);
        p2.version = 2;
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        reg.bind(a.id, a.vault, SV, p2, a.key, a.salt);
        _bind(a); // PC
    }

    function test_B1_other_subject_reverts() public {
        // the owner filed for kestrel's vault; binding the same agent to magpie's vault fails (wallet AND request)
        Agent memory a = _live(true);
        Agent memory m = _live(false);
        vm.expectRevert(WarrantRegistry.BadWallet.selector);
        reg.bind(a.id, M_VAULT, SV, m.p, m.key, a.salt);
        // a fresh vault of the SAME owner (wallet matches): the request names kestrel's vault, so it fails
        Deployed memory d = _deploy(K_OWNER, _testTier(REF_POOL));
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        reg.bind(a.id, d.vault, SV, _policy(d.tier), d.key, a.salt);
        _bind(a); // PC
    }

    function test_B1_other_salt_or_contract_or_chain_reverts() public {
        Agent memory a = _live(true);
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        reg.bind(a.id, a.vault, SV, a.p, a.key, bytes32(uint256(a.salt) + 1));
        // a second registry (another contract): the request names the first one
        WarrantRegistry reg2 = _newRegistry();
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        reg2.bind(a.id, a.vault, SV, a.p, a.key, a.salt);
        // another chain id: the same call computes another hash
        uint256 cid = 11_155_111; // a literal: via_ir may re-read block.chainid after the cheatcode
        assertEq(block.chainid, cid);
        vm.chainId(1);
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        reg.bind(a.id, a.vault, SV, a.p, a.key, a.salt);
        vm.chainId(cid);
        _bind(a); // PC
    }

    function test_B1_unfiled_request_reverts() public {
        uint256 id = _registerAgent(K_OWNER);
        WarrantRegistry.Policy memory p = _policy(_tierAt(K_REF_TICK));
        PoolKey memory k = _key(K_HOOK);
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        reg.bind(id, K_VAULT, SV, p, k, bytes32(0));
        // PC: the same arguments, filed, bind
        _file(K_OWNER, reg, id, K_VAULT, p, bytes32(0));
        reg.bind(id, K_VAULT, SV, p, k, bytes32(0));
    }

    function test_B1_answered_request_reverts() public {
        // a request already answered the way this registry answers (tag warrant:v1, a non-zero hash) cannot bind; the
        // registry is impersonated here because it never answers before a bind. (An EMPTY answer reads like none,
        // G0 d; only the named validator can answer, and this one never answers empty.)
        Agent memory a = _live(true);
        Agent memory m = _live(false);
        vm.prank(address(reg));
        VALIDATION.validationResponse(a.rh, 0, "warrantine:quarantine:v1", keccak256("r"), "warrant:v1");
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        _bind(a);
        vm.prank(address(reg)); // any non-empty answer, even 100, also refuses (a longer return)
        VALIDATION.validationResponse(m.rh, 100, "", bytes32(0), "x");
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        _bind(m);
        // an answer with an EMPTY tag but a response or a hash (224 bytes, like no answer) also refuses
        Agent memory k2 = _live(true);
        vm.prank(address(reg));
        VALIDATION.validationResponse(k2.rh, 100, "", bytes32(0), "");
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        _bind(k2);
        Agent memory k3 = _live(true);
        vm.prank(address(reg));
        VALIDATION.validationResponse(k3.rh, 0, "", keccak256("h"), "");
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        _bind(k3);
        _bind(_live(true)); // PC: kestrel's owner, a fresh agent and request
    }

    function test_B1_request_naming_another_validator_reverts() public {
        Agent memory a = _live(true);
        bytes32 salt2 = keccak256("other validator");
        bytes32 rh2 = _rh(reg, a.id, a.vault, a.p, salt2);
        vm.prank(a.owner);
        VALIDATION.validationRequest(address(0xBEEF), a.id, "warrantine:bind", rh2);
        vm.expectRevert(WarrantRegistry.BadRequest.selector);
        reg.bind(a.id, a.vault, SV, a.p, a.key, salt2);
        _bind(a); // PC
    }

    // ------------------------------------------------------------------ A1: fake vault

    function test_A1_fake_vault_reverts() public {
        Agent memory a = _live(true);
        FakeVault f = new FakeVault();
        vm.expectRevert(WarrantRegistry.BadVault.selector);
        reg.bind(a.id, address(f), SV, a.p, a.key, a.salt);
        _bind(a); // PC
    }

    function test_A1_wrong_vault_salt_reverts() public {
        Agent memory a = _live(true);
        vm.expectRevert(WarrantRegistry.BadVault.selector);
        reg.bind(a.id, a.vault, bytes32(uint256(2)), a.p, a.key, a.salt);
        _bind(a); // PC
    }

    function test_A1_vault_from_an_outsiders_bundler_reverts() public {
        // a REAL factory vault, deployed by a bundler whose code is not the pinned CuratorBundler
        address owner = address(0xE7E7);
        vm.prank(DEPLOYER);
        EvilBundler b = new EvilBundler(owner, ITouchstoneFactory(FACTORY));
        Deployed memory d = _deployVia(address(b), owner, _testTier(REF_POOL));
        uint256 id = _registerAgent(owner);
        WarrantRegistry.Policy memory p = _policy(d.tier);
        bytes32 salt = keccak256("evil");
        _file(owner, reg, id, d.vault, p, salt);
        vm.expectRevert(WarrantRegistry.BadBundler.selector);
        reg.bind(id, d.vault, SV, p, d.key, salt);
        (Agent memory pc,) = _fresh(address(0xB0B)); // PC: the same path with the pinned bundler binds
        _bind(pc);
    }

    // ------------------------------------------------------------------ A2: own tier, own key

    function test_A2_own_tier_reverts() public {
        // a REAL factory vault with a tuned tier (a wider window), by a pinned bundler
        address owner = address(0x7171);
        Tier memory t = _testTier(REF_POOL);
        t.W_TICKS = 4000;
        Deployed memory d = _deploy(owner, t);
        uint256 id = _registerAgent(owner);
        WarrantRegistry.Policy memory p = _policy(t);
        bytes32 salt = keccak256("tuned");
        _file(owner, reg, id, d.vault, p, salt);
        vm.expectRevert(WarrantRegistry.BadTier.selector);
        reg.bind(id, d.vault, SV, p, d.key, salt);
        (Agent memory pc,) = _fresh(address(0xB0B)); // PC: the expected tier binds
        _bind(pc);
    }

    function test_A2_lying_tier_reverts() public {
        // our tier passed for a vault whose TIER_HASH differs (another reference price, another reference pool)
        Agent memory a = _live(true);
        WarrantRegistry.Policy memory p = _policy(_tierAt(K_REF_TICK + 1));
        _file(a.owner, reg, a.id, a.vault, p, a.salt);
        vm.expectRevert(WarrantRegistry.BadTier.selector);
        reg.bind(a.id, a.vault, SV, p, a.key, a.salt);
        Tier memory t = _tierAt(K_REF_TICK);
        t.REF_POOL = address(0xF00);
        p = _policy(t);
        _file(a.owner, reg, a.id, a.vault, p, bytes32(uint256(7)));
        vm.expectRevert(WarrantRegistry.BadTier.selector);
        reg.bind(a.id, a.vault, SV, p, a.key, bytes32(uint256(7)));
        _bind(a); // PC
    }

    function test_A2_wrong_key_reverts() public {
        Agent memory a = _live(true);
        PoolKey memory k = _copyKey(a.key);
        k.fee = 3000;
        vm.expectRevert(WarrantRegistry.BadKey.selector);
        reg.bind(a.id, a.vault, SV, a.p, k, a.salt);
        k = _copyKey(a.key);
        k.hooks = IHooks(M_HOOK);
        vm.expectRevert(WarrantRegistry.BadKey.selector);
        reg.bind(a.id, a.vault, SV, a.p, k, a.salt);
        // the currencies swapped: only the configuration hash tells
        k = _copyKey(a.key);
        (k.currency0, k.currency1) = (k.currency1, k.currency0);
        vm.expectRevert(WarrantRegistry.BadKey.selector);
        reg.bind(a.id, a.vault, SV, a.p, k, a.salt);
        _bind(a); // PC
    }

    function test_A2_own_fee_tier_reverts() public {
        // a REAL factory vault with our tier and a pinned bundler, on a pool with another fee (the charge is
        // fee-weighted): its configuration hash matches its own key, so only the fee check refuses it
        address owner = address(0xFEE5);
        kitFee = 3000; // only the fee differs (the tier's window needs a spacing that divides it)
        Deployed memory d = _deploy(owner, _testTier(REF_POOL));
        (kitFee, kitSpacing) = (FEE, SPACING);
        uint256 id = _registerAgent(owner);
        WarrantRegistry.Policy memory p = _policy(d.tier);
        bytes32 salt = keccak256("fee");
        _file(owner, reg, id, d.vault, p, salt);
        vm.expectRevert(WarrantRegistry.BadKey.selector);
        reg.bind(id, d.vault, SV, p, d.key, salt);
        (Agent memory pc,) = _fresh(address(0xB0B)); // PC: our fee binds
        _bind(pc);
    }

    function test_bind_refuses_during_an_identity_outage() public {
        Agent memory a = _live(true);
        vm.mockCallRevert(address(IDENTITY), abi.encodeWithSelector(IIdentityRegistry.ownerOf.selector), "outage");
        vm.expectRevert(WarrantRegistry.IdentityRead.selector);
        _bind(a);
        vm.clearMockedCalls();
        vm.mockCallRevert(address(IDENTITY), abi.encodeWithSelector(IIdentityRegistry.getAgentWallet.selector), "outage");
        vm.expectRevert(WarrantRegistry.IdentityRead.selector);
        _bind(a);
        vm.clearMockedCalls();
        _bind(a); // PC
    }

    // ------------------------------------------------------------------ A5: request squatting

    function test_A5_squatted_request_hash_reverts_and_a_new_salt_binds() public {
        // an outsider files the victim's request hash first, for its own agent
        Agent memory a;
        a.owner = K_OWNER;
        a.vault = K_VAULT;
        a.p = _policy(_tierAt(K_REF_TICK));
        a.key = _key(K_HOOK);
        a.salt = keccak256("victim");
        a.id = _registerAgent(K_OWNER);
        bytes32 rh = _rh(reg, a.id, a.vault, a.p, a.salt);
        address squatter = address(0x5017);
        uint256 sid = _registerAgent(squatter);
        vm.prank(squatter);
        VALIDATION.validationRequest(address(reg), sid, "squat", rh);
        vm.prank(K_OWNER);
        vm.expectRevert(); // the registry refuses a second request with the same hash
        VALIDATION.validationRequest(address(reg), a.id, "warrantine:bind", rh);
        vm.expectRevert(WarrantRegistry.BadRequest.selector); // the squatted hash names another agentId
        reg.bind(a.id, a.vault, SV, a.p, a.key, a.salt);
        // the squatter cannot bind its own agent with it either (its wallet is not the bundler's owner)
        vm.expectRevert(WarrantRegistry.BadWallet.selector);
        reg.bind(sid, a.vault, SV, a.p, a.key, a.salt);
        // PC: a new salt
        a.salt = keccak256("victim, retry");
        _file(K_OWNER, reg, a.id, a.vault, a.p, a.salt);
        _bind(a);
    }

    // ------------------------------------------------------------------ A9: borrowed agentId

    function test_A9_borrowed_agent_id_reverts() public {
        // an outsider with its own real vault tries to bind kestrel's agentId (filed by kestrel's owner for kestrel)
        Agent memory k = _live(true);
        (Agent memory o,) = _fresh(address(0xB0B));
        vm.expectRevert(WarrantRegistry.BadWallet.selector);
        reg.bind(k.id, o.vault, SV, o.p, o.key, k.salt);
        // and kestrel's vault under the outsider's agentId
        vm.expectRevert(WarrantRegistry.BadWallet.selector);
        reg.bind(o.id, K_VAULT, SV, k.p, k.key, o.salt);
        _bind(k); // PC
        _bind(o);
    }

    // ------------------------------------------------------------------ one bind per agent and per vault, bounds

    function test_one_bind_per_agent_and_per_vault() public {
        Agent memory a = _live(true);
        _bind(a);
        vm.expectRevert(WarrantRegistry.AgentBound.selector);
        _bind(a);
        // a second agent of the same owner for the same vault
        uint256 id2 = _registerAgent(K_OWNER);
        _file(K_OWNER, reg, id2, a.vault, a.p, a.salt);
        vm.expectRevert(WarrantRegistry.VaultBound.selector);
        reg.bind(id2, a.vault, SV, a.p, a.key, a.salt);
    }

    function test_policy_bounds() public {
        Agent memory a = _live(true);
        uint128[4] memory bad = [uint128(0), uint128(3), uint128(0), uint128(0)];
        for (uint256 i; i < 4; ++i) {
            WarrantRegistry.Policy memory p = _copy(a.p);
            if (i < 2) p.maxBreaches = uint32(bad[i]);
            if (i == 2) p.maxBondBurn = 0;
            if (i == 3) p.maxBondBurn = MAX_BURN + 1;
            vm.expectRevert(WarrantRegistry.BadPolicy.selector);
            reg.bind(a.id, a.vault, SV, p, a.key, a.salt);
        }
        WarrantRegistry.Policy memory q = _copy(a.p);
        q.minBond = 0;
        vm.expectRevert(WarrantRegistry.BadPolicy.selector);
        reg.bind(a.id, a.vault, SV, q, a.key, a.salt);
        _bind(a); // PC
    }

    function _copy(WarrantRegistry.Policy memory p) internal pure returns (WarrantRegistry.Policy memory) {
        return abi.decode(abi.encode(p), (WarrantRegistry.Policy));
    }

    function _copyKey(PoolKey memory k) internal pure returns (PoolKey memory) {
        return abi.decode(abi.encode(k), (PoolKey));
    }

    function test_unbound_status() public view {
        (WarrantCore.Status s, uint8 r, uint64 since) = reg.status(424242);
        assertEq(uint8(s), uint8(WarrantCore.Status.UNBOUND));
        assertEq(r, 0);
        assertEq(since, 0);
    }
}
