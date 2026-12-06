// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {ResolverBase, IReg, IEAC, Grant, RenewData} from "./ResolverBase.sol";
import {LockCheck} from "./LockCheck.sol";
import {WarrantResolver} from "../../../src/WarrantResolver.sol";
import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";

/// @notice A registry that answers every lock read the way a locked UserRegistry would, whatever is true.
contract LyingRegistry {
    address immutable RES;

    constructor(address res_) {
        RES = res_;
    }

    function isEmancipated() external pure returns (bool) {
        return true;
    }

    function getAssigneeCount(uint256, uint256) external pure returns (uint256, uint256) {
        return (0, 0);
    }

    function getResolver(string calldata) external view returns (address) {
        return RES;
    }

    function getExpiry(uint256) external pure returns (uint64) {
        return type(uint64).max;
    }

    function getSubregistry(string calldata) external pure returns (address) {
        return address(0);
    }

    function proxiableUUID() external pure returns (bytes32) {
        return 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;
    }
}

/// @notice A contract with code, used as a new implementation or a new subregistry in the overrule pranks.
contract Elsewhere {
    function ROOT_REGISTRY() external view returns (address) {
        return address(this);
    }
}

interface IHop {
    function upgradeTo(address) external;
}

/// @notice T-LOCK and the A7 lock cells on a Sepolia fork (spec §2 THE LOCK, §9.1 A7/T-LOCK), against the reference
///         predicate in LockCheck.sol. The lock cells run on a FRESH parent registered through the real ETHRegistrar
///         with its own VerifiableFactory UserRegistry clone; the resolver-verifier cells run on the warrantine.eth
///         path of ResolverBase (the names the resolver's constant parent node serves). Fork only.
contract LockTest is ResolverBase {
    bytes32 internal constant EIP1967_ADMIN = 0xb53127684a568b3173ae13b9f8a6016e243e63b6e8ee1178d6a717850b5d6103;
    bytes32 internal constant EIP1967_IMPL = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;
    // the Universal Resolver's proxy hops, committed as read at the fork block: UR -> HOP1 -> UR_IMPL
    address internal HOP1;
    address internal UR_IMPL;

    LockCheck internal lc;
    string internal fParent;
    uint256 internal fParentId;
    address internal fo; // the fresh parent's owner (stands for us)
    IReg internal fureg; // its UserRegistry clone
    string internal constant FA = "kestrel"; // the agent label under the fresh parent
    address internal alice2 = makeAddr("g2-lock-second-account");
    // the commitment, fixed in setUp before any prank or attack (a reference predicate is always fed values frozen
    // before the event it must detect): the ROOT and UR links, and the fresh path's full Commit
    address internal cRoot;
    bytes32 internal cRootCodeHash;
    bytes32 internal cUrCodeHash;
    bytes32 internal cEthCodeHash;
    LockCheck.Commit internal fc;

    function setUp() public override {
        super.setUp();
        lc = new LockCheck();
        // the committed hops are the genuine chain at the fork block (two hops, each with its own admin)
        HOP1 = address(uint160(uint256(vm.load(address(UR), EIP1967_IMPL))));
        UR_IMPL = address(uint160(uint256(vm.load(HOP1, EIP1967_IMPL))));
        require(HOP1 != address(0) && UR_IMPL != address(0), "two hops");
        require(vm.load(UR_IMPL, EIP1967_IMPL) == bytes32(0), "the final hop");
        cRoot = UR.ROOT_REGISTRY();
        (cRootCodeHash, cUrCodeHash, cEthCodeHash) = (cRoot.codehash, UR_IMPL.codehash, address(ETH_REGISTRY).codehash);
        _freshParent();
        fc = _commit(fureg, fParent, FA);
    }

    // ------------------------------------------------------------------ fixture

    function _freshParent() internal {
        fParent = string.concat("g2-test-lock-", vm.toString(vm.getBlockNumber()));
        fParentId = uint256(keccak256(bytes(fParent)));
        fo = makeAddr("g2-lock-parent-owner");
        uint64 dur = 365 days;
        vm.startPrank(fo);
        USDC.mint(fo, 100e6);
        USDC.approve(address(REGISTRAR), type(uint256).max);
        bytes32 secret = keccak256("g2-lock");
        REGISTRAR.commit(REGISTRAR.makeCommitment(fParent, fo, secret, address(0), address(0), dur, bytes32(0)));
        vm.warp(vm.getBlockTimestamp() + REGISTRAR.MIN_COMMITMENT_AGE() + 1);
        REGISTRAR.register(fParent, fo, secret, address(0), address(0), dur, address(USDC), bytes32(0));
        fureg = _clone(fo, "g2-lock-ureg");
        ETH_REGISTRY.setSubregistry(fParentId, address(fureg));
        fureg.setParent(address(ETH_REGISTRY), fParent);
        fureg.register(FA, fo, address(0), address(res), 0, ETH_REGISTRY.getExpiry(fParentId));
        vm.stopPrank();
    }

    /// @notice A commitment for `u`'s `agent` name: the ROOT and UR links are the values frozen in setUp, and the
    ///         resolver is ours (what is pre-registered); nothing here is read from the state under test.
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

    /// @notice The fresh path's commitment, built once in setUp.
    function _fc() internal view returns (LockCheck.Commit memory) {
        return fc;
    }

    /// @notice The lock (spec §2 steps 1-2), by `o`: every root role on the UserRegistry except REGISTRAR (RENEW and
    ///         its admin go too: g4 D7, owner ruling s12); SET_SUBREGISTRY, SET_RESOLVER and their admins on the parent
    ///         token.
    function _lock(address o, IReg u, uint256 pid) internal {
        vm.startPrank(o);
        u.revokeRootRoles(
            _withAdmin(
                ROLE_SET_PARENT | ROLE_UNREGISTER | ROLE_RENEW | ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER | ROLE_UPGRADE
            )
                | (ROLE_REGISTRAR << 128),
            o
        );
        // the registrar grants the registrant no UNREGISTER (or its admin) on the parent token, so there is none of
        // ours to revoke (EAC refuses revoking a role whose admin one lacks); check 2 still counts it for EVERY account
        ETH_REGISTRY.revokeRoles(pid, _withAdmin(ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER), o);
        vm.stopPrank();
    }

    function _lockF() internal {
        _lock(fo, fureg, fParentId);
    }

    function _outcome(LockCheck.Commit memory c) internal view returns (LockCheck.Outcome) {
        return lc.check(c, vm.getBlockNumber()).outcome;
    }

    function _eq(LockCheck.Outcome a, LockCheck.Outcome b, string memory m) internal pure {
        assertEq(uint8(a), uint8(b), m);
    }

    // ------------------------------------------------------------------ the genuine path

    /// @notice PC: before the lock the predicate reads "not locked" (check 1); after it, LOCKED until
    ///         min(agent expiry, parent expiry); only the registrar role is kept: RENEW and every admin role are gone
    ///         (g4 D7), so no one of ours can re-grant RENEW or move an agent name's expiry.
    function test_PC_TLOCK_genuine_path_locks() public {
        _eq(_outcome(_fc()), LockCheck.Outcome.NOT_LOCKED, "before the lock");
        assertTrue(fureg.hasRootRoles(_withAdmin(ROLE_RENEW), fo), "PC: RENEW and its admin are held before the lock");
        _lockF();
        LockCheck.Report memory r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.LOCKED, "after the lock");
        assertTrue(r.rootLinks && r.check0Ours && r.check1 && r.check2 && r.check3);
        uint64 ea = fureg.getExpiry(uint256(keccak256(bytes(FA))));
        uint64 ep = ETH_REGISTRY.getExpiry(fParentId);
        assertEq(r.lockEnd, ea < ep ? ea : ep);
        assertTrue(fureg.hasRootRoles(ROLE_REGISTRAR, fo), "registrar kept");
        assertEq(fureg.roles(0, fo), ROLE_REGISTRAR, "only the registrar role is left: no RENEW, no admin role");
    }

    /// @notice The same lock on the warrantine.eth path: LOCKED, and the Universal Resolver still serves the
    ///         computed `warrant` (A7 PC after the lock).
    function test_PC_TLOCK_warrantine_path_locks_and_resolves() public {
        address o = ETH_REGISTRY.findOwner(PARENT);
        _lock(o, ureg, parentId);
        _eq(_outcome(_commit(ureg, PARENT, L_KESTREL)), LockCheck.Outcome.LOCKED, "warrantine.eth locked");
        _eq(_outcome(_commit(ureg, PARENT, L_MAGPIE)), LockCheck.Outcome.LOCKED, "magpie locked");
        assertEq(_urText(L_KESTREL, "warrant"), _expectWarrant(kId));
    }

    // ------------------------------------------------------------------ our overrules revert after the lock

    /// @notice After the lock, setResolver / setSubregistry on the agent token and the parent token revert
    ///         EACUnauthorizedAccountRoles, an unregister reverts, a re-register reverts LabelAlreadyRegistered and a
    ///         role re-grant reverts EACCannotGrantRoles. PC: each succeeds before the lock.
    function test_TLOCK_post_lock_overrules_revert() public {
        uint256 aId = uint256(keccak256(bytes(FA)));
        address other = address(new Elsewhere());
        uint256 s = vm.snapshotState();
        // PC, each before the lock
        vm.startPrank(fo);
        fureg.setResolver(aId, other);
        fureg.setSubregistry(aId, other);
        ETH_REGISTRY.setResolver(fParentId, other);
        ETH_REGISTRY.setSubregistry(fParentId, other);
        vm.stopPrank();
        assertEq(ETH_REGISTRY.getSubregistry(fParent), other);
        vm.revertToState(s);
        vm.startPrank(fo);
        fureg.grantRootRoles(ROLE_SET_RESOLVER, alice2);
        fureg.unregister(aId);
        fureg.register(FA, alice2, address(0), other, 0, ETH_REGISTRY.getExpiry(fParentId));
        vm.stopPrank();
        assertEq(fureg.getResolver(FA), other);
        vm.revertToState(s);

        _lockF();
        uint256 aRes = fureg.getResource(aId);
        uint256 pRes = ETH_REGISTRY.getResource(fParentId);
        vm.startPrank(fo);
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, aRes, ROLE_SET_RESOLVER, fo));
        fureg.setResolver(aId, other);
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, aRes, ROLE_SET_SUBREGISTRY, fo));
        fureg.setSubregistry(aId, other);
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, pRes, ROLE_SET_RESOLVER, fo));
        ETH_REGISTRY.setResolver(fParentId, other);
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, pRes, ROLE_SET_SUBREGISTRY, fo));
        ETH_REGISTRY.setSubregistry(fParentId, other);
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, aRes, ROLE_UNREGISTER, fo));
        fureg.unregister(aId);
        uint64 exp = ETH_REGISTRY.getExpiry(fParentId);
        vm.expectRevert(abi.encodeWithSelector(LabelAlreadyRegistered.selector, FA));
        fureg.register(FA, alice2, address(0), other, 0, exp);
        vm.expectRevert(abi.encodeWithSelector(EACCannotGrantRoles.selector, uint256(0), ROLE_SET_RESOLVER, fo));
        fureg.grantRootRoles(ROLE_SET_RESOLVER, alice2);
        vm.expectRevert(abi.encodeWithSelector(EACCannotGrantRoles.selector, pRes, ROLE_SET_SUBREGISTRY, fo));
        ETH_REGISTRY.grantRoles(fParentId, ROLE_SET_SUBREGISTRY, alice2);
        vm.stopPrank();
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "still locked");
        assertEq(fureg.getResolver(FA), address(res));
    }

    /// @notice The parent-token bit the lock keeps (CAN_TRANSFER_ADMIN) is no overrule: after the lock `fo` transfers
    ///         the warrantine.eth-like parent token to a fresh account, which receives only CAN_TRANSFER_ADMIN (the
    ///         transfer moves the holder's bitmap, PermissionedRegistry._update); its grantRoles, setSubregistry and
    ///         setResolver each revert, and the outcome stays LOCKED. PC: before the lock the same transfer hands the
    ///         recipient SET_SUBREGISTRY / SET_RESOLVER and their admins, and it repoints the parent.
    function test_TLOCK_parent_token_transfer_after_lock_no_overrule() public {
        address rcpt = makeAddr("g2-lock-parent-recipient");
        address other = address(new Elsewhere());
        uint256 pRes = ETH_REGISTRY.getResource(fParentId);
        uint256 kept = _withAdmin(ROLE_SET_SUBREGISTRY | ROLE_SET_RESOLVER) | ROLE_CAN_TRANSFER_ADMIN;
        assertEq(ETH_REGISTRY.roles(fParentId, fo), kept, "the registrant's parent-token roles");
        uint256 s = vm.snapshotState();
        // PC: before the lock the transfer carries every role, and the recipient overrules
        uint256 tid = ETH_REGISTRY.getTokenId(fParentId);
        vm.prank(fo);
        ETH_REGISTRY.safeTransferFrom(fo, rcpt, tid, 1, "");
        assertEq(ETH_REGISTRY.ownerOf(tid), rcpt, "PC: transferred");
        assertEq(ETH_REGISTRY.roles(fParentId, rcpt), kept, "PC: the recipient holds the moved bitmap");
        assertEq(ETH_REGISTRY.roles(fParentId, fo), 0, "PC: the sender holds none");
        vm.startPrank(rcpt);
        ETH_REGISTRY.setSubregistry(fParentId, other);
        ETH_REGISTRY.setResolver(fParentId, other);
        vm.stopPrank();
        assertEq(ETH_REGISTRY.getSubregistry(fParent), other, "PC: the recipient repointed the parent");
        vm.revertToState(s);

        _lockF();
        assertEq(ETH_REGISTRY.roles(fParentId, fo), ROLE_CAN_TRANSFER_ADMIN, "the lock keeps only CAN_TRANSFER_ADMIN");
        tid = ETH_REGISTRY.getTokenId(fParentId); // the revoke regenerated the token
        vm.prank(fo);
        ETH_REGISTRY.safeTransferFrom(fo, rcpt, tid, 1, "");
        assertEq(ETH_REGISTRY.ownerOf(tid), rcpt, "transferred after the lock");
        assertEq(ETH_REGISTRY.roles(fParentId, rcpt), ROLE_CAN_TRANSFER_ADMIN, "the recipient gets CAN_TRANSFER_ADMIN only");
        assertEq(ETH_REGISTRY.getResource(fParentId), pRes, "same resource");
        vm.startPrank(rcpt);
        vm.expectRevert(abi.encodeWithSelector(EACCannotGrantRoles.selector, pRes, ROLE_SET_SUBREGISTRY, rcpt));
        ETH_REGISTRY.grantRoles(fParentId, ROLE_SET_SUBREGISTRY, rcpt);
        vm.expectRevert(abi.encodeWithSelector(EACCannotGrantRoles.selector, pRes, ROLE_SET_RESOLVER, rcpt));
        ETH_REGISTRY.grantRoles(fParentId, ROLE_SET_RESOLVER, rcpt);
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, pRes, ROLE_SET_SUBREGISTRY, rcpt));
        ETH_REGISTRY.setSubregistry(fParentId, other);
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, pRes, ROLE_SET_RESOLVER, rcpt));
        ETH_REGISTRY.setResolver(fParentId, other);
        vm.stopPrank();
        // nor can the old owner, now holding nothing
        vm.prank(fo);
        vm.expectRevert(abi.encodeWithSelector(EACUnauthorizedAccountRoles.selector, pRes, ROLE_SET_SUBREGISTRY, fo));
        ETH_REGISTRY.setSubregistry(fParentId, other);
        assertEq(ETH_REGISTRY.getSubregistry(fParent), address(fureg), "the parent still points at the registry");
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "still locked after the transfer");
    }

    // ------------------------------------------------------------------ lying paths read "not locked"

    /// @notice Pre-lock the parent points at a lying registry, then locks: "not locked" against the committed
    ///         UserRegistry (getSubregistry differs) and against a commitment naming the liar (verifyContract
    ///         reverts). PC: the genuine path reads LOCKED.
    function test_TLOCK_lying_subregistry_not_locked() public {
        uint256 s = vm.snapshotState();
        _lockF();
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "PC");
        vm.revertToState(s);
        LockCheck.Commit memory genuine = _fc();
        LyingRegistry liar = new LyingRegistry(address(res));
        vm.prank(fo);
        ETH_REGISTRY.setSubregistry(fParentId, address(liar));
        _lockF();
        LockCheck.Report memory r = lc.check(genuine, vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.NOT_LOCKED, "against the committed registry");
        assertFalse(r.check0Ours);
        LockCheck.Commit memory c = _commit(IReg(address(liar)), fParent, FA);
        r = lc.check(c, vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.NOT_LOCKED, "against a commitment naming the liar");
        assertTrue(r.check1 && r.check2 && r.check3, "the liar passes every other check");
    }

    /// @notice A factory clone of ANOTHER implementation (the liar's) reads "not locked": verifyContract returns that
    ///         implementation, not the audited UserRegistry. PC: the genuine clone reads LOCKED.
    function test_TLOCK_clone_of_other_impl_not_locked() public {
        LyingRegistry impl = new LyingRegistry(address(res));
        vm.prank(fo);
        address clone = VFACTORY.deployProxy(address(impl), uint256(keccak256("g2-lock-liar-clone")), "");
        assertEq(VFACTORY.verifyContract(clone), address(impl), "the factory names the other implementation");
        uint256 s = vm.snapshotState();
        _lockF();
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "PC: the genuine clone");
        vm.revertToState(s);
        vm.prank(fo);
        ETH_REGISTRY.setSubregistry(fParentId, clone);
        _lockF();
        LockCheck.Report memory r = lc.check(_commit(IReg(clone), fParent, FA), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.NOT_LOCKED, "a clone of another implementation");
        assertTrue(r.check1 && r.check2 && r.check3 && r.rootLinks);
    }

    /// @notice A plain (non-factory) proxy of the audited UserRegistry, set up and locked exactly like ours, reads
    ///         "not locked": the factory cannot verify it. PC: the factory clone reads LOCKED.
    function test_TLOCK_plain_user_registry_not_locked() public {
        Grant[] memory g = new Grant[](1);
        g[0] = Grant(fo, _ourRegistryRoles());
        vm.startPrank(fo);
        IReg plain = IReg(
            address(new ERC1967Proxy(USER_REGISTRY_IMPL, abi.encodeWithSignature("initialize((address,uint256)[])", g)))
        );
        vm.stopPrank();
        uint256 s = vm.snapshotState();
        _lockF();
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "PC");
        vm.revertToState(s);
        vm.startPrank(fo);
        ETH_REGISTRY.setSubregistry(fParentId, address(plain));
        plain.setParent(address(ETH_REGISTRY), fParent);
        plain.register(FA, fo, address(0), address(res), 0, ETH_REGISTRY.getExpiry(fParentId));
        vm.stopPrank();
        _lock(fo, plain, fParentId);
        assertTrue(plain.isEmancipated(), "a real, emancipated UserRegistry");
        LockCheck.Report memory r = lc.check(_commit(plain, fParent, FA), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.NOT_LOCKED, "not from the factory");
        assertTrue(r.check1 && r.check2 && r.check3 && r.rootLinks);
        assertEq(_urText(_dns(FA, fParent, "eth"), "warrant"), "", "it still resolves (to nothing here)");
    }

    /// @notice A root SET_RESOLVER (with its admin) left granted to a second account on USER_REGISTRY before the
    ///         lock: check 1 fails, "not locked" (a real grant: no vm.store). PC: without it, LOCKED.
    function test_TLOCK_leftover_root_set_resolver_not_locked() public {
        uint256 s = vm.snapshotState();
        _lockF();
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "PC");
        vm.revertToState(s);
        vm.prank(fo);
        fureg.grantRootRoles(_withAdmin(ROLE_SET_RESOLVER), alice2);
        _lockF();
        LockCheck.Report memory r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.NOT_LOCKED, "a leftover root role");
        assertFalse(r.check1);
        assertTrue(r.check0Ours && r.check2 && r.check3, "only check 1 sees it");
        vm.prank(alice2);
        fureg.setResolver(uint256(keccak256(bytes(FA))), address(0xBEEF)); // the overrule it allows
    }

    /// @notice A token-level grant on the agent name, made before the lock, survives the root revoke: check 3 fails,
    ///         "not locked". PC: a clean token passes.
    function test_TLOCK_token_level_grant_not_locked() public {
        uint256 aId = uint256(keccak256(bytes(FA)));
        uint256 s = vm.snapshotState();
        _lockF();
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "PC: a clean token");
        vm.revertToState(s);
        vm.prank(fo);
        fureg.grantRoles(aId, ROLE_SET_RESOLVER, alice2);
        _lockF();
        LockCheck.Report memory r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.NOT_LOCKED, "a token-level grant");
        assertTrue(r.check1, "isEmancipated() cannot see it");
        assertFalse(r.check3);
        vm.prank(alice2);
        fureg.setResolver(aId, address(0xBEEF)); // the overrule it allows
    }

    /// @notice A parent-token role granted to a second account before the lock survives our own revoke: check 2
    ///         fails, "not locked". PC: the clean parent reads LOCKED.
    function test_TLOCK_parent_token_grant_second_account_not_locked() public {
        uint256 s = vm.snapshotState();
        _lockF();
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "PC: the clean parent");
        vm.revertToState(s);
        vm.prank(fo);
        ETH_REGISTRY.grantRoles(fParentId, ROLE_SET_RESOLVER, alice2);
        _lockF();
        LockCheck.Report memory r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.NOT_LOCKED, "a second holder on the parent token");
        assertFalse(r.check2);
        assertTrue(ETH_REGISTRY.isEmancipated(), "check 2's count is what sees it");
    }

    // ------------------------------------------------------------------ the ENS root and the Universal Resolver

    /// @notice After the lock, the ENS root's `eth` owner repoints `eth`: "not locked (ENS root changed)". PC: LOCKED
    ///         just before.
    function test_TLOCK_root_eth_owner_prank_root_changed() public {
        _lockF();
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "PC");
        IReg root = IReg(UR.ROOT_REGISTRY());
        address ethOwner = root.findOwner("eth");
        address fresh = address(new Elsewhere());
        vm.prank(ethOwner);
        root.setSubregistry(uint256(keccak256("eth")), fresh);
        LockCheck.Report memory r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.NOT_LOCKED_ROOT_CHANGED, "eth repointed");
        assertFalse(r.rootLinks);
    }

    /// @notice After the lock, the first hop's admin upgrades the Universal Resolver: "not locked (ENS root
    ///         changed)". PC: LOCKED just before.
    function test_TLOCK_UR_hop0_admin_upgrade_root_changed() public {
        _hopUpgrade(address(UR));
    }

    /// @notice The same for the second hop's own admin.
    function test_TLOCK_UR_hop1_admin_upgrade_root_changed() public {
        _hopUpgrade(HOP1);
    }

    function _hopUpgrade(address hop) internal {
        _lockF();
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "PC");
        address admin = address(uint160(uint256(vm.load(hop, EIP1967_ADMIN))));
        assertTrue(admin != address(0), "the hop has an admin");
        address fresh = address(new Elsewhere());
        vm.prank(admin);
        IHop(hop).upgradeTo(fresh);
        assertEq(address(uint160(uint256(vm.load(hop, EIP1967_IMPL)))), fresh, "upgraded");
        LockCheck.Report memory r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.NOT_LOCKED_ROOT_CHANGED, "hop upgraded");
    }

    /// @notice A pinned block more than 10 blocks behind the head reads "unknown (stale read)". PC: 10 behind reads
    ///         LOCKED.
    function test_TLOCK_stale_pinned_block_unknown() public {
        _lockF();
        uint256 b = vm.getBlockNumber();
        _eq(lc.check(_fc(), b + 10).outcome, LockCheck.Outcome.LOCKED, "PC: 10 behind");
        _eq(lc.check(_fc(), b + 11).outcome, LockCheck.Outcome.UNKNOWN_STALE, "11 behind");
    }

    /// @notice The nine bits isEmancipated() reads have no root holder on the pinned ETH_REGISTRY at the fork block
    ///         (the cited premise of the EQUIVALENT check-2 isEmancipated() mutant). PC: our UserRegistry before the
    ///         lock has holders of them.
    function test_TLOCK_eth_registry_nine_bits_no_root_holder() public view {
        assertEq(lc.UNEMANCIPATED(), UNEMANCIPATED);
        (uint256 counts,) = ETH_REGISTRY.getAssigneeCount(0, lc.UNEMANCIPATED());
        assertEq(counts, 0);
        assertTrue(ETH_REGISTRY.isEmancipated());
        (counts,) = fureg.getAssigneeCount(0, lc.UNEMANCIPATED());
        assertGt(counts, 0, "PC");
    }

    // ------------------------------------------------------------------ EXPIRY

    /// @notice Without a renewal the parent and the agent name expire together: "lock ended".
    function test_TLOCK_no_renewal_lock_ended() public {
        _lockF();
        LockCheck.Report memory r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.LOCKED, "PC");
        vm.warp(r.lockEnd - 1);
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "PC: a second before");
        vm.warp(r.lockEnd);
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCK_ENDED, "at the end");
    }

    /// @notice Outcome order (1) before (2): past the lock's end AND with `eth` repointed in the ENS root, the
    ///         predicate reads "not locked (ENS root changed)", not "lock ended". PC: LOCKED before the end, and
    ///         LOCK_ENDED past it while the root is untouched.
    function test_TLOCK_lock_ended_then_root_changed_root_first() public {
        _lockF();
        LockCheck.Report memory r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.LOCKED, "PC: locked");
        IReg root = IReg(UR.ROOT_REGISTRY());
        address ethOwner = root.findOwner("eth");
        address fresh = address(new Elsewhere());
        vm.warp(r.lockEnd);
        r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.LOCK_ENDED, "PC: lock ended, root untouched");
        assertTrue(r.rootLinks);
        vm.prank(ethOwner);
        root.setSubregistry(uint256(keccak256("eth")), fresh);
        r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.NOT_LOCKED_ROOT_CHANGED, "the root outcome comes first");
        assertFalse(r.rootLinks);
        assertGe(vm.getBlockTimestamp(), r.lockEnd, "and the lock has ended");
    }

    /// @notice Anyone renews the parent; at the agent name's own expiry the lock ends, the kept REGISTRAR can then
    ///         re-register the label (the documented limit; PC: before expiry it reverts LabelAlreadyRegistered),
    ///         and a token-level grant on the new token reads "not locked" (PC: a clean token passes).
    function test_TLOCK_renew_then_warp_to_agent_expiry() public {
        _lockF();
        uint256 aId = uint256(keccak256(bytes(FA)));
        uint64 agentExp = fureg.getExpiry(aId);
        address stranger = makeAddr("g2-lock-stranger");
        vm.startPrank(stranger);
        USDC.mint(stranger, 100e6);
        USDC.approve(address(REGISTRAR), type(uint256).max);
        REGISTRAR.renew(RenewData(fParent, 365 days, bytes32(0)), address(USDC));
        vm.stopPrank();
        uint64 pExp = ETH_REGISTRY.getExpiry(fParentId);
        assertGt(pExp, agentExp, "the parent outlives the agent name");
        LockCheck.Report memory r = lc.check(_fc(), vm.getBlockNumber());
        _eq(r.outcome, LockCheck.Outcome.LOCKED, "PC");
        assertEq(r.lockEnd, agentExp, "the lock ends at the agent name's expiry, not the parent's");
        vm.prank(fo);
        vm.expectRevert(abi.encodeWithSelector(LabelAlreadyRegistered.selector, FA));
        fureg.register(FA, fo, address(0), address(res), 0, pExp);

        vm.warp(agentExp);
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCK_ENDED, "lock ended");
        uint256 s = vm.snapshotState();
        vm.prank(fo);
        fureg.register(FA, fo, address(0), address(res), 0, pExp); // the documented limit
        _eq(_outcome(_fc()), LockCheck.Outcome.LOCKED, "PC: a clean re-registered token passes");
        vm.revertToState(s);
        vm.prank(fo);
        fureg.register(FA, fo, address(0), address(res), ROLE_SET_RESOLVER, pExp);
        LockCheck.Report memory r2 = lc.check(_fc(), vm.getBlockNumber());
        _eq(r2.outcome, LockCheck.Outcome.NOT_LOCKED, "a token-level grant on the new token");
        assertFalse(r2.check3);
    }

    // ------------------------------------------------------------------ the resolver verifier (A7 i, ii, iv, v)

    function _mapping(string memory label) internal view returns (LockCheck.Mapping memory m) {
        WarrantResolver.Entry[] memory e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
        for (uint256 i; i < e.length; ++i) {
            if (keccak256(bytes(e[i].label)) == keccak256(bytes(label))) {
                return LockCheck.Mapping(label, address(res).codehash, e[i].chain, e[i].target, e[i].agentId, e[i].seedBlock);
            }
        }
        revert("no such label");
    }

    function _repoint(string memory label, address to) internal {
        vm.prank(ETH_REGISTRY.findOwner(PARENT));
        ureg.setResolver(uint256(keccak256(bytes(label))), to);
    }

    /// @notice PC: the canonical resolver passes for every committed name; every resolver has the same runtime, so
    ///         the code hash alone cannot tell two tables apart.
    function test_PC_A7_verifier_canonical_passes() public {
        string[4] memory ls = [L_KESTREL, L_MAGPIE, L_HEDERA, L_UNBOUND];
        for (uint256 i; i < 4; ++i) {
            assertTrue(lc.verifyResolver(address(ureg), _mapping(ls[i])), ls[i]);
        }
        WarrantResolver other = new WarrantResolver(_entries(kSeed + 1, mSeed, HEDERA_AGENT + 1, alice2));
        assertEq(address(other).codehash, address(res).codehash, "one runtime for every table");
    }

    /// @notice (i) other code that answers `entry` with the committed tuple: UNVERIFIED.
    function test_A7_verifier_i_other_code() public {
        LockCheck.Mapping memory m = _mapping(L_KESTREL);
        address forged = address(new ForgedResolver(m.chain, m.target, m.agentId, m.seedBlock));
        _repoint(L_KESTREL, forged);
        assertFalse(lc.verifyResolver(address(ureg), m));
        _repoint(L_KESTREL, address(res));
        assertTrue(lc.verifyResolver(address(ureg), m), "PC");
    }

    /// @notice (ii) the same code with kestrel mapped to another agentId: UNVERIFIED.
    function test_A7_verifier_ii_other_agent() public {
        WarrantResolver.Entry[] memory e = _entries(kSeed, mSeed, HEDERA_AGENT, hederaFund);
        e[0].agentId = mId;
        _repoint(L_KESTREL, address(new WarrantResolver(e)));
        assertFalse(lc.verifyResolver(address(ureg), _mapping(L_KESTREL)));
        assertTrue(lc.verifyResolver(address(ureg), _mapping(L_MAGPIE)), "PC: magpie untouched");
    }

    /// @notice (iv) the same code with a changed Hedera contract pointer: UNVERIFIED.
    function test_A7_verifier_iv_hedera_pointer() public {
        _repoint(L_HEDERA, address(new WarrantResolver(_entries(kSeed, mSeed, HEDERA_AGENT, alice2))));
        assertFalse(lc.verifyResolver(address(ureg), _mapping(L_HEDERA)));
        assertTrue(lc.verifyResolver(address(ureg), _mapping(L_KESTREL)), "PC");
    }

    /// @notice (v) the same code with a changed seedBlock: UNVERIFIED.
    function test_A7_verifier_v_seed_block() public {
        _repoint(L_KESTREL, address(new WarrantResolver(_entries(kSeed - 1, mSeed, HEDERA_AGENT, hederaFund))));
        assertFalse(lc.verifyResolver(address(ureg), _mapping(L_KESTREL)));
    }

    /// @notice The committed seedBlock equals the block of the pinned tier factory's only `Deployed` log for the
    ///         entry's vault (PC); a shifted one reads UNVERIFIED.
    function test_A7_seed_block_matches_deployed_log() public {
        assertTrue(lc.verifySeed(FACTORY, K_VAULT, kSeed), "PC kestrel");
        assertTrue(lc.verifySeed(FACTORY, M_VAULT, mSeed), "PC magpie");
        assertFalse(lc.verifySeed(FACTORY, K_VAULT, kSeed + 1));
        assertFalse(lc.verifySeed(FACTORY, K_VAULT, kSeed - 1));
        assertFalse(lc.verifySeed(FACTORY, K_VAULT, mSeed), "another vault's block");
        assertFalse(lc.verifySeed(address(VFACTORY), K_VAULT, kSeed), "another factory");
    }
}

/// @notice Other code serving `entry` with the committed tuple (variant i).
contract ForgedResolver {
    uint256 immutable C;
    address immutable T;
    uint256 immutable A;
    uint64 immutable S;

    constructor(uint256 c, address t, uint256 a, uint64 s) {
        (C, T, A, S) = (c, t, a, s);
    }

    function entry(bytes32) external view returns (uint256, address, uint256, uint64) {
        return (C, T, A, S);
    }
}
