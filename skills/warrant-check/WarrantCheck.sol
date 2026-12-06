// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

/// @title WarrantCheck (the `warrant-check` skill's predicate)
/// @notice Run as ONE deployless `eth_call` at the pinned block: the call's data is this contract's creation code with
///         an abi-encoded `Query`, and the constructor returns the abi-encoded `Result` instead of runtime code. Every
///         read below therefore happens at that one block, and `block.number` / `block.timestamp` are the pinned
///         block's. The skill's script (`warrant_check.py`) only reads the head, the EIP-1967 slots of the committed
///         Universal Resolver hops (no contract can read another's storage) and the seed block's logs; every rule is
///         here, where the fork tests (`test/fork/ens/WarrantCheck.t.sol`) run the same creation code against the
///         `Lock.t.sol` fixtures and the reference `LockCheck.sol`.
/// @dev The lock is a port of `test/fork/ens/LockCheck.sol` (spec §2 THE LOCK: checks 0-3, EXPIRY, the ordered
///      outcomes, at most 10 blocks behind the head), conjunct by conjunct; each conjunct is a mutation site
///      `// [MU-xxx]` (audits/mutants.json, claim-map row C20, F-025). A call that reverts is a failed conjunct.
library WarrantCheckLib {
    uint256 internal constant MAX_BEHIND = 10;

    uint256 internal constant ROLE_UNREGISTER = 1 << 12;
    uint256 internal constant ROLE_SET_SUBREGISTRY = 1 << 20;
    uint256 internal constant ROLE_SET_RESOLVER = 1 << 24;
    uint256 internal constant ROLE_CAN_TRANSFER_ADMIN = (1 << 28) << 128;
    uint256 internal constant ROLE_UPGRADE = 1 << 124;
    /// @notice The nine bits `isEmancipated()` reads (UNEMANCIPATED_ROLE_BITMAP).
    uint256 internal constant UNEMANCIPATED = ROLE_CAN_TRANSFER_ADMIN | ROLE_SET_SUBREGISTRY
        | (ROLE_SET_SUBREGISTRY << 128) | ROLE_SET_RESOLVER | (ROLE_SET_RESOLVER << 128) | ROLE_UNREGISTER
        | (ROLE_UNREGISTER << 128) | ROLE_UPGRADE | (ROLE_UPGRADE << 128);
    /// @notice Check 2's six bits on the parent token.
    uint256 internal constant PARENT_SIX = ROLE_SET_SUBREGISTRY | (ROLE_SET_SUBREGISTRY << 128) | ROLE_SET_RESOLVER
        | (ROLE_SET_RESOLVER << 128) | ROLE_UNREGISTER | (ROLE_UNREGISTER << 128);

    /// @dev Same order as LockCheck.Outcome. UNKNOWN_READ_FAILED is the script's (an RPC error), never set here.
    enum Outcome {
        LOCKED,
        UNKNOWN_STALE,
        UNKNOWN_READ_FAILED,
        NOT_LOCKED_ROOT_CHANGED,
        LOCK_ENDED,
        NOT_LOCKED
    }

    /// @notice What is committed before the lock, for one agent name (the fields of LockCheck.Commit).
    struct Commit {
        address[] hops; // UR = hops[0] -> ... -> hops[n-1] (the final implementation)
        bytes32 urCodeHash; // EXTCODEHASH(hops[n-1])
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

    /// @notice The deploy record's mapping of one name (audits/g2/names.json): the resolver and its runtime hash, and
    ///         the full entry the resolver must serve.
    struct Name {
        address userRegistry;
        string parentLabel;
        string label;
        bytes32 resolverCodeHash;
        uint256 chain;
        address target;
        uint256 agentId;
        uint64 seedBlock;
    }

    struct Verify {
        address resolver; // USER_REGISTRY.getResolver(label)
        bool codeHash; // its runtime hash is the recorded one
        bool entry; // entry(node) is exactly the recorded (chain, contract, agentId, seedBlock)
        bool verified; // all of the above (the seed block's log is the script's)
        address vault; // the registry's bound vault for agentId (for the script's seed-block check); 0 if unread
    }

    struct Status {
        bool ok; // the status() read succeeded
        uint8 status;
        uint8 reason;
        uint64 since;
    }

    struct Query {
        Name n;
        bool withLock; // false: no lock commitment is available, the lock is not evaluated
        Commit c;
        bytes32[] hopSlots; // the EIP-1967 implementation slot of each c.hops[i], read at the pinned block
        uint256 head; // the head block the reader fetched in the same run
    }

    struct Result {
        uint256 version; // 1; also keeps the first byte of the returned "code" 0x00 (EIP-3541)
        uint256 pinned;
        uint256 timestamp;
        Verify v;
        Status s;
        Report lock;
    }

    function run(Query memory q) internal view returns (Result memory r) {
        r.version = 1;
        r.pinned = block.number;
        r.timestamp = block.timestamp;
        r.v = verifyResolver(q.n);
        r.s = status(q.n);
        if (q.withLock) r.lock = lock(q.c, q.hopSlots, q.head);
        else r.lock.outcome = Outcome.UNKNOWN_READ_FAILED;
    }

    // ------------------------------------------------------------------ THE LOCK (port of LockCheck.check)

    /// @param hopSlots each committed hop's EIP-1967 implementation slot at the pinned block (this block)
    /// @param head the head block the reader fetched in the same run
    function lock(Commit memory c, bytes32[] memory hopSlots, uint256 head) internal view returns (Report memory r) {
        uint256 pinned = block.number;
        if (head > pinned + MAX_BEHIND || head < pinned) { // [MU-549] [MU-561]
            r.outcome = Outcome.UNKNOWN_STALE;
            return r;
        }
        r.rootLinks = rootLinks(c, hopSlots);
        uint256 agentId = uint256(keccak256(bytes(c.agentLabel)));
        uint256 parentId = uint256(keccak256(bytes(c.parentLabel)));
        // check 0, our links
        bool sub = _addr(c.ethRegistry, abi.encodeWithSignature("getSubregistry(string)", c.parentLabel))
            == c.userRegistry; // [MU-536]
        bool impl = _addr(c.factory, abi.encodeWithSignature("verifyContract(address)", c.userRegistry))
            == c.userRegistryImpl; // [MU-541]
        bool implSet = c.userRegistryImpl != address(0); // [MU-542]
        bool res = _addr(c.userRegistry, abi.encodeWithSignature("getResolver(string)", c.agentLabel))
            == c.resolver; // [MU-543]
        r.check0Ours = sub && impl && implSet && res;
        // check 1 and check 3 read USER_REGISTRY only
        r.check1 = _flag(c.userRegistry, abi.encodeWithSignature("isEmancipated()")); // [MU-540]
        r.check3 = _zeroCount(c.userRegistry, agentId, UNEMANCIPATED); // [MU-545]
        // check 2 reads ETH_REGISTRY only
        bool parentCount = _zeroCount(c.ethRegistry, parentId, PARENT_SIX); // [MU-544]
        bool parentEmancipated = _flag(c.ethRegistry, abi.encodeWithSignature("isEmancipated()")); // [MU-559]
        r.check2 = parentCount && parentEmancipated;
        // EXPIRY: the agent's from USER_REGISTRY, the parent's from ETH_REGISTRY
        (bool okA, uint256 ea) = _word(c.userRegistry, abi.encodeWithSignature("getExpiry(uint256)", agentId));
        (bool okP, uint256 ep) = _word(c.ethRegistry, abi.encodeWithSignature("getExpiry(uint256)", parentId));
        if (okA && okP) r.lockEnd = uint64(ea < ep ? ea : ep); // [MU-547]

        // outcomes, first match wins
        if (!r.rootLinks) r.outcome = Outcome.NOT_LOCKED_ROOT_CHANGED;
        else if (okA && okP && block.timestamp >= r.lockEnd) r.outcome = Outcome.LOCK_ENDED; // [MU-546] [MU-548]
        else if (!(okA && okP && r.check0Ours && r.check1 && r.check2 && r.check3)) r.outcome = Outcome.NOT_LOCKED;
        else r.outcome = Outcome.LOCKED;
    }

    /// @notice Check 0's ROOT/UR links: each hop's EIP-1967 slot names the next, the final hop's slot is empty and
    ///         its code is the committed one, UR.ROOT_REGISTRY() and ROOT's code, ROOT.getSubregistry("eth") and
    ///         ETH_REGISTRY's code.
    function rootLinks(Commit memory c, bytes32[] memory hopSlots) internal view returns (bool) {
        uint256 n = c.hops.length;
        if (n == 0 || hopSlots.length != n) return false;
        for (uint256 i; i + 1 < n; ++i) {
            if (address(uint160(uint256(hopSlots[i]))) != c.hops[i + 1]) return false; // [MU-538] [MU-539]
        }
        address last = c.hops[n - 1];
        if (hopSlots[n - 1] != bytes32(0)) return false; // [MU-555]
        if (last.codehash != c.urCodeHash) return false; // [MU-556]
        if (_addr(c.hops[0], abi.encodeWithSignature("ROOT_REGISTRY()")) != c.root) return false; // [MU-560]
        if (c.root.codehash != c.rootCodeHash) return false; // [MU-557]
        if (_addr(c.root, abi.encodeWithSignature("getSubregistry(string)", "eth")) != c.ethRegistry) return false; // [MU-537]
        return c.ethRegistry.codehash == c.ethRegistryCodeHash; // [MU-558]
    }

    // ------------------------------------------------------------------ the resolver verifier (port of LockCheck.verifyResolver)

    /// @notice VERIFIED iff the name's resolver (read from the UserRegistry the record names) has the recorded
    ///         runtime and serves the label's node with exactly the recorded (chain, contract, agentId, seedBlock).
    function verifyResolver(Name memory m) internal view returns (Verify memory v) {
        v.resolver = _addr(m.userRegistry, abi.encodeWithSignature("getResolver(string)", m.label));
        v.codeHash = v.resolver != address(0) && v.resolver.codehash == m.resolverCodeHash; // [MU-550]
        bytes32 node = keccak256(abi.encodePacked(parentNode(m.parentLabel), keccak256(bytes(m.label))));
        (bool ok, bytes memory ret) =
            v.resolver == address(0) ? (false, bytes("")) : v.resolver.staticcall(abi.encodeWithSignature("entry(bytes32)", node));
        if (ok && ret.length == 128) {
            (uint256 chain, address target, uint256 agentId, uint64 seedBlock) =
                abi.decode(ret, (uint256, address, uint256, uint64));
            bool cOk = chain == m.chain; // [MU-551]
            bool tOk = target == m.target; // [MU-552]
            bool aOk = agentId == m.agentId; // [MU-553]
            bool sOk = seedBlock == m.seedBlock; // [MU-554]
            v.entry = cOk && tOk && aOk && sOk;
        }
        v.verified = v.codeHash && v.entry;
        if (m.chain == block.chainid) {
            (bool okV, uint256 w) = _word(m.target, abi.encodeWithSignature("warrant(uint256)", m.agentId));
            if (okV && w >> 160 == 0) v.vault = address(uint160(w));
        }
    }

    /// @notice IWarrant.status(agentId) on the recorded contract, when it lives on this chain.
    function status(Name memory m) internal view returns (Status memory s) {
        if (m.chain != block.chainid || m.target.code.length == 0) return s;
        (bool ok, bytes memory ret) = m.target.staticcall(abi.encodeWithSignature("status(uint256)", m.agentId));
        if (!ok || ret.length != 96) return s;
        (uint256 st, uint256 rs, uint256 since) = abi.decode(ret, (uint256, uint256, uint256));
        if (st > type(uint8).max || rs > type(uint8).max || since > type(uint64).max) return s;
        (s.ok, s.status, s.reason, s.since) = (true, uint8(st), uint8(rs), uint64(since));
    }

    /// @notice namehash(`<parentLabel>.eth`).
    function parentNode(string memory parentLabel) internal pure returns (bytes32) {
        return keccak256(
            abi.encodePacked(keccak256(abi.encodePacked(bytes32(0), keccak256("eth"))), keccak256(bytes(parentLabel)))
        );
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
}

/// @notice The deployless entry: its creation code + abi.encode(Query) is the `eth_call` data; it returns
///         abi.encode(Result). Never deployed.
contract WarrantCheck {
    constructor(WarrantCheckLib.Query memory q) {
        bytes memory out = abi.encode(WarrantCheckLib.run(q));
        assembly {
            return(add(out, 32), mload(out))
        }
    }
}
