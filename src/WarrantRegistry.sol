// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {WarrantCore} from "./WarrantCore.sol";
import {IWarrant} from "./interfaces/IWarrant.sol";
import {IIdentityRegistry} from "./interfaces/IERC8004.sol";
import {Tier} from "touchstone/types/Tier.sol";
import {Obs} from "touchstone/types/Obs.sol";
import {PoolKey} from "@uniswap/v4-core/src/types/PoolKey.sol";

interface ITsVault {
    function HOOK() external view returns (address);
    function EXTENSION() external view returns (address);
    function TIER_HASH() external view returns (bytes32);
    function curator() external view returns (address);
    function extsload(bytes32 slot) external view returns (bytes32);
    function extsload(bytes32[] calldata slots) external view returns (bytes32[] memory);
}

interface ITsHook {
    function VAULT() external view returns (address);
    function obs() external view returns (Obs memory);
}

interface ITsExtension {
    function CONFIG_HASH() external view returns (bytes32);
}

interface ITsBundler {
    function OWNER() external view returns (address);
    function FACTORY() external view returns (address);
    function vault() external view returns (address);
}

interface ITsFactory {
    function POOL_MANAGER() external view returns (address);
    function VAULT_CODE_HASH() external view returns (bytes32);
}

/// @notice The Sepolia referee (spec §3, §4.2): binds an ERC-8004 agent to one Touchstone vault under a hashed policy
///         the owner filed as a Validation request, serves its status computed from the vault's measured conduct, and
///         lets anyone quarantine it on on-chain proof of a breach, which writes the single terminal Validation
///         response 0. No owner, no proxy, no setter: every parameter is an immutable or a constant.
contract WarrantRegistry is IWarrant {
    // ------------------------------------------------------------------ types

    /// @notice The owner's mandate (spec §3.3), plus the vault's tier (checked against the expected tier).
    struct Policy {
        uint32 maxBreaches;
        uint128 maxBondBurn;
        uint128 minBond;
        uint32 version;
        Tier tier;
    }

    struct Warrant {
        // slot 0
        address vault;
        uint64 bindBlock;
        uint32 synced; // the next closed epoch to add to `acc`
        // slot 1
        address hook;
        uint64 qBlock; // the QUARANTINE latch (0 = not latched)
        uint8 qReason;
        uint8 maxBreaches;
        // slot 2
        address owner; // ownerOf at bind
        uint64 voidBlock; // the VOID latch (0 = not latched)
        uint8 voidReason;
        // slot 3
        address wallet; // getAgentWallet at bind (== the bundler's OWNER)
        // slot 4
        uint128 maxBondBurn;
        uint128 minBond;
        // slot 5
        uint128 acc; // bond shares burned in closed epochs [EPOCH_FLOOR, synced)
        // slots 6, 7
        bytes32 requestHash;
        bytes32 policyHash;
    }

    // ------------------------------------------------------------------ constants

    bytes32 public constant POLICY_TYPEHASH = keccak256("warrantine-v1/sepolia-policy");
    uint256 public constant K = 40;
    uint256 public constant SEED_BOND = 1e24 - 1e15; // Touchstone S_SEED - DEAD, in shares
    uint256 public constant MAX_BOND_BURN = SEED_BOND * 5 / 100;
    uint8 internal constant MODE_EXITED = 2; // Touchstone Ladder.EXITED

    // isolation caps: >= 4x the LIVE Sepolia execution cost (spec §4.2 decision 5; script/ops/gas_caps.py,
    // audits/g1/gas-caps.json): a first validationResponse 368,016; getValidationStatus 21,963; Identity reads 8,506
    uint256 public constant G_ID = 43_000;
    uint256 public constant G_VAL = 99_000;
    uint256 public constant G_REC = 1_600_000;
    uint256 public constant G_POST = 40_000;

    // Touchstone vault storage (lib/touchstone/test/storage/TouchstoneVault.txt; asserted by the fork tests)
    uint256 internal constant SLOT_EPOCH = 8; // _epoch u32 at byte 5
    uint256 internal constant SLOT_BOND = 17; // _bank.bondShares u128 at byte 0
    uint256 internal constant SLOT_MODE = 19; // _bank.mode u8 at byte 4
    uint256 internal constant SLOT_RECORDS = 29; // mapping(uint32 => EpochRecord); bondBurned = low 128 of slot + 4

    // CuratorBundler runtime (the pinned build): its length and the 15 offsets of its OWNER immutable
    uint256 internal constant BUNDLER_LEN = 9189;
    bytes internal constant OWNER_OFFSETS =
        hex"0134_01ba_028e_0337_03ec_04dd_0dae_0e67_0f4f_172f_17a9_1826_186d_196d_1e32";

    // ------------------------------------------------------------------ immutables

    address public immutable FACTORY;
    address public immutable MANAGER;
    IIdentityRegistry public immutable IDENTITY;
    address public immutable VALIDATION;
    bytes32 public immutable VAULT_CODE_HASH;
    bytes32 public immutable BUNDLER_CODE_HASH;
    bytes32 public immutable EXPECTED_TIER_MASKED;
    address public immutable REF_POOL;
    uint256 public immutable EPOCH;
    uint256 public immutable GRID;
    uint32 public immutable EPOCH_FLOOR;
    uint24 public immutable FEE;
    int24 public immutable SPACING;

    // ------------------------------------------------------------------ state

    mapping(uint256 agentId => Warrant) internal _w;
    mapping(address vault => uint256 agentId) public agentOf; // 0 = never bound (agentIds bound here are never 0)
    mapping(address vault => bool) public quarantinedSubject;
    mapping(bytes32 requestHash => bool) public responded;

    // ------------------------------------------------------------------ events and errors

    event Bound(uint256 indexed agentId, address indexed vault, bytes32 policyHash, bytes32 requestHash);
    event Synced(uint256 indexed agentId, uint32 synced, uint128 acc);
    event Voided(uint256 indexed agentId, uint8 reason);
    event Quarantined(uint256 indexed agentId, address indexed vault, uint8 reason);
    event Recorded(uint256 indexed agentId, bytes32 requestHash, bytes32 responseHash);
    event RecordPending(uint256 indexed agentId, bytes32 requestHash);

    error BadDeploy();
    error AgentBound();
    error VaultBound();
    error BadPolicy();
    error BadTier();
    error BadVault();
    error BadBundler();
    error BadKey();
    error IdentityRead();
    error BadWallet();
    error BadRequest();
    error NotBound();
    error NotBreached();
    error NotOwner();

    constructor(
        address factory,
        address identity,
        address validation,
        Tier memory expected,
        uint256 refInitBlock,
        bytes32 bundlerCodeHash,
        uint24 fee,
        int24 spacing
    ) {
        // [MU-069] [MU-070] [MU-071]
        if (expected.REF_SQRT_PRICE != 0 || expected.EPOCH == 0 || expected.REF_POOL == address(0)) revert BadDeploy();
        FACTORY = factory;
        MANAGER = ITsFactory(factory).POOL_MANAGER();
        VAULT_CODE_HASH = ITsFactory(factory).VAULT_CODE_HASH();
        IDENTITY = IIdentityRegistry(identity);
        VALIDATION = validation;
        BUNDLER_CODE_HASH = bundlerCodeHash;
        EXPECTED_TIER_MASKED = keccak256(abi.encode(expected));
        REF_POOL = expected.REF_POOL;
        EPOCH = expected.EPOCH;
        GRID = expected.GRID;
        EPOCH_FLOOR = uint32(refInitBlock / expected.EPOCH);
        FEE = fee;
        SPACING = spacing;
    }

    // ------------------------------------------------------------------ bind

    /// @notice Binds `agentId` to `vault` under `p`. Sent by the agent's owner (ERC-8004 `ownerOf`, read live): it binds
    ///         only what was filed with the Validation registry for this agent (the request hash commits to this chain,
    ///         this contract, the agent, the vault, the policy and a salt), and only a vault whose provenance and
    ///         referee fields are ours.
    function bind(uint256 agentId, address vault, bytes32 sv, Policy calldata p, PoolKey calldata key, bytes32 salt)
        external
    {
        // [MU-001]
        if (_w[agentId].vault != address(0)) revert AgentBound();
        // [MU-002] [MU-061]
        if (agentOf[vault] != 0 || agentId == 0) revert VaultBound();
        // the mandate's bounds (spec §3.3) [MU-003] [MU-004] [MU-063] [MU-064]
        if (p.maxBreaches < 1 || p.maxBreaches > 2 || p.maxBondBurn == 0 || p.maxBondBurn > MAX_BOND_BURN)
            revert BadPolicy();
        // [MU-005]
        if (p.minBond == 0) revert BadPolicy();
        // provenance: the vault is the factory's, deployed by a CuratorBundler of the pinned code
        address bundler = ITsVault(vault).curator();
        // [MU-006]
        if (vault != _create2(bundler, sv)) revert BadVault();
        // [MU-007]
        if (_maskedCodeHash(bundler) != BUNDLER_CODE_HASH) revert BadBundler();
        if (ITsBundler(bundler).FACTORY() != FACTORY || ITsBundler(bundler).vault() != vault) revert BadBundler();
        // the referee's fields: the expected tier (all but REF_SQRT_PRICE), this vault's tier, the key
        Tier memory t = p.tier;
        // [MU-008]
        if (keccak256(abi.encode(t)) != ITsVault(vault).TIER_HASH()) revert BadTier();
        t.REF_SQRT_PRICE = 0;
        // [MU-009]
        if (keccak256(abi.encode(t)) != EXPECTED_TIER_MASKED) revert BadTier();
        address hook = ITsVault(vault).HOOK();
        if (address(key.hooks) != hook || ITsHook(hook).VAULT() != vault) revert BadKey();
        // [MU-010] [MU-062]
        // [MU-072]
        if (key.fee != FEE || key.tickSpacing != SPACING) revert BadKey();
        if (
            ITsExtension(ITsVault(vault).EXTENSION()).CONFIG_HASH()
                // [MU-011]
                != keccak256(abi.encode(MANAGER, FACTORY, hook, key, p.tier))
        ) revert BadKey();
        // identity: the agent's wallet is the bundler's owner (the only key that can act for the vault)
        (bool okO, address owner_) = _ownerOf(agentId);
        (bool okW, address wallet) = _walletOf(agentId);
        // [MU-012]
        // [MU-073] [MU-074]
        if (!okO || !okW) revert IdentityRead();
        // [MU-013]
        if (wallet != ITsBundler(bundler).OWNER() || wallet == address(0)) revert BadWallet();
        // the owner's filed request, unanswered, naming this contract [MU-016]
        bytes32 ph = keccak256(abi.encode(POLICY_TYPEHASH, p));
        bytes32 rh = WarrantCore.requestHash(VALIDATION, agentId, vault, ph, salt);
        (bool okR, address validator, uint256 rid) = WarrantCore.readUnanswered(VALIDATION, rh, G_VAL);
        // [MU-014] [MU-015]
        if (!okR || validator != address(this) || rid != agentId || responded[rh]) revert BadRequest();
        // only the agent's owner redeems a request: only the owner can withdraw one (by filing another, or by revoking
        // the operator that filed it), so a withdrawn request is never bound by an operator, by the agent wallet (the
        // curator the warrant measures) or by anyone else (review g1-code r6 c-M1, r7 c-M1) [MU-090] [MU-092]
        if (msg.sender != owner_) revert NotOwner();

        Warrant storage w = _w[agentId];
        // [MU-017]
        (w.vault, w.bindBlock, w.synced) = (vault, uint64(block.number), EPOCH_FLOOR);
        (w.hook, w.maxBreaches) = (hook, uint8(p.maxBreaches));
        (w.owner, w.wallet) = (owner_, wallet);
        (w.maxBondBurn, w.minBond) = (p.maxBondBurn, p.minBond);
        (w.requestHash, w.policyHash) = (rh, ph);
        agentOf[vault] = agentId;
        emit Bound(agentId, vault, ph, rh);
    }

    // ------------------------------------------------------------------ the accumulator

    /// @notice Open: adds up to `n` CLOSED epochs' bond burns, strictly in order (spec §4.2 `sync`). Closed means
    ///         before the vault's stored epoch; the open record is never added here.
    function sync(uint256 agentId, uint256 n) external {
        Warrant storage w = _w[agentId];
        // [MU-093]
        if (w.vault == address(0)) revert NotBound();
        uint32 e = w.synced;
        uint32 cur = _epochOf(w.vault);
        if (cur <= e || n == 0) return;
        // [MU-018]
        if (n > cur - e) n = cur - e;
        bytes32[] memory slots = new bytes32[](n);
        for (uint256 i; i < n; ++i) {
            slots[i] = _burnSlot(uint32(e + i));
        }
        bytes32[] memory v = ITsVault(w.vault).extsload(slots);
        uint256 add;
        for (uint256 i; i < n; ++i) {
            add += uint128(uint256(v[i]));
        }
        // [MU-019]
        uint128 acc = uint128(w.acc + add);
        (w.acc, w.synced) = (acc, uint32(e + n));
        emit Synced(agentId, uint32(e + n), acc);
    }

    // ------------------------------------------------------------------ latches

    /// @notice Open: latches VOID if the agent NFT's owner or the agent wallet differs from bind. A failed read latches
    ///         nothing (spec §3.1 isolation).
    function latchVoid(uint256 agentId) public {
        Warrant storage w = _w[agentId];
        // [MU-094]
        if (w.vault == address(0)) revert NotBound();
        // [MU-068]
        if (w.voidBlock != 0) return;
        uint8 r = _voidReason(agentId, w);
        // [MU-020]
        if (r != 0) {
            (w.voidBlock, w.voidReason) = (uint64(block.number), r);
            emit Voided(agentId, r);
        }
    }

    /// @inheritdoc IWarrant
    function quarantine(uint256 agentId) external {
        latchVoid(agentId); // reverts NotBound for an unbound agent
        Warrant storage w = _w[agentId];
        // [MU-026]
        // [MU-099]
        if (w.qBlock == 0) {
            // only on proof: (a) latched breaches, or (c) a lower bound of the bond burned
            uint8 r;
            // post-VOID conduct counts: no voidAt snapshot of the predicate (rule r5-m4) [MU-059]
            // [MU-024]
            if (ITsHook(w.hook).obs().breachSeq >= w.maxBreaches) r = WarrantCore.R_BREACHES;
            // [MU-025]
            else if (_lowerBound(w) >= w.maxBondBurn) r = WarrantCore.R_BOND_BURN;
            // a retire is not a breach: no mode-based predicate (spec §9.4) [MU-050]
            else revert NotBreached();
            (w.qBlock, w.qReason) = (uint64(block.number), r);
            quarantinedSubject[w.vault] = true;
            emit Quarantined(agentId, w.vault, r);
        }
        bytes32 rh = w.requestHash;
        // idempotent on the record, not on the latch: a pending record is retried, a written one never again [MU-027]
        if (responded[rh]) return;
        // [MU-089]
        bytes32 resp = keccak256(abi.encode(agentId, w.vault, w.qReason, w.qBlock));
        // [MU-106]
        responded[rh] = true; // set first: a re-entrant call sees it and writes nothing
        // [MU-095]
        if (WarrantCore.writeZero(VALIDATION, rh, resp, G_REC, G_POST)) {
            emit Recorded(agentId, rh, resp);
        } else {
            // [MU-028]
            responded[rh] = false;
            emit RecordPending(agentId, rh);
        }
    }

    // ------------------------------------------------------------------ views

    /// @inheritdoc IWarrant
    function status(uint256 agentId) external view returns (WarrantCore.Status, uint8, uint64) {
        Warrant storage w = _w[agentId];
        // [MU-096]
        if (w.vault == address(0)) return (WarrantCore.Status.UNBOUND, WarrantCore.R_NONE, 0);
        // [MU-030]
        if (w.qBlock != 0) return (WarrantCore.Status.QUARANTINED, w.qReason, w.qBlock);
        // [MU-088]
        uint64 since = w.bindBlock;
        Obs memory o = ITsHook(w.hook).obs();
        // a predicate that holds shows QUARANTINED before anyone latches it (spec §4.2 decision 4) [MU-031]
        if (o.breachSeq >= w.maxBreaches) return (WarrantCore.Status.QUARANTINED, WarrantCore.R_UNLATCHED_BREACHES, since);
        // [MU-032]
        if (_lowerBound(w) >= w.maxBondBurn) {
            return (WarrantCore.Status.QUARANTINED, WarrantCore.R_UNLATCHED_BOND_BURN, since);
        }
        // [MU-033]
        if (w.voidBlock != 0) return (WarrantCore.Status.VOID, w.voidReason, w.voidBlock);
        uint8 vr = _voidReason(agentId, w);
        // [MU-034]
        if (vr != 0) return (WarrantCore.Status.VOID, vr, since);
        // [MU-035]
        if (!o.refFresh) return (WarrantCore.Status.STALE, WarrantCore.R_STALE_REF, since);
        // [MU-036]
        if (_lag(w) > K) return (WarrantCore.Status.STALE, WarrantCore.R_STALE_LAG, since);
        // [MU-037] [MU-051]
        if (_mode(w.vault) == MODE_EXITED) return (WarrantCore.Status.LAPSED, WarrantCore.R_RETIRED, since);
        // [MU-038]
        if (_bond(w.vault) < w.minBond) return (WarrantCore.Status.LAPSED, WarrantCore.R_BOND, since);
        (bool okO,) = _ownerOf(agentId);
        (bool okW,) = _walletOf(agentId);
        // [MU-039]
        // [MU-067] [MU-076]
        if (!okO || !okW) return (WarrantCore.Status.STALE, WarrantCore.R_IDENTITY_UNKNOWN, since);
        return (WarrantCore.Status.ACTIVE, WarrantCore.R_NONE, since);
    }

    /// @inheritdoc IWarrant
    function policy(uint256 agentId) external view returns (bytes32) {
        return _w[agentId].policyHash;
    }

    /// @notice The stored warrant (for the resolver and the page).
    function warrant(uint256 agentId) external view returns (Warrant memory) {
        return _w[agentId];
    }

    /// @notice The bond burned as far as can be proven now: the synced sum, the first min(lag, K) unsynced closed
    ///         epochs, and the open record. Every term is >= 0, so this never exceeds the true sum.
    function bondBurnedLowerBound(uint256 agentId) external view returns (uint256 lb, uint256 lag) {
        Warrant storage w = _w[agentId];
        // [MU-097]
        if (w.vault == address(0)) return (0, 0);
        return (_lowerBound(w), _lag(w));
    }

    // ------------------------------------------------------------------ internals

    function _lag(Warrant storage w) internal view returns (uint256) {
        uint32 cur = _epochOf(w.vault);
        // [MU-104]
        return cur > w.synced ? cur - w.synced : 0;
    }

    function _lowerBound(Warrant storage w) internal view returns (uint256) {
        uint32 e = w.synced;
        uint32 cur = _epochOf(w.vault);
        // [MU-105]
        uint256 n = cur > e ? cur - e : 0;
        // the window is the OLDEST min(lag, K) unsynced closed epochs (decision 4, 9) [MU-049]
        // [MU-100]
        if (n > K) n = K;
        bytes32[] memory slots = new bytes32[](n + 1);
        for (uint256 i; i < n; ++i) {
            slots[i] = _burnSlot(uint32(e + i));
        }
        // [MU-040]
        slots[n] = _burnSlot(cur); // the open record
        bytes32[] memory v = ITsVault(w.vault).extsload(slots);
        uint256 sum = w.acc;
        for (uint256 i; i <= n; ++i) {
            sum += uint128(uint256(v[i]));
        }
        return sum;
    }

    function _burnSlot(uint32 e) internal pure returns (bytes32) {
        return bytes32(uint256(keccak256(abi.encode(uint256(e), SLOT_RECORDS))) + 4);
    }

    function _epochOf(address vault) internal view returns (uint32) {
        return uint32(uint256(ITsVault(vault).extsload(bytes32(SLOT_EPOCH))) >> 40);
    }

    function _bond(address vault) internal view returns (uint256) {
        return uint128(uint256(ITsVault(vault).extsload(bytes32(SLOT_BOND))));
    }

    function _mode(address vault) internal view returns (uint8) {
        return uint8(uint256(ITsVault(vault).extsload(bytes32(SLOT_MODE))) >> 32);
    }

    function _voidReason(uint256 agentId, Warrant storage w) internal view returns (uint8) {
        (bool okO, address o) = _ownerOf(agentId);
        // [MU-021]
        // [MU-066] [MU-077]
        if (okO && o != w.owner) return WarrantCore.R_VOID_OWNER;
        (bool okW, address a) = _walletOf(agentId);
        // [MU-022] [MU-023]
        // [MU-078]
        if (okW && a != w.wallet) return WarrantCore.R_VOID_WALLET;
        return 0;
    }

    function _ownerOf(uint256 agentId) internal view returns (bool, address) {
        return WarrantCore.readAddress(address(IDENTITY), abi.encodeCall(IIdentityRegistry.ownerOf, (agentId)), G_ID);
    }

    function _walletOf(uint256 agentId) internal view returns (bool, address) {
        return WarrantCore.readAddress(
            address(IDENTITY), abi.encodeCall(IIdentityRegistry.getAgentWallet, (agentId)), G_ID
        );
    }

    /// @notice The vault's address from the factory, the deployer (Touchstone binds salts to the caller) and `sv`.
    function _create2(address deployer, bytes32 sv) internal view returns (address) {
        bytes32 bound = keccak256(abi.encode(deployer, sv));
        return address(uint160(uint256(keccak256(abi.encodePacked(bytes1(0xff), FACTORY, bound, VAULT_CODE_HASH)))));
    }

    /// @notice keccak256 of the bundler's runtime with its 15 OWNER words zeroed; 0 if the length differs, or if the 15
    ///         words are not all equal (a hand-built runtime whose OWNER() getter and onlyOwner check name different
    ///         keys must not pass: review g1-code r6 c-M2).
    function _maskedCodeHash(address bundler) internal view returns (bytes32 h) {
        // [MU-098]
        if (bundler.code.length != BUNDLER_LEN) return bytes32(0);
        bytes memory c = new bytes(BUNDLER_LEN);
        bytes memory offs = OWNER_OFFSETS;
        bool same = true;
        assembly ("memory-safe") {
            let base := add(c, 0x20)
            extcodecopy(bundler, base, 0, BUNDLER_LEN)
            let first := mload(add(base, shr(240, mload(add(offs, 0x20)))))
            for { let i := 0 } lt(i, 15) { i := add(i, 1) } {
                let at := add(base, shr(240, mload(add(add(offs, 0x20), mul(i, 2)))))
                // [MU-101]
                if iszero(eq(mload(at), first)) { same := 0 }
                mstore(at, 0)
            }
            h := keccak256(base, BUNDLER_LEN)
        }
        // [MU-091]
        if (!same) return bytes32(0);
    }
}
