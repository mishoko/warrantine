// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Vm} from "forge-std/Vm.sol";
import {WarrantResolver} from "../../../src/WarrantResolver.sol";
import {ITouchstoneFactory} from "touchstone/interfaces/ITouchstoneFactory.sol";

/// @title LockCheck (test-side reference predicates)
/// @notice The reference implementation of spec §2 THE LOCK (checks 0-3, EXPIRY, the ordered outcomes, one pinned
///         block at most 10 behind the head) and of the `warrant-check` resolver verifier (the full committed entry,
///         the runtime code hash, and the committed seed block against the tier factory's `Deployed` log). These
///         predicates live in test code until the `warrant-check` skill exists; the skill must implement exactly this.
///         Every read is an eth_call at the fork's current block (the pinned block); a call that reverts is a failed
///         conjunct. An RPC error ("unknown (read failed)") cannot occur inside one EVM run and is the reader's case.
contract LockCheck {
    Vm private constant vm = Vm(address(uint160(uint256(keccak256("hevm cheat code")))));

    bytes32 internal constant EIP1967_IMPL = 0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc;
    uint256 internal constant MAX_BEHIND = 10;

    uint256 internal constant ROLE_UNREGISTER = 1 << 12;
    uint256 internal constant ROLE_SET_SUBREGISTRY = 1 << 20;
    uint256 internal constant ROLE_SET_RESOLVER = 1 << 24;
    uint256 internal constant ROLE_CAN_TRANSFER_ADMIN = (1 << 28) << 128;
    uint256 internal constant ROLE_UPGRADE = 1 << 124;
    /// @notice The nine bits `isEmancipated()` reads (UNEMANCIPATED_ROLE_BITMAP).
    uint256 public constant UNEMANCIPATED = ROLE_CAN_TRANSFER_ADMIN | ROLE_SET_SUBREGISTRY
        | (ROLE_SET_SUBREGISTRY << 128) | ROLE_SET_RESOLVER | (ROLE_SET_RESOLVER << 128) | ROLE_UNREGISTER
        | (ROLE_UNREGISTER << 128) | ROLE_UPGRADE | (ROLE_UPGRADE << 128);
    /// @notice Check 2's six bits on the parent token.
    uint256 public constant PARENT_SIX = ROLE_SET_SUBREGISTRY | (ROLE_SET_SUBREGISTRY << 128) | ROLE_SET_RESOLVER
        | (ROLE_SET_RESOLVER << 128) | ROLE_UNREGISTER | (ROLE_UNREGISTER << 128);

    enum Outcome {
        LOCKED,
        UNKNOWN_STALE,
        UNKNOWN_READ_FAILED,
        NOT_LOCKED_ROOT_CHANGED,
        LOCK_ENDED,
        NOT_LOCKED
    }

    /// @notice What is committed before the lock (pre-registered), for one agent name.
    struct Commit {
        address[] hops; // UR = hops[0] -> ... -> hops[n] (the final implementation)
        bytes32 urCodeHash; // EXTCODEHASH(hops[n])
        address root;
        bytes32 rootCodeHash;
        address ethRegistry;
        bytes32 ethRegistryCodeHash;
        address factory; // the VerifiableFactory
        string parentLabel;
        address userRegistry;
        address userRegistryImpl;
        string agentLabel;
        address resolver;
    }

    struct Report {
        Outcome outcome;
        uint64 lockEnd; // min(agent expiry, parent expiry); 0 if either read failed
        bool rootLinks;
        bool check0Ours;
        bool check1;
        bool check2;
        bool check3;
    }

    // ------------------------------------------------------------------ THE LOCK

    /// @param head the head block the reader fetched in the same run; the pinned block is the current block
    function check(Commit memory c, uint256 head) public view returns (Report memory r) {
        uint256 pinned = vm.getBlockNumber();
        if (head > pinned + MAX_BEHIND || head < pinned) {
            r.outcome = Outcome.UNKNOWN_STALE;
            return r;
        }
        r.rootLinks = _rootLinks(c);
        uint256 agentId = uint256(keccak256(bytes(c.agentLabel)));
        uint256 parentId = uint256(keccak256(bytes(c.parentLabel)));
        // check 0, our links
        r.check0Ours = _addr(c.ethRegistry, abi.encodeWithSignature("getSubregistry(string)", c.parentLabel))
            == c.userRegistry
            && _addr(c.factory, abi.encodeWithSignature("verifyContract(address)", c.userRegistry)) == c.userRegistryImpl
            && c.userRegistryImpl != address(0)
            && _addr(c.userRegistry, abi.encodeWithSignature("getResolver(string)", c.agentLabel)) == c.resolver;
        // check 1 and check 3 read USER_REGISTRY only
        r.check1 = _flag(c.userRegistry, abi.encodeWithSignature("isEmancipated()"));
        r.check3 = _zeroCount(c.userRegistry, agentId, UNEMANCIPATED);
        // check 2 reads ETH_REGISTRY only
        r.check2 = _zeroCount(c.ethRegistry, parentId, PARENT_SIX)
            && _flag(c.ethRegistry, abi.encodeWithSignature("isEmancipated()"));
        // EXPIRY: the agent's from USER_REGISTRY, the parent's from ETH_REGISTRY
        (bool okA, uint256 ea) = _word(c.userRegistry, abi.encodeWithSignature("getExpiry(uint256)", agentId));
        (bool okP, uint256 ep) = _word(c.ethRegistry, abi.encodeWithSignature("getExpiry(uint256)", parentId));
        if (okA && okP) r.lockEnd = uint64(ea < ep ? ea : ep);

        // outcomes, first match wins
        if (!r.rootLinks) r.outcome = Outcome.NOT_LOCKED_ROOT_CHANGED;
        else if (okA && okP && vm.getBlockTimestamp() >= r.lockEnd) r.outcome = Outcome.LOCK_ENDED;
        else if (!(okA && okP && r.check0Ours && r.check1 && r.check2 && r.check3)) r.outcome = Outcome.NOT_LOCKED;
        else r.outcome = Outcome.LOCKED;
    }

    /// @notice Check 0's ROOT/UR links: each hop's EIP-1967 slot names the next, the final hop's slot is empty and
    ///         its code is the committed one, UR.ROOT_REGISTRY() and ROOT's code, ROOT.getSubregistry("eth") and
    ///         ETH_REGISTRY's code.
    function _rootLinks(Commit memory c) internal view returns (bool) {
        uint256 n = c.hops.length;
        if (n == 0) return false;
        for (uint256 i; i + 1 < n; ++i) {
            if (address(uint160(uint256(vm.load(c.hops[i], EIP1967_IMPL)))) != c.hops[i + 1]) return false;
        }
        address last = c.hops[n - 1];
        if (vm.load(last, EIP1967_IMPL) != bytes32(0) || last.codehash != c.urCodeHash) return false;
        if (_addr(c.hops[0], abi.encodeWithSignature("ROOT_REGISTRY()")) != c.root) return false;
        if (c.root.codehash != c.rootCodeHash) return false;
        if (_addr(c.root, abi.encodeWithSignature("getSubregistry(string)", "eth")) != c.ethRegistry) return false;
        return c.ethRegistry.codehash == c.ethRegistryCodeHash;
    }

    // ------------------------------------------------------------------ the resolver verifier (warrant-check)

    /// @notice The committed mapping of one name: the resolver's runtime hash and the FULL entry.
    struct Mapping {
        string label;
        bytes32 resolverCodeHash;
        uint256 chain;
        address target;
        uint256 agentId;
        uint64 seedBlock;
    }

    /// @notice VERIFIED iff the name's resolver (read from the UserRegistry the path points at) has the committed
    ///         runtime and serves the label's node with exactly the committed (chain, contract, agentId, seedBlock).
    function verifyResolver(address userRegistry, Mapping memory m) public view returns (bool) {
        address r = _addr(userRegistry, abi.encodeWithSignature("getResolver(string)", m.label));
        if (r == address(0) || r.codehash != m.resolverCodeHash) return false;
        bytes32 node = keccak256(abi.encodePacked(_parentNode(), keccak256(bytes(m.label))));
        (bool ok, bytes memory ret) = r.staticcall(abi.encodeCall(WarrantResolver.entry, (node)));
        if (!ok || ret.length != 128) return false;
        (uint256 chain, address target, uint256 agentId, uint64 seedBlock) =
            abi.decode(ret, (uint256, address, uint256, uint64));
        return chain == m.chain && target == m.target && agentId == m.agentId && seedBlock == m.seedBlock;
    }

    /// @notice The committed seed block is the block of the pinned tier factory's `Deployed` log whose vault is
    ///         `vault`, and that log is the only one: exactly one such log in `seedBlock`, and no code at the vault
    ///         in the block before (so no earlier deploy at that address).
    function verifySeed(address tierFactory, address vault, uint64 seedBlock) public returns (bool) {
        if (seedBlock == 0) return false;
        bytes32[] memory topics = new bytes32[](1);
        topics[0] = ITouchstoneFactory.Deployed.selector;
        Vm.EthGetLogs[] memory logs = vm.eth_getLogs(seedBlock, seedBlock, tierFactory, topics);
        uint256 n;
        for (uint256 i; i < logs.length; ++i) {
            if (logs[i].data.length >= 32 && abi.decode(logs[i].data, (address)) == vault) ++n;
        }
        if (n != 1) return false;
        bytes memory before = vm.rpc(
            "eth_getCode", string.concat("[\"", vm.toString(vault), "\",\"", _quantity(seedBlock - 1), "\"]")
        );
        return before.length == 0;
    }

    function _parentNode() internal pure returns (bytes32) {
        return keccak256(abi.encodePacked(keccak256(abi.encodePacked(bytes32(0), keccak256("eth"))), keccak256("warrantine")));
    }

    // ------------------------------------------------------------------ isolated reads (a revert is a failed conjunct)

    function _word(address t, bytes memory data) internal view returns (bool, uint256) {
        if (t.code.length == 0) return (false, 0);
        (bool ok, bytes memory ret) = t.staticcall(data);
        if (!ok || ret.length < 32) return (false, 0);
        return (true, abi.decode(ret, (uint256)));
    }

    function _addr(address t, bytes memory data) internal view returns (address) {
        (bool ok, uint256 w) = _word(t, data);
        return ok && w >> 160 == 0 ? address(uint160(w)) : address(0);
    }

    function _flag(address t, bytes memory data) internal view returns (bool) {
        (bool ok, uint256 w) = _word(t, data);
        return ok && w == 1;
    }

    function _zeroCount(address t, uint256 anyId, uint256 bitmap) internal view returns (bool) {
        (bool ok, uint256 w) = _word(t, abi.encodeWithSignature("getAssigneeCount(uint256,uint256)", anyId, bitmap));
        return ok && w == 0;
    }

    function _quantity(uint256 v) internal pure returns (string memory) {
        bytes memory d = "0123456789abcdef";
        bytes memory out = new bytes(64);
        uint256 n;
        do {
            out[63 - n++] = d[v & 15];
            v >>= 4;
        } while (v != 0);
        bytes memory q = new bytes(n);
        for (uint256 i; i < n; ++i) {
            q[i] = out[64 - n + i];
        }
        return string.concat("0x", string(q));
    }
}
