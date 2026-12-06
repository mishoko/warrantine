// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {ResolverBase, IReg, Grant, RenewData} from "./ResolverBase.sol";
import {LockCheck} from "./LockCheck.sol";
import {LyingRegistry, Elsewhere, IHop, ForgedResolver} from "./Lock.t.sol";
import {WarrantResolver} from "../../../src/WarrantResolver.sol";
import {WarrantCore} from "../../../src/WarrantCore.sol";
import {WarrantCheck, WarrantCheckLib} from "../../../skills/warrant-check/WarrantCheck.sol";
import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";

/// @notice An implementation that still answers the committed ENS root: a hop upgraded to it keeps
///         UR.ROOT_REGISTRY() unchanged, so only the hop's own slot comparison can see the upgrade.
contract RootKeeper {
    address immutable ROOT;

    constructor(address root_) {
        ROOT = root_;
    }

    function ROOT_REGISTRY() external view returns (address) {
        return ROOT;
    }
}

/// @notice The `warrant-check` skill's predicate (skills/warrant-check/WarrantCheck.sol) against the `Lock.t.sol`
///         fixtures on a Sepolia fork (spec §2 THE LOCK, §9.1 A7, F-025, claim-map row C20). Each cell builds a
///         fixture state exactly as `Lock.t.sol` does (a real grant, a real prank of the owner or admin; never a
///         `vm.store`), then runs the skill's own creation code the way its script does (a deployless call: create,
///         read the returned bytes) and asserts its outcome equals the reference `LockCheck.sol`'s and the expected
///         one. Every cell has its positive control (LOCKED, or VERIFIED, on the same path just before).
contract WarrantCheckTest is ResolverBase {
    bytes32 internal constant EIP1967_ADMIN = 0xb53127684a568b3173ae13b9f8a6016e243e63b6e8ee1178d6a717850b5d6103;
    bytes32 internal constant EIP1967_IMPL = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;
    address internal HOP1;
    address internal UR_IMPL;

    LockCheck internal lc;
    string internal fParent;
    uint256 internal fParentId;
    address internal fo;
    IReg internal fureg;
    string internal constant FA = "kestrel";
    address internal alice2 = makeAddr("wcheck-second-account");
    address internal cRoot;
    bytes32 internal cRootCodeHash;
    bytes32 internal cUrCodeHash;
    bytes32 internal cEthCodeHash;
    LockCheck.Commit internal fc;

    function setUp() public override {
        super.setUp();
        lc = new LockCheck();
        HOP1 = address(uint160(uint256(vm.load(address(UR), EIP1967_IMPL))));
        UR_IMPL = address(uint160(uint256(vm.load(HOP1, EIP1967_IMPL))));
        require(HOP1 != address(0) && UR_IMPL != address(0), "two hops");
        require(vm.load(UR_IMPL, EIP1967_IMPL) == bytes32(0), "the final hop");
        cRoot = UR.ROOT_REGISTRY();
        (cRootCodeHash, cUrCodeHash, cEthCodeHash) = (cRoot.codehash, UR_IMPL.codehash, address(ETH_REGISTRY).codehash);
        _freshParent();
        fc = _commit(fureg, fParent, FA);
    }

    // ------------------------------------------------------------------ fixture (as Lock.t.sol)

    function _freshParent() internal {
        fParent = string.concat("wcheck-lock-", vm.toString(vm.getBlockNumber()));
        fParentId = uint256(keccak256(bytes(fParent)));
        fo = makeAddr("wcheck-parent-owner");
        uint64 dur = 365 days;
        vm.startPrank(fo);
        USDC.mint(fo, 100e6);
        USDC.approve(address(REGISTRAR), type(uint256).max);
        bytes32 secret = keccak256("wcheck-lock");
        REGISTRAR.commit(REGISTRAR.makeCommitment(fParent, fo, secret, address(0), address(0), dur, bytes32(0)));
        vm.warp(vm.getBlockTimestamp() + REGISTRAR.MIN_COMMITMENT_AGE() + 1);
        REGISTRAR.register(fParent, fo, secret, address(0), address(0), dur, address(USDC), bytes32(0));
        fureg = _clone(fo, "wcheck-ureg");
        ETH_REGISTRY.setSubregistry(fParentId, address(fureg));
        fureg.setParent(address(ETH_REGISTRY), fParent);
        fureg.register(FA, fo, address(0), address(res), 0, ETH_REGISTRY.getExpiry(fParentId));
        vm.stopPrank();
    }

    function _commit(IReg u, string memory parent, string memory agent) internal view returns (LockCheck.Commit memory c) {
        c.hops = new address[](3);
        (c.hops[0], c.hops[1], c.hops[2]) = (address(UR), HOP1, UR_IMPL);
        c.urCodeHash = cUrCodeHash;
        c.root = cRoot;
        c.rootCodeHash = cRootCodeHash;
        c.ethRegistry = address(ETH_REGISTRY);
        c.ethRegistryCodeHash = cEthCodeHash;
        c.factory = address(VFACTORY);
        c.parentLabel = parent;
        c.userRegistry = address(u);
        c.userRegistryImpl = USER_REGISTRY_IMPL;
        c.agentLabel = agent;
        c.resolver = address(res);
    }

    /// @notice The lock as Lock.t.sol `_lock` (g4 D7: RENEW and its admin go too; only REGISTRAR is kept).
    function _lock(address o, IReg u, uint256 pid) internal {
        vm.startPrank(o);
        u.revokeRootRoles(
            _withAdmin(
                ROLE_SET_PARENT | ROLE_UNREGISTER | ROLE_RENEW | ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER | ROLE_UPGRADE
            ) | (ROLE_REGISTRAR << 128),
            o
        );
        ETH_REGISTRY.revokeRoles(pid, _withAdmin(ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER), o);
        vm.stopPrank();
    }

    function _lockF() internal {
        _lock(fo, fureg, fParentId);
    }

    // ------------------------------------------------------------------ the skill, run as its script runs it

    function _toSkill(LockCheck.Commit memory c) internal pure returns (WarrantCheckLib.Commit memory s) {
        s = WarrantCheckLib.Commit(
            c.hops,
            c.urCodeHash,
            c.root,
            c.rootCodeHash,
            c.ethRegistry,
            c.ethRegistryCodeHash,
            c.factory,
            c.parentLabel,
            c.userRegistry,
            c.userRegistryImpl,
            c.agentLabel,
            c.resolver
        );
    }

    /// @notice The record's mapping of a warrantine.eth label, as the skill reads it from the deploy record.
    function _name(string memory label) internal view returns (WarrantCheckLib.Name memory n) {
        WarrantResolver.Entry[] memory e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
        for (uint256 i; i < e.length; ++i) {
            if (keccak256(bytes(e[i].label)) == keccak256(bytes(label))) {
                return WarrantCheckLib.Name(
                    address(ureg), PARENT, label, address(res).codehash, e[i].chain, e[i].target, e[i].agentId, e[i].seedBlock
                );
            }
        }
        revert("no such label");
    }

    /// @notice The deployless call: creation code + abi.encode(query), run by CREATE; the returned bytes are the
    ///         Result (exactly what the script's eth_call returns). The hop slots are read here as the script reads
    ///         them (eth_getStorageAt at the pinned block).
    function _skill(WarrantCheckLib.Name memory n, bool withLock, LockCheck.Commit memory c, uint256 head)
        internal
        returns (WarrantCheckLib.Result memory)
    {
        bytes32[] memory slots = new bytes32[](c.hops.length);
        for (uint256 i; i < slots.length; ++i) {
            slots[i] = vm.load(c.hops[i], EIP1967_IMPL);
        }
        WarrantCheckLib.Query memory q = WarrantCheckLib.Query(n, withLock, _toSkill(c), slots, head);
        bytes memory init = abi.encodePacked(type(WarrantCheck).creationCode, abi.encode(q));
        address a;
        assembly {
            a := create(0, add(init, 32), mload(init))
        }
        require(a != address(0), "the deployless call reverted");
        return abi.decode(a.code, (WarrantCheckLib.Result));
    }

    /// @notice The skill and the reference agree on the outcome, the lock's end and every check; both equal `want`.
    function _agree(LockCheck.Commit memory c, uint256 head, LockCheck.Outcome want, string memory m)
        internal
        returns (WarrantCheckLib.Report memory s)
    {
        LockCheck.Report memory ref = lc.check(c, head);
        WarrantCheckLib.Result memory r = _skill(_name(L_KESTREL), true, c, head);
        s = r.lock;
        assertEq(r.pinned, vm.getBlockNumber(), "the skill reads at the pinned block");
        assertEq(uint8(ref.outcome), uint8(want), string.concat("reference: ", m));
        assertEq(uint8(s.outcome), uint8(ref.outcome), string.concat("skill == reference: ", m));
        assertEq(s.lockEnd, ref.lockEnd, string.concat("lockEnd: ", m));
        assertEq(s.rootLinks, ref.rootLinks, string.concat("rootLinks: ", m));
        assertEq(s.check0Ours, ref.check0Ours, string.concat("check 0: ", m));
        assertEq(s.check1, ref.check1, string.concat("check 1: ", m));
        assertEq(s.check2, ref.check2, string.concat("check 2: ", m));
        assertEq(s.check3, ref.check3, string.concat("check 3: ", m));
    }

    function _agreeF(LockCheck.Outcome want, string memory m) internal returns (WarrantCheckLib.Report memory) {
        return _agree(fc, vm.getBlockNumber(), want, m);
    }

    // ------------------------------------------------------------------ the genuine path (positive controls)

    /// @notice PC: before the lock "not locked" (check 1), after it LOCKED until min(agent, parent expiry), on the
    ///         fresh path and on the warrantine.eth path.
    function test_PC_WCHECK_genuine_path_locks() public {
        _agreeF(LockCheck.Outcome.NOT_LOCKED, "before the lock");
        _lockF();
        WarrantCheckLib.Report memory s = _agreeF(LockCheck.Outcome.LOCKED, "after the lock");
        uint64 ea = fureg.getExpiry(uint256(keccak256(bytes(FA))));
        uint64 ep = ETH_REGISTRY.getExpiry(fParentId);
        assertEq(s.lockEnd, ea < ep ? ea : ep);
        _lock(ETH_REGISTRY.findOwner(PARENT), ureg, parentId);
        _agree(_commit(ureg, PARENT, L_KESTREL), vm.getBlockNumber(), LockCheck.Outcome.LOCKED, "warrantine.eth");
        _agree(_commit(ureg, PARENT, L_MAGPIE), vm.getBlockNumber(), LockCheck.Outcome.LOCKED, "magpie");
    }

    /// @notice Without a lock commitment the skill does not evaluate the lock (never a default LOCKED).
    function test_PC_WCHECK_no_commitment_is_not_evaluated() public {
        _lockF();
        WarrantCheckLib.Result memory r = _skill(_name(L_KESTREL), false, fc, vm.getBlockNumber());
        assertEq(uint8(r.lock.outcome), uint8(WarrantCheckLib.Outcome.UNKNOWN_READ_FAILED));
    }

    // ------------------------------------------------------------------ check 0: our links

    /// @notice MU-536: a pre-lock setSubregistry to a lying registry reads "not locked" against the committed
    ///         UserRegistry (getSubregistry differs). PC: the genuine path reads LOCKED.
    function test_WCHECK_lying_subregistry_not_locked() public {
        uint256 s = vm.snapshotState();
        _lockF();
        _agreeF(LockCheck.Outcome.LOCKED, "PC");
        vm.revertToState(s);
        LyingRegistry liar = new LyingRegistry(address(res));
        vm.prank(fo);
        ETH_REGISTRY.setSubregistry(fParentId, address(liar));
        _lockF();
        assertFalse(_agreeF(LockCheck.Outcome.NOT_LOCKED, "the parent points at a liar").check0Ours);
        WarrantCheckLib.Report memory r = _agree(
            _commit(IReg(address(liar)), fParent, FA), vm.getBlockNumber(), LockCheck.Outcome.NOT_LOCKED, "naming the liar"
        );
        assertTrue(r.check1 && r.check2 && r.check3, "the liar passes every other check");
    }

    /// @notice MU-541: a factory clone of another implementation reads "not locked". PC: the genuine clone.
    function test_WCHECK_clone_of_other_impl_not_locked() public {
        LyingRegistry impl = new LyingRegistry(address(res));
        vm.prank(fo);
        address clone = VFACTORY.deployProxy(address(impl), uint256(keccak256("wcheck-liar-clone")), "");
        uint256 s = vm.snapshotState();
        _lockF();
        _agreeF(LockCheck.Outcome.LOCKED, "PC: the genuine clone");
        vm.revertToState(s);
        vm.prank(fo);
        ETH_REGISTRY.setSubregistry(fParentId, clone);
        _lockF();
        WarrantCheckLib.Report memory r =
            _agree(_commit(IReg(clone), fParent, FA), vm.getBlockNumber(), LockCheck.Outcome.NOT_LOCKED, "other impl");
        assertTrue(r.check1 && r.check2 && r.check3 && r.rootLinks);
    }

    /// @notice MU-541, MU-542: a plain (non-factory) proxy of the audited UserRegistry, locked like ours, reads "not
    ///         locked", also against a commitment whose implementation is 0 (verifyContract answers 0 for an address
    ///         the factory did not deploy). PC: the factory clone reads LOCKED.
    function test_WCHECK_plain_user_registry_not_locked() public {
        Grant[] memory g = new Grant[](1);
        g[0] = Grant(fo, _ourRegistryRoles());
        vm.startPrank(fo);
        IReg plain = IReg(
            address(new ERC1967Proxy(USER_REGISTRY_IMPL, abi.encodeWithSignature("initialize((address,uint256)[])", g)))
        );
        vm.stopPrank();
        uint256 s = vm.snapshotState();
        _lockF();
        _agreeF(LockCheck.Outcome.LOCKED, "PC");
        vm.revertToState(s);
        vm.startPrank(fo);
        ETH_REGISTRY.setSubregistry(fParentId, address(plain));
        plain.setParent(address(ETH_REGISTRY), fParent);
        plain.register(FA, fo, address(0), address(res), 0, ETH_REGISTRY.getExpiry(fParentId));
        vm.stopPrank();
        _lock(fo, plain, fParentId);
        LockCheck.Commit memory c = _commit(plain, fParent, FA);
        WarrantCheckLib.Report memory r = _agree(c, vm.getBlockNumber(), LockCheck.Outcome.NOT_LOCKED, "not from the factory");
        assertTrue(r.check1 && r.check2 && r.check3 && r.rootLinks);
        c.userRegistryImpl = address(0);
        _agree(c, vm.getBlockNumber(), LockCheck.Outcome.NOT_LOCKED, "a zero committed implementation");
    }

    /// @notice MU-543: the parent repoints the agent name's resolver before the lock (A7): "not locked" against the
    ///         committed resolver. PC: the untouched name reads LOCKED.
    function test_WCHECK_repointed_agent_resolver_not_locked() public {
        uint256 s = vm.snapshotState();
        _lockF();
        _agreeF(LockCheck.Outcome.LOCKED, "PC");
        vm.revertToState(s);
        address other = address(new Elsewhere());
        vm.prank(fo);
        fureg.setResolver(uint256(keccak256(bytes(FA))), other);
        _lockF();
        WarrantCheckLib.Report memory r = _agreeF(LockCheck.Outcome.NOT_LOCKED, "a repointed resolver");
        assertTrue(r.check1 && r.check2 && r.check3 && r.rootLinks);
    }

    // ------------------------------------------------------------------ checks 1, 2, 3

    /// @notice MU-540: a root SET_RESOLVER with its admin left granted to a second account before the lock (a real
    ///         grant, no vm.store): only check 1 fails. PC: without it, LOCKED.
    function test_WCHECK_leftover_root_set_resolver_not_locked() public {
        uint256 s = vm.snapshotState();
        _lockF();
        _agreeF(LockCheck.Outcome.LOCKED, "PC");
        vm.revertToState(s);
        vm.prank(fo);
        fureg.grantRootRoles(_withAdmin(ROLE_SET_RESOLVER), alice2);
        _lockF();
        WarrantCheckLib.Report memory r = _agreeF(LockCheck.Outcome.NOT_LOCKED, "a leftover root role");
        assertFalse(r.check1);
        assertTrue(r.check0Ours && r.check2 && r.check3, "only check 1 sees it");
    }

    /// @notice MU-544: a parent-token role granted to a second account before the lock: check 2 fails. PC: the
    ///         clean parent reads LOCKED.
    function test_WCHECK_parent_token_grant_second_account_not_locked() public {
        uint256 s = vm.snapshotState();
        _lockF();
        _agreeF(LockCheck.Outcome.LOCKED, "PC: the clean parent");
        vm.revertToState(s);
        vm.prank(fo);
        ETH_REGISTRY.grantRoles(fParentId, ROLE_SET_RESOLVER, alice2);
        _lockF();
        WarrantCheckLib.Report memory r = _agreeF(LockCheck.Outcome.NOT_LOCKED, "a second holder on the parent token");
        assertFalse(r.check2);
        assertTrue(r.check0Ours && r.check1 && r.check3, "only check 2 sees it");
    }

    /// @notice MU-545: a token-level grant on the agent name before the lock survives the root revoke: check 3
    ///         fails. PC: a clean token passes.
    function test_WCHECK_token_level_grant_not_locked() public {
        uint256 s = vm.snapshotState();
        _lockF();
        _agreeF(LockCheck.Outcome.LOCKED, "PC: a clean token");
        vm.revertToState(s);
        vm.prank(fo);
        fureg.grantRoles(uint256(keccak256(bytes(FA))), ROLE_SET_RESOLVER, alice2);
        _lockF();
        WarrantCheckLib.Report memory r = _agreeF(LockCheck.Outcome.NOT_LOCKED, "a token-level grant");
        assertTrue(r.check1, "isEmancipated() cannot see it");
        assertFalse(r.check3);
    }

    // ------------------------------------------------------------------ the ENS root and the Universal Resolver

    /// @notice MU-537: after the lock the ENS root's `eth` owner repoints `eth`: "not locked (ENS root changed)".
    ///         PC: LOCKED just before.
    function test_WCHECK_root_eth_owner_prank_root_changed() public {
        _lockF();
        _agreeF(LockCheck.Outcome.LOCKED, "PC");
        IReg root = IReg(UR.ROOT_REGISTRY());
        address ethOwner = root.findOwner("eth");
        address fresh = address(new Elsewhere());
        vm.prank(ethOwner);
        root.setSubregistry(uint256(keccak256("eth")), fresh);
        assertFalse(_agreeF(LockCheck.Outcome.NOT_LOCKED_ROOT_CHANGED, "eth repointed").rootLinks);
    }

    /// @notice MU-538: after the lock the first hop's admin upgrades the Universal Resolver, to other code
    ///         (Lock.t.sol's fixture) and to code that still answers the committed root (only the hop's own slot
    ///         comparison sees that one): "not locked (ENS root changed)". PC: LOCKED just before.
    function test_WCHECK_UR_hop0_admin_upgrade_root_changed() public {
        _hopUpgrade(address(UR));
    }

    /// @notice MU-539: the same for the second hop's own admin.
    function test_WCHECK_UR_hop1_admin_upgrade_root_changed() public {
        _hopUpgrade(HOP1);
    }

    function _hopUpgrade(address hop) internal {
        _lockF();
        _agreeF(LockCheck.Outcome.LOCKED, "PC");
        address admin = address(uint160(uint256(vm.load(hop, EIP1967_ADMIN))));
        assertTrue(admin != address(0), "the hop has an admin");
        address[2] memory to = [address(new Elsewhere()), address(new RootKeeper(cRoot))];
        uint256 s = vm.snapshotState();
        for (uint256 i; i < 2; ++i) {
            vm.revertToState(s);
            s = vm.snapshotState();
            vm.prank(admin);
            IHop(hop).upgradeTo(to[i]);
            assertEq(address(uint160(uint256(vm.load(hop, EIP1967_IMPL)))), to[i], "upgraded");
            if (i == 1) assertEq(UR.ROOT_REGISTRY(), cRoot, "the upgrade keeps answering the committed root");
            _agreeF(LockCheck.Outcome.NOT_LOCKED_ROOT_CHANGED, i == 0 ? "hop upgraded" : "hop upgraded, root kept");
        }
    }

    /// @notice MU-549: a pinned block more than 10 behind the head reads "unknown (stale read)", as does a head below
    ///         the pinned block. PC: 10 behind reads LOCKED.
    function test_WCHECK_stale_pinned_block_unknown() public {
        _lockF();
        uint256 b = vm.getBlockNumber();
        _agree(fc, b + 10, LockCheck.Outcome.LOCKED, "PC: 10 behind");
        _agree(fc, b + 11, LockCheck.Outcome.UNKNOWN_STALE, "11 behind");
        _agree(fc, b - 1, LockCheck.Outcome.UNKNOWN_STALE, "a head below the pinned block");
    }

    // ------------------------------------------------------------------ EXPIRY

    /// @notice MU-546, MU-548: without a renewal the parent and the agent name expire together: LOCKED a second
    ///         before the end (PC), "lock ended" at it.
    function test_WCHECK_no_renewal_lock_ended() public {
        _lockF();
        WarrantCheckLib.Report memory r = _agreeF(LockCheck.Outcome.LOCKED, "PC");
        vm.warp(r.lockEnd - 1);
        _agreeF(LockCheck.Outcome.LOCKED, "PC: a second before");
        vm.warp(r.lockEnd);
        _agreeF(LockCheck.Outcome.LOCK_ENDED, "at the end");
    }

    /// @notice Outcome order (1) before (2): past the end AND with `eth` repointed, "ENS root changed". PC: LOCKED
    ///         before the end, "lock ended" past it while the root is untouched.
    function test_WCHECK_lock_ended_then_root_changed_root_first() public {
        _lockF();
        WarrantCheckLib.Report memory r = _agreeF(LockCheck.Outcome.LOCKED, "PC: locked");
        IReg root = IReg(UR.ROOT_REGISTRY());
        address ethOwner = root.findOwner("eth");
        address fresh = address(new Elsewhere());
        vm.warp(r.lockEnd);
        _agreeF(LockCheck.Outcome.LOCK_ENDED, "PC: lock ended, root untouched");
        vm.prank(ethOwner);
        root.setSubregistry(uint256(keccak256("eth")), fresh);
        _agreeF(LockCheck.Outcome.NOT_LOCKED_ROOT_CHANGED, "the root outcome comes first");
    }

    /// @notice MU-547: anyone renews the parent; the lock ends at the agent name's own expiry, not the parent's; a
    ///         clean re-registered token passes (PC), a token-level grant on it reads "not locked".
    function test_WCHECK_renew_then_warp_to_agent_expiry() public {
        _lockF();
        uint256 aId = uint256(keccak256(bytes(FA)));
        uint64 agentExp = fureg.getExpiry(aId);
        address stranger = makeAddr("wcheck-stranger");
        vm.startPrank(stranger);
        USDC.mint(stranger, 100e6);
        USDC.approve(address(REGISTRAR), type(uint256).max);
        REGISTRAR.renew(RenewData(fParent, 365 days, bytes32(0)), address(USDC));
        vm.stopPrank();
        uint64 pExp = ETH_REGISTRY.getExpiry(fParentId);
        assertGt(pExp, agentExp, "the parent outlives the agent name");
        assertEq(_agreeF(LockCheck.Outcome.LOCKED, "PC").lockEnd, agentExp, "the lock ends at the agent's expiry");
        vm.warp(agentExp);
        _agreeF(LockCheck.Outcome.LOCK_ENDED, "lock ended");
        uint256 s = vm.snapshotState();
        vm.prank(fo);
        fureg.register(FA, fo, address(0), address(res), 0, pExp);
        _agreeF(LockCheck.Outcome.LOCKED, "PC: a clean re-registered token passes");
        vm.revertToState(s);
        vm.prank(fo);
        fureg.register(FA, fo, address(0), address(res), ROLE_SET_RESOLVER, pExp);
        assertFalse(_agreeF(LockCheck.Outcome.NOT_LOCKED, "a token-level grant on the new token").check3);
    }

    // ------------------------------------------------------------------ the resolver verifier (A7 i-v)

    function _mapping(string memory label) internal view returns (LockCheck.Mapping memory m) {
        WarrantCheckLib.Name memory n = _name(label);
        return LockCheck.Mapping(label, n.resolverCodeHash, n.chain, n.target, n.agentId, n.seedBlock);
    }

    /// @notice The skill's verdict on `label` equals the reference verifier's and `want`.
    function _verify(string memory label, bool want, string memory m) internal returns (WarrantCheckLib.Verify memory v) {
        bool ref = lc.verifyResolver(address(ureg), _mapping(label));
        v = _skill(_name(label), false, fc, vm.getBlockNumber()).v;
        assertEq(ref, want, string.concat("reference: ", m));
        assertEq(v.verified, ref, string.concat("skill == reference: ", m));
    }

    function _repoint(string memory label, address to) internal {
        vm.prank(ETH_REGISTRY.findOwner(PARENT));
        ureg.setResolver(uint256(keccak256(bytes(label))), to);
    }

    /// @notice PC: the canonical resolver passes for every recorded name; the skill reads the live status() and the
    ///         bound vault for a Sepolia name.
    function test_PC_WCHECK_verifier_canonical_passes_and_reads_status() public {
        string[4] memory ls = [L_KESTREL, L_MAGPIE, L_HEDERA, L_UNBOUND];
        for (uint256 i; i < 4; ++i) {
            _verify(ls[i], true, ls[i]);
        }
        WarrantCheckLib.Result memory r = _skill(_name(L_KESTREL), false, fc, vm.getBlockNumber());
        (WarrantCore.Status st, uint8 rs, uint64 since) = reg.status(kId);
        assertTrue(r.s.ok);
        assertEq(r.s.status, uint8(st));
        assertEq(r.s.reason, rs);
        assertEq(r.s.since, since);
        assertEq(r.v.vault, K_VAULT);
        assertEq(r.v.resolver, address(res));
        assertFalse(_skill(_name(L_HEDERA), false, fc, vm.getBlockNumber()).s.ok, "a Hedera entry is not read here");
    }

    /// @notice MU-550: (i) other code that answers `entry` with the recorded tuple: UNVERIFIED. PC: repointed back.
    function test_WCHECK_verifier_i_other_code() public {
        LockCheck.Mapping memory m = _mapping(L_KESTREL);
        _repoint(L_KESTREL, address(new ForgedResolver(m.chain, m.target, m.agentId, m.seedBlock)));
        WarrantCheckLib.Verify memory v = _verify(L_KESTREL, false, "(i) other code");
        assertTrue(v.entry && !v.codeHash, "only the code hash sees it");
        _repoint(L_KESTREL, address(res));
        _verify(L_KESTREL, true, "PC");
    }

    /// @notice MU-553: (ii) the same code with kestrel mapped to another agentId: UNVERIFIED. PC: magpie untouched.
    function test_WCHECK_verifier_ii_other_agent() public {
        WarrantResolver.Entry[] memory e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
        e[0].agentId = mId;
        _repoint(L_KESTREL, address(new WarrantResolver(e)));
        assertTrue(_verify(L_KESTREL, false, "(ii) other agentId").codeHash);
        _verify(L_MAGPIE, true, "PC: magpie untouched");
    }

    /// @notice MU-551: (iii) the same code with kestrel's entry on another chain: UNVERIFIED. PC: magpie untouched.
    function test_WCHECK_verifier_iii_other_chain() public {
        WarrantResolver.Entry[] memory e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
        e[0].chain = 296;
        _repoint(L_KESTREL, address(new WarrantResolver(e)));
        assertTrue(_verify(L_KESTREL, false, "(iii) other chain").codeHash);
        _verify(L_MAGPIE, true, "PC: magpie untouched");
    }

    /// @notice MU-552: (iv) the same code with a changed Hedera contract pointer: UNVERIFIED. PC: kestrel.
    function test_WCHECK_verifier_iv_hedera_pointer() public {
        _repoint(L_HEDERA, address(new WarrantResolver(_entries(kSeed, mSeed, HEDERA_AGENT, alice2))));
        assertTrue(_verify(L_HEDERA, false, "(iv) Hedera pointer").codeHash);
        _verify(L_KESTREL, true, "PC");
    }

    /// @notice MU-554: (v) the same code with a changed seedBlock: UNVERIFIED. PC: magpie untouched.
    function test_WCHECK_verifier_v_seed_block() public {
        _repoint(L_KESTREL, address(new WarrantResolver(_entries(kSeed - 1, mSeed, HEDERA_AGENT, hederaFund))));
        assertTrue(_verify(L_KESTREL, false, "(v) seedBlock").codeHash);
        _verify(L_MAGPIE, true, "PC: magpie untouched");
    }
}
