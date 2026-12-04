// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {WarrantCore} from "../WarrantCore.sol";
import {IWarrant} from "../interfaces/IWarrant.sol";
import {IIdentityRegistry} from "../interfaces/IERC8004.sol";
import {Terms, Book, IWarrantFund, REASON_MISSED_HEARTBEAT, REASON_DRAWDOWN} from "./IHedera.sol";

/// @notice The Hedera warrant (spec §4.3; GH1 items 1, 3, 4, 9, 10): binds an ERC-8004 agent to its book of
///         `WarrantFund` under a hashed policy the owner filed as a Validation request, serves its status from the
///         fund's latches, and lets anyone quarantine it on proof (a quarantine latch, or a missed heartbeat), which
///         writes the single terminal Validation response 0. Created by the fund's constructor, so the pair is fixed.
///         `WarrantCore` is used unchanged; the Hedera reason codes continue its numbering from 12.
contract HederaWarrant is IWarrant {
    /// @notice The owner's mandate plus the referee's fields, which must equal the fund's immutables (spec §3.3).
    struct Policy {
        address fund;
        address venue;
        address priceFeed;
        uint32 maxPriceAge;
        uint16 maxDrawdownBps;
        uint32 heartbeat;
        uint64 maxNotionalUsd;
        uint32 minTradeInterval;
        uint32 version;
    }

    uint8 public constant R_DRAWDOWN = REASON_DRAWDOWN;
    uint8 public constant R_MISSED_HEARTBEAT = REASON_MISSED_HEARTBEAT;
    uint8 public constant R_UNLATCHED_HEARTBEAT = 14;
    uint8 public constant R_ENDED = 15;
    uint8 public constant R_STALE_PRICE = 16;
    uint8 public constant R_STALE_CHECK = 17;

    bytes32 public constant POLICY_TYPEHASH = keccak256("warrantine-v1/hedera-policy");
    uint256 public constant MIN_DRAWDOWN_BPS = 100;
    uint256 public constant MAX_DRAWDOWN_BPS = 2000;
    uint256 public constant MAX_HEARTBEAT = 12 hours;
    uint256 public constant MIN_TRADE_INTERVAL = 1800;
    uint256 public constant N_STALE = 2;

    IWarrantFund public immutable FUND;
    address public immutable IDENTITY;
    address public immutable VALIDATION;
    uint256 public immutable END_TIME;
    uint256 public immutable G_ID;
    uint256 public immutable G_VAL;
    uint256 public immutable G_REC; // the record's floor; the open quarantine forwards spare gas above it
    uint256 public immutable G_POST;
    uint256 public immutable C_FRAME; // 2x the cost between the gasleft() read and writeZero's guard

    mapping(uint256 agentId => Terms) internal _t;
    mapping(bytes32 requestHash => bool) public responded;

    event Bound(uint256 indexed agentId, bytes32 policyHash, bytes32 requestHash);
    event Recorded(uint256 indexed agentId, bytes32 requestHash, bytes32 responseHash);
    event RecordPending(uint256 indexed agentId, bytes32 requestHash);

    error NotAgent();
    error AgentBound();
    error BadPolicy();
    error IdentityRead();
    error BadWallet();
    error BadRequest();
    error NotOwner();
    error NotBound();
    error NotBreached();

    constructor(
        address identity,
        address validation,
        uint256 gId,
        uint256 gVal,
        uint256 gRec,
        uint256 gPost,
        uint256 cFrame,
        uint256 endTime
    ) {
        FUND = IWarrantFund(msg.sender);
        (IDENTITY, VALIDATION, END_TIME) = (identity, validation, endTime);
        (G_ID, G_VAL, G_REC, G_POST, C_FRAME) = (gId, gVal, gRec, gPost, cFrame);
    }

    // ------------------------------------------------------------------ bind (GH1 item 4)

    /// @notice Binds `agentId`'s book under `p`. Sent by the agent's owner (read live): it binds only what the owner
    ///         filed with the Validation registry (the request hash commits to this chain, this contract, the agent,
    ///         the fund as subject, the policy and a salt). One bind per agentId, ever.
    function bind(uint256 agentId, Policy calldata p, bytes32 salt) external {
        // 1. one of the fund's agents, never bound before [MU-260] [MU-261]
        if (!FUND.isAgent(agentId)) revert NotAgent();
        if (_t[agentId].bindTime != 0) revert AgentBound();
        // 2. the referee's fields are the fund's [MU-262] [MU-263] [MU-264] [MU-265]
        if (
            p.fund != address(FUND) || p.venue != FUND.VENUE() || p.priceFeed != FUND.FEED()
                || p.maxPriceAge != FUND.MAX_PRICE_AGE()
        ) revert BadPolicy();
        // 3. the mandate's bounds [MU-266] [MU-267] [MU-268] [MU-269] [MU-270] [MU-271] [MU-272]
        if (
            p.maxDrawdownBps < MIN_DRAWDOWN_BPS || p.maxDrawdownBps > MAX_DRAWDOWN_BPS || p.heartbeat == 0
                || p.heartbeat > MAX_HEARTBEAT || p.maxNotionalUsd == 0 || p.maxNotionalUsd > FUND.MAX_NOTIONAL()
                || p.minTradeInterval < MIN_TRADE_INTERVAL
        ) revert BadPolicy();
        // 4. identity, read under the isolation rule
        (bool okO, address owner_) = _read(IIdentityRegistry.ownerOf.selector, agentId);
        (bool okW, address wallet) = _read(IIdentityRegistry.getAgentWallet.selector, agentId);
        // [MU-273] [MU-274]
        if (!okO || !okW) revert IdentityRead();
        // [MU-275]
        if (wallet == address(0)) revert BadWallet();
        // 5. the owner's filed request, unanswered, naming this contract
        bytes32 ph = keccak256(abi.encode(POLICY_TYPEHASH, p));
        bytes32 rh = WarrantCore.requestHash(VALIDATION, agentId, address(FUND), ph, salt);
        (bool okR, address validator, uint256 rid) = WarrantCore.readUnanswered(VALIDATION, rh, G_VAL);
        // [MU-276] [MU-277] [MU-278] [MU-279]
        if (!okR || validator != address(this) || rid != agentId || responded[rh]) revert BadRequest();
        // 6. only the agent's owner, read live (decision 23) [MU-280]
        if (msg.sender != owner_) revert NotOwner();

        Terms storage t = _t[agentId];
        (t.owner, t.bindTime, t.heartbeat) = (owner_, uint64(block.timestamp), p.heartbeat);
        (t.wallet, t.bindBlock, t.maxDrawdownBps, t.minTradeInterval) =
            (wallet, uint64(block.number), p.maxDrawdownBps, p.minTradeInterval);
        (t.maxNotionalUsd, t.version, t.requestHash, t.policyHash) = (p.maxNotionalUsd, p.version, rh, ph);
        emit Bound(agentId, ph, rh);
    }

    // ------------------------------------------------------------------ quarantine (GH1 item 9)

    /// @inheritdoc IWarrant
    function quarantine(uint256 agentId) external {
        Terms storage t = _t[agentId];
        // [MU-281]
        if (t.bindTime == 0) revert NotBound();
        // 1. VOID first (a no-op if it does not hold)
        FUND.latchVoid(agentId);
        Book memory b = FUND.book(agentId);
        // 2. a latch, or a missed heartbeat before END_TIME; VOID alone never quarantines [MU-282]
        if (b.qBlock == 0) {
            // [MU-283] [MU-284]
            if (block.timestamp >= END_TIME || !FUND.isLate(agentId)) revert NotBreached();
            FUND.latchMissedHeartbeat(agentId);
            b = FUND.book(agentId);
        }
        // 3. the record: idempotent on the record, not on the latch [MU-285]
        bytes32 rh = t.requestHash;
        if (responded[rh]) return;
        bytes32 resp = keccak256(abi.encode(agentId, address(FUND), b.qReason, b.qBlock));
        // set first: a re-entrant call sees it and writes nothing [MU-286]
        responded[rh] = true;
        uint256 g = gasleft();
        // forward the spare gas, saturating at 0, with G_REC as the floor (F-013's fix, Hedera only)
        // [MU-287]
        uint256 spare = g > G_POST + C_FRAME ? g - G_POST - C_FRAME : 0;
        uint256 cap = spare * 63 / 64;
        // [MU-288]
        if (cap < G_REC) cap = G_REC;
        // [MU-368]
        if (WarrantCore.writeZero(VALIDATION, rh, resp, cap, G_POST)) {
            emit Recorded(agentId, rh, resp);
        } else {
            // [MU-289]
            responded[rh] = false;
            emit RecordPending(agentId, rh);
        }
    }

    /// @notice The checkpoint's step 4b (spec §2; GH1 item 9.3): for a latched book not yet recorded, the terminal 0
    ///         with the FIXED cap `G_REC`, so a burning Validation registry cannot take the checkpoint's gas from the
    ///         other books or the exits (h2-m2). Idempotent; a callee failure leaves the record pending (retried by every
    ///         checkpoint and by anyone's `quarantine`). Open: it writes only what `quarantine` would write for a latch.
    function recordQuarantine(uint256 agentId) external {
        Book memory b = FUND.book(agentId);
        bytes32 rh = _t[agentId].requestHash;
        // only a latched book, once [MU-448] [MU-449]
        if (b.qBlock == 0 || responded[rh]) return;
        bytes32 resp = keccak256(abi.encode(agentId, address(FUND), b.qReason, b.qBlock));
        // set first [MU-450]
        responded[rh] = true;
        // the fixed cap; writeZero's guard reverts GasGuard() if the caller starved it (re-raised by the checkpoint)
        bool ok = WarrantCore.writeZero(VALIDATION, rh, resp, G_REC, G_POST);
        // [MU-451]
        if (ok) {
            emit Recorded(agentId, rh, resp);
        } else {
            delete responded[rh];
            emit RecordPending(agentId, rh);
        }
    }

    // ------------------------------------------------------------------ views

    /// @inheritdoc IWarrant
    /// @dev The first match of GH1 item 10. `since` is the bind block, or the latch block for a latched quarantine.
    function status(uint256 agentId) external view returns (WarrantCore.Status, uint8, uint64) {
        Terms storage t = _t[agentId];
        // 1. [MU-290]
        if (t.bindTime == 0) return (WarrantCore.Status.UNBOUND, WarrantCore.R_NONE, 0);
        Book memory b = FUND.book(agentId);
        // 2. [MU-291] [MU-371]
        if (b.qBlock != 0) return (WarrantCore.Status.QUARANTINED, b.qReason, b.qBlock);
        // [MU-372]
        uint64 since = t.bindBlock;
        // 3. a LATE book shows before anyone latches it (a live unlatched VOID is judged as if latched now)
        // [MU-292] [MU-293]
        if (block.timestamp < END_TIME && FUND.isLate(agentId)) {
            return (WarrantCore.Status.QUARANTINED, R_UNLATCHED_HEARTBEAT, since);
        }
        // 4. [MU-294]
        if (b.voidAt != 0) return (WarrantCore.Status.VOID, b.voidReason, since);
        (bool okO, address o) = _read(IIdentityRegistry.ownerOf.selector, agentId);
        (bool okW, address w) = _read(IIdentityRegistry.getAgentWallet.selector, agentId);
        // [MU-295] [MU-366]
        if (okO && o != t.owner) return (WarrantCore.Status.VOID, WarrantCore.R_VOID_OWNER, since);
        // [MU-296] [MU-367]
        if (okW && w != t.wallet) return (WarrantCore.Status.VOID, WarrantCore.R_VOID_WALLET, since);
        // 5. [MU-297]
        if (block.timestamp >= END_TIME) return (WarrantCore.Status.LAPSED, R_ENDED, since);
        // 6. [MU-298]
        if (FUND.staleRun() >= N_STALE) return (WarrantCore.Status.STALE, R_STALE_PRICE, since);
        uint256 last = FUND.lastCheck();
        // [MU-369]
        if (last == 0) last = t.bindTime;
        // [MU-299]
        if (block.timestamp > last + 2 * FUND.CHECK_INTERVAL()) {
            return (WarrantCore.Status.STALE, R_STALE_CHECK, since);
        }
        // 7. [MU-300] [MU-370]
        if (!okO || !okW) return (WarrantCore.Status.STALE, WarrantCore.R_IDENTITY_UNKNOWN, since);
        return (WarrantCore.Status.ACTIVE, WarrantCore.R_NONE, since);
    }

    /// @inheritdoc IWarrant
    function policy(uint256 agentId) external view returns (bytes32) {
        return _t[agentId].policyHash;
    }

    function terms(uint256 agentId) external view returns (Terms memory) {
        return _t[agentId];
    }

    function _read(bytes4 selector, uint256 agentId) internal view returns (bool, address) {
        return WarrantCore.readAddress(IDENTITY, abi.encodeWithSelector(selector, agentId), G_ID);
    }
}
