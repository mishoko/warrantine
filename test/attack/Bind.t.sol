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
interface IWalletSet {
    function setAgentWallet(uint256 agentId, address newWallet, uint256 deadline, bytes calldata signature) external;
}

interface ITsVaultCurator {
    function curator() external view returns (address);
}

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
    bytes internal constant OWNER_OFFS = hex"013401ba028e033703ec04dd0dae0e670f4f172f17a91826186d196d1e32";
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
        assertEq(w.bindBlock, uint64(vm.getBlockNumber()));
        _keep(1);
        (,, uint64 since) = reg.status(k.id);
        assertEq(since, w.bindBlock, "ACTIVE's since is the bind block (r6 c-m1)");
    }

    /// @notice r6 c-M1: a filed request is redeemed only by the agent's owner (r6/r7 c-M1). An operator files a request,
    ///         the owner revokes it and files its own; neither the revoked operator nor an outsider can bind the stale
    ///         request (both know its salt). PC: the owner binds its current request.
    function test_A4_a_revoked_operator_or_an_outsider_cannot_bind_a_stale_request() public {
        Agent memory a = _live(true);
        address op = address(0x0BE7);
        vm.prank(a.owner);
        IDENTITY.setApprovalForAll(op, true);
        WarrantRegistry.Policy memory p1 = _copy(a.p);
        p1.maxBondBurn = 10e18;
        bytes32 s1 = keccak256("stale");
        bytes32 rh1 = _rh(reg, a.id, a.vault, p1, s1);
        vm.prank(op);
        VALIDATION.validationRequest(address(reg), a.id, "warrantine:bind", rh1);
        vm.prank(a.owner);
        IDENTITY.setApprovalForAll(op, false);
        address[2] memory callers = [op, address(0xBAD)];
        for (uint256 i; i < 2; ++i) {
            vm.expectRevert(WarrantRegistry.NotOwner.selector);
            vm.prank(callers[i]);
            reg.bind(a.id, a.vault, SV, p1, a.key, s1);
        }
        _bind(a); // PC: the owner's own request (a.rh, filed by _live)
        assertEq(reg.warrant(a.id).requestHash, a.rh);
        assertEq(reg.warrant(a.id).maxBondBurn, a.p.maxBondBurn, "the owner's terms, not the stale ones");
    }

    /// @notice r7 c-M1/c-M2: with the owner O and the agent wallet W DIFFERENT (as in production: the wallet is the
    ///         curator key), only O binds. W (the curator the warrant measures) and an outsider get NotOwner, on the
    ///         owner's current request and on a stale one W filed as an operator before O revoked it. PC: O binds its
    ///         current request.
    function test_only_the_owner_binds_when_the_wallet_differs() public {
        address o = address(0x0A0A);
        uint256 pk = uint256(keccak256("warrantine/test/curator-wallet"));
        address w = vm.addr(pk);
        Deployed memory d = _deploy(w, _testTier(REF_POOL)); // the curator key owns the bundler
        uint256 id = _registerAgent(o);
        uint256 dl = vm.getBlockTimestamp() + 60;
        bytes32 digest = keccak256(
            abi.encodePacked(
                "\x19\x01",
                bytes32(0x4df9eabda5b6ac3ea8e1409dbeedcd742a92769edeb22bb6f8d66475d06f3a07),
                keccak256(abi.encode(bytes32(0x678b53cd718d595370ab070ebf48edfdcd834beac116bf23e625fc7f4d5b7d32), id, w, o, dl))
            )
        );
        (uint8 v, bytes32 r, bytes32 sg) = vm.sign(pk, digest);
        vm.prank(o);
        IWalletSet(address(IDENTITY)).setAgentWallet(id, w, dl, abi.encodePacked(r, sg, v));
        assertEq(IDENTITY.getAgentWallet(id), w);
        assertEq(IDENTITY.ownerOf(id), o);
        // W files a lax request as an operator; O revokes W and files its own
        WarrantRegistry.Policy memory lax = _policy(d.tier);
        bytes32 s1 = keccak256("lax");
        vm.prank(o);
        IDENTITY.setApprovalForAll(w, true);
        bytes32 rh1 = _rh(reg, id, d.vault, lax, s1);
        vm.prank(w);
        VALIDATION.validationRequest(address(reg), id, "warrantine:bind", rh1);
        vm.prank(o);
        IDENTITY.setApprovalForAll(w, false);
        WarrantRegistry.Policy memory strict = _copy(lax);
        strict.maxBondBurn = 10e18;
        bytes32 s2 = keccak256("strict");
        _file(o, reg, id, d.vault, strict, s2);
        address[2] memory notOwners = [w, address(0xBAD)];
        for (uint256 i; i < 2; ++i) {
            vm.expectRevert(WarrantRegistry.NotOwner.selector);
            vm.prank(notOwners[i]);
            reg.bind(id, d.vault, SV, lax, d.key, s1); // the stale request
            vm.expectRevert(WarrantRegistry.NotOwner.selector);
            vm.prank(notOwners[i]);
            reg.bind(id, d.vault, SV, strict, d.key, s2); // even the current one
        }
        vm.prank(o); // PC
        reg.bind(id, d.vault, SV, strict, d.key, s2);
        assertEq(reg.warrant(id).maxBondBurn, 10e18, "the owner's current terms");
        assertEq(reg.warrant(id).wallet, w);
    }

    /// @notice r6 c-M2: a hand-built bundler runtime whose OWNER() getter names the agent's wallet while its onlyOwner
    ///         checks name another key: it deploys a real vault through the real factory, yet the masked hash refuses
    ///         it (the 15 OWNER words must all be equal). PC: an unmodified bundler binds.
    function test_A1_a_bundler_with_mixed_owner_words_reverts() public {
        address b0 = address(0xB0DE); // the key that really acts
        address w = address(0x3A11E7); // the wallet the getter names
        vm.prank(DEPLOYER);
        CuratorBundler b = new CuratorBundler(b0, ITouchstoneFactory(FACTORY));
        bytes memory code = address(b).code;
        bool found;
        for (uint256 k; k < 15 && !found; ++k) {
            uint256 o = uint16(bytes2(abi.encodePacked(OWNER_OFFS[2 * k], OWNER_OFFS[2 * k + 1])));
            bytes memory t = bytes.concat(code);
            bytes32 word = bytes32(uint256(uint160(w)));
            for (uint256 j; j < 32; ++j) {
                t[o + j] = word[j];
            }
            vm.etch(address(b), t);
            if (b.OWNER() == w) found = true;
            else vm.etch(address(b), code);
        }
        assertTrue(found, "the getter's word was found and set");
        Deployed memory d = _deployVia(address(b), b0, _testTier(REF_POOL)); // b0 passes every onlyOwner check
        assertEq(ITsVaultCurator(d.vault).curator(), address(b));
        uint256 id = _registerAgent(w);
        WarrantRegistry.Policy memory p = _policy(d.tier);
        bytes32 salt = keccak256("mixed");
        _file(w, reg, id, d.vault, p, salt);
        vm.expectRevert(WarrantRegistry.BadBundler.selector);
        vm.prank(w);
        reg.bind(id, d.vault, SV, p, d.key, salt);
        (Agent memory pc,) = _fresh(address(0xB0B)); // PC
        _bind(pc);
    }

    /// @notice A bundler whose code is the pinned bundler's with bytes appended is not ours: the code length is part of
    ///         the provenance (claim-map lint: the length guard had no mutant). PC: the same vault with its own code binds.
    function test_A1_a_bundler_with_appended_code_reverts() public {
        (Agent memory a,) = _fresh(address(0xB0B));
        address b = IVaultT(a.vault).curator();
        bytes memory code = b.code;
        vm.etch(b, bytes.concat(code, hex"00"));
        vm.expectRevert(WarrantRegistry.BadBundler.selector);
        vm.prank(a.owner);
        reg.bind(a.id, a.vault, SV, a.p, a.key, a.salt);
        vm.etch(b, code); // PC
        _bind(a);
        assertEq(reg.agentOf(a.vault), a.id);
    }

    /// @notice A registered agent that is not bound: no entry latches, syncs or bounds anything for it, and a later
    ///         bind starts clean (claim-map lint: the NotBound guards of sync and latchVoid had no mutant). Without the
    ///         guard, latchVoid would latch VOID_OWNER on the unbound slot (stored owner 0) and the bind would inherit it.
    function test_unbound_agent_entries_refuse_and_a_later_bind_starts_clean() public {
        (Agent memory a,) = _fresh(address(0xB0B));
        vm.expectRevert(WarrantRegistry.NotBound.selector);
        reg.latchVoid(a.id);
        vm.expectRevert(WarrantRegistry.NotBound.selector);
        reg.sync(a.id, 1);
        vm.expectRevert(WarrantRegistry.NotBound.selector);
        reg.quarantine(a.id);
        (uint256 lb, uint256 lag) = reg.bondBurnedLowerBound(a.id);
        assertEq(lb, 0);
        assertEq(lag, 0);
        (WarrantCore.Status s0, uint8 r0, uint64 since0) = reg.status(a.id);
        assertEq(uint8(s0), uint8(WarrantCore.Status.UNBOUND));
        assertEq(r0, 0);
        assertEq(since0, 0);
        assertEq(reg.warrant(a.id).voidBlock, 0, "nothing latched before bind");
        _bind(a); // PC
        assertEq(reg.warrant(a.id).voidBlock, 0, "the bind starts clean");
        (WarrantCore.Status s1,,) = reg.status(a.id);
        assertTrue(s1 != WarrantCore.Status.VOID && s1 != WarrantCore.Status.UNBOUND);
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
        vm.prank(K_OWNER);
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

    function test_A2_own_tick_spacing_reverts() public {
        // r4 c-M1: a REAL factory vault with our tier, our fee and a pinned bundler, on a pool with spacing 20 (the
        // factory accepts it: 2000 % 40 == 0): its configuration hash matches its own key, so only the spacing check
        // refuses it
        address owner = address(0x5ACE);
        kitSpacing = 20;
        Deployed memory d = _deploy(owner, _testTier(REF_POOL));
        (kitFee, kitSpacing) = (FEE, SPACING);
        assertEq(d.key.tickSpacing, 20);
        assertEq(d.key.fee, FEE);
        uint256 id = _registerAgent(owner);
        WarrantRegistry.Policy memory p = _policy(d.tier);
        bytes32 salt = keccak256("spacing");
        _file(owner, reg, id, d.vault, p, salt);
        vm.expectRevert(WarrantRegistry.BadKey.selector);
        reg.bind(id, d.vault, SV, p, d.key, salt);
        (Agent memory pc,) = _fresh(address(0xB0B)); // PC: our spacing binds
        _bind(pc);
    }

    /// @notice r4 c-M1: agent id 0 exists on Sepolia (ownerOf(0) != 0), and `agentOf[vault] == 0` is the unbound
    ///         sentinel, so id 0 must never bind: otherwise its vault could be bound again by another id. Full valid
    ///         setup: a pinned-bundler vault owned by a key we sign with, agent 0's wallet set to it by EIP-712, a filed
    ///         request. PC: the same vault and wallet under a fresh id binds.
    function test_agent_id_zero_never_binds() public {
        uint256 pk = uint256(keccak256("warrantine/test/agent-0-wallet"));
        address w = vm.addr(pk);
        Deployed memory d = _deploy(w, _testTier(REF_POOL));
        address o0 = IDENTITY.ownerOf(0);
        assertTrue(o0 != address(0), "agent 0 exists on the fork");
        uint256 dl = vm.getBlockTimestamp() + 60;
        bytes32 digest = keccak256(
            abi.encodePacked(
                "\x19\x01",
                bytes32(0x4df9eabda5b6ac3ea8e1409dbeedcd742a92769edeb22bb6f8d66475d06f3a07), // G0: the registry's domain
                keccak256(abi.encode(bytes32(0x678b53cd718d595370ab070ebf48edfdcd834beac116bf23e625fc7f4d5b7d32), uint256(0), w, o0, dl))
            )
        );
        (uint8 v, bytes32 r, bytes32 sg) = vm.sign(pk, digest);
        vm.prank(o0);
        IWalletSet(address(IDENTITY)).setAgentWallet(0, w, dl, abi.encodePacked(r, sg, v));
        assertEq(IDENTITY.getAgentWallet(0), w, "agent 0's wallet is the bundler owner");
        WarrantRegistry.Policy memory p = _policy(d.tier);
        bytes32 salt = keccak256("zero");
        _file(o0, reg, 0, d.vault, p, salt);
        vm.expectRevert(WarrantRegistry.VaultBound.selector);
        vm.prank(o0);
        reg.bind(0, d.vault, SV, p, d.key, salt);
        // PC: the same vault, wallet and policy under a fresh id
        uint256 id = _registerAgent(w);
        bytes32 salt2 = keccak256("zero-pc");
        _file(w, reg, id, d.vault, p, salt2);
        vm.prank(w);
        reg.bind(id, d.vault, SV, p, d.key, salt2);
        assertEq(reg.agentOf(d.vault), id);
    }

    /// @notice r5 sweep: the constructor refuses a tier that is not the masked expected tier's shape.
    function test_constructor_refuses_bad_deploys() public {
        for (uint256 i; i < 3; ++i) {
            Tier memory t = _testTier(REF_POOL);
            t.REF_SQRT_PRICE = 0;
            if (i == 0) t.REF_SQRT_PRICE = 1; // an unmasked reference price
            if (i == 1) t.EPOCH = 0;
            if (i == 2) t.REF_POOL = address(0);
            vm.expectRevert(WarrantRegistry.BadDeploy.selector);
            new WarrantRegistry(
                FACTORY, address(IDENTITY), address(VALIDATION), t, REF_POOL_INIT_BLOCK, BUNDLER_CODE_HASH, FEE, SPACING
            );
        }
        _newRegistry(); // PC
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
        // the registry refuses a second request with the same hash: Error("exists") (G4 D3: the exact revert, pinned)
        vm.expectRevert(bytes("exists"));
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
