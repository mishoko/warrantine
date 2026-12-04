// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {CommonBase} from "forge-std/Base.sol";
import {StdUtils} from "forge-std/StdUtils.sol";
import {Vm} from "forge-std/Vm.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {IIdentityRegistry} from "../../../src/interfaces/IERC8004.sol";
import {WarrantCore} from "../../../src/WarrantCore.sol";
import {HederaWarrant} from "../../../src/hedera/HederaWarrant.sol";
import {OracleSwap} from "../../../src/hedera/OracleSwap.sol";
import {Book} from "../../../src/hedera/IHedera.sol";
import {WarrantFund} from "../../../src/hedera/WarrantFund.sol";
import {WarrantFundHarness} from "../WarrantFundHarness.sol";

interface IFeedH {
    function latestRoundData() external view returns (uint80, int256, uint256, uint256, uint80);
}

/// @notice Drives the GH1 Hedera surface (spec §4.3 GH1 items 5-9, 13, 14) in any order on the 296 fork: the curators'
///         trades and heartbeats, time (across END_TIME), the open latches and quarantine by an outsider, wallet resets
///         and NFT transfers, the depositor's deposit and exit, and the harness's share moves. Every step the real
///         contracts refuse is skipped (try/catch); the handler never reverts on a refusal, so every rule it checks
///         is recorded in a ghost and asserted by the invariants (fail_on_revert = false would swallow a revert).
contract HederaHandler is CommonBase, StdUtils {
    uint8 internal constant BUY = 0;
    uint8 internal constant SELL = 1;
    uint256 internal constant MAX_NOTIONAL = 5e6;
    bytes32 internal constant RECORDED = keccak256("Recorded(uint256,bytes32,bytes32)");
    bytes32 internal constant ALLOCATED = keccak256("Allocated(uint256,uint256,uint256,uint256)");
    uint256 internal constant CAP = 10e6;

    WarrantFundHarness public fund;
    HederaWarrant public hw;
    OracleSwap public venue;
    IERC20 public tusd;
    IIdentityRegistry public identity;
    address public feed;
    address public ops;
    address public allocator;
    address public outsider;
    address public stranger;
    uint256 public end;
    uint256[3] public ids;
    address[3] public curators;
    bytes32[3] public rhs;

    // the price the mock serves once a move or refresh happened (0 = the real feed is served)
    int256 public mockAnswer;
    uint80 public mockRound;

    // ------------------------------------------------------------------ ghosts: I-MONO
    WarrantCore.Status[3] public lastS;
    uint8[3] public lastR;
    uint64[3] public firstQBlock;
    uint8[3] public firstQReason;
    uint64[3] public firstVoidAt;
    uint8[3] public firstVoidReason;
    uint256 public monoViolations;
    string public firstMonoViolation;
    uint256 public statusReverts;

    // ------------------------------------------------------------------ ghosts: I-EXIT, I-WRITE
    uint256 public exitReverts;
    uint256[3] public recordedEvents;
    uint256[3] public respondedFlips;
    uint256 public recordWithoutLatch;
    uint256 public withdrawReverts; // withdrawExit by OPS reverted
    uint256 public withdrawShort; // OPS received less than the bucket

    // ------------------------------------------------------------------ ghosts: I-PEAK, I-ALLOC (GF)
    uint256[3] public lastPeak;
    bool internal inCheckpoint;
    bool internal checkpointFresh;
    uint256 public peakViolations;
    string public firstPeakViolation;
    uint256 public allocViolations;
    string public firstAllocViolation;

    // ------------------------------------------------------------------ ghosts: coverage
    uint256 public calls;
    uint256 public buys;
    uint256 public sells;
    uint256 public realFeedTrades;
    uint256 public tradeLatches; // a trade that latched MISSED_HEARTBEAT and returned
    uint256 public heartbeats;
    uint256 public heartbeatLatches;
    uint256 public voidLatches;
    uint256 public missedLatches; // latchMissedHeartbeat succeeded
    uint256 public quarantines; // HederaWarrant.quarantine succeeded
    uint256 public records;
    uint256 public endActions; // actions run at or after END_TIME
    uint256 public endTransitions; // QUARANTINED/R_UNLATCHED_HEARTBEAT -> LAPSED/ENDED or VOID, observed
    uint256 public walletResets;
    uint256 public nftTransfers;
    uint256 public deposits;
    uint256 public exits;
    uint256 public checkpoints;
    uint256 public freshCheckpoints;
    uint256 public allocations;
    uint256 public peakRaises;
    uint256 public drawdownLatches;
    uint256 public withdrawals;
    uint256 public weightSets;
    uint256 public priceMoves;
    uint256 public latchedBooks; // books with a quarantine latch at the end of the run, by any path

    constructor(
        WarrantFundHarness f,
        address feed_,
        address ops_,
        address allocator_,
        uint256[3] memory ids_,
        address[3] memory cur,
        bytes32[3] memory rhs_
    ) {
        (fund, hw, venue, tusd) = (f, f.WARRANT(), OracleSwap(payable(f.VENUE())), IERC20(f.TUSD()));
        identity = IIdentityRegistry(hw.IDENTITY());
        (feed, ops, end, ids, curators, rhs) = (feed_, ops_, f.END_TIME(), ids_, cur, rhs_);
        allocator = allocator_;
        outsider = address(uint160(uint256(keccak256("inv outsider"))));
        stranger = address(uint160(uint256(keccak256("inv stranger"))));
        for (uint256 i; i < 3; ++i) {
            (lastS[i], lastR[i],) = hw.status(ids[i]);
            lastPeak[i] = f.mark(ids_[i]).peak;
        }
    }

    // ================================================================== actions

    /// The book's own curator trades; `refresh` re-serves the feed (mock) at now with a bounded move first.
    function trade(uint8 which, bool sell, uint256 amt, int16 moveBps, bool refresh, uint16 dtMin) external {
        uint256 i = _pre(which, dtMin);
        // a stale feed still reverts the trade on 1 in 4 calls (the stale path); otherwise a fresh price is served
        (,,, uint256 upd,) = IFeedH(feed).latestRoundData();
        if (refresh || (upd + fund.MAX_PRICE_AGE() < vm.getBlockTimestamp() && amt % 4 != 0)) _mockPrice(moveBps);
        Book memory b = fund.book(ids[i]);
        uint256 amountIn;
        if (sell) {
            (bool ok, uint256 price) = _price();
            uint256 cap = b.hbar;
            if (ok && price > 0 && MAX_NOTIONAL * 1e10 / price < cap) cap = MAX_NOTIONAL * 1e10 / price;
            if (cap == 0) return _post();
            amountIn = _bound(amt, 1, cap);
        } else {
            uint256 cap = b.tusd < MAX_NOTIONAL ? b.tusd : MAX_NOTIONAL;
            if (cap == 0) return _post();
            amountIn = _bound(amt, 1, cap);
        }
        uint64 q0 = b.qBlock;
        vm.prank(curators[i]);
        try fund.trade(ids[i], sell ? SELL : BUY, amountIn, 0) returns (uint256 out) {
            if (out == 0 && q0 == 0 && fund.book(ids[i]).qBlock != 0) {
                ++tradeLatches;
            } else if (out > 0) {
                sell ? ++sells : ++buys;
                if (mockAnswer == 0) ++realFeedTrades;
            }
        } catch {}
        _post();
    }

    function heartbeat(uint8 which, uint16 dtMin) external {
        uint256 i = _pre(which, dtMin);
        uint64 q0 = fund.book(ids[i]).qBlock;
        vm.prank(curators[i]);
        try fund.heartbeat(ids[i]) {
            if (q0 == 0 && fund.book(ids[i]).qBlock != 0) ++heartbeatLatches;
            else ++heartbeats;
        } catch {}
        _post();
    }

    /// Time, up to 30 h at once, so runs cross HEARTBEAT, MAX_PRICE_AGE and END_TIME.
    function warp(uint32 dt) external {
        _tick(_bound(dt, 0, 30 hours));
        _post();
    }

    function latchVoid(uint8 which, uint16 dtMin) external {
        uint256 i = _pre(which, dtMin);
        uint64 v0 = fund.book(ids[i]).voidAt;
        vm.prank(outsider);
        try fund.latchVoid(ids[i]) {
            if (v0 == 0 && fund.book(ids[i]).voidAt != 0) ++voidLatches;
        } catch {}
        _post();
    }

    function latchMissedHeartbeat(uint8 which, uint16 dtMin) external {
        uint256 i = _pre(which, dtMin);
        vm.prank(outsider);
        try fund.latchMissedHeartbeat(ids[i]) {
            ++missedLatches;
        } catch {}
        _post();
    }

    function quarantine(uint8 which, uint16 dtMin) external {
        uint256 i = _pre(which, dtMin);
        bool r0 = hw.responded(rhs[i]);
        vm.recordLogs();
        vm.prank(outsider);
        try hw.quarantine(ids[i]) {
            ++quarantines;
        } catch {}
        _records(vm.getRecordedLogs());
        if (!r0 && hw.responded(rhs[i])) {
            ++respondedFlips[i];
            if (fund.book(ids[i]).qBlock == 0) ++recordWithoutLatch;
        }
        _post();
    }

    function _records(Vm.Log[] memory logs) internal {
        for (uint256 k; k < logs.length; ++k) {
            if (logs[k].emitter == address(hw) && logs[k].topics[0] == RECORDED) {
                ++recordedEvents[_idx(uint256(logs[k].topics[1]))];
                ++records;
            }
        }
    }

    /// A wallet reset by the curator (the agent's owner in our fleet): VOID from then on (A4).
    function resetWallet(uint8 which, uint16 dtMin) external {
        uint256 i = _pre(which, dtMin);
        // rare (1 in 4), so books live long enough to trade and go late before they freeze
        if (dtMin % 4 != 0) return _post();
        vm.prank(curators[i]);
        try identity.unsetAgentWallet(ids[i]) {
            ++walletResets;
        } catch {}
        _post();
    }

    /// An NFT transfer away from the bound owner: VOID from then on (A9).
    function transferNft(uint8 which, uint16 dtMin) external {
        uint256 i = _pre(which, dtMin);
        // rare (1 in 4), so books live long enough to trade and go late before they freeze
        if (dtMin % 4 != 0) return _post();
        vm.prank(curators[i]);
        try identity.transferFrom(curators[i], stranger, ids[i]) {
            ++nftTransfers;
        } catch {}
        _post();
    }

    function deposit(uint256 amt, uint16 dtMin) external {
        _pre(0, dtMin);
        amt = _bound(amt, 1, 50e6);
        vm.startPrank(ops);
        tusd.approve(address(fund), amt);
        try fund.deposit(amt) {
            ++deposits;
        } catch {}
        vm.stopPrank();
        _post();
    }

    /// I-EXIT: a well-formed exit by OPS never reverts, in whatever state the books are.
    function requestExit(uint256 wad, uint16 dtMin) external {
        _pre(0, dtMin);
        wad = _bound(wad, 1, 1e18);
        vm.prank(ops);
        try fund.requestExit(wad) {
            ++exits;
        } catch {
            ++exitReverts;
        }
        _post();
    }

    /// A price move served by a mock of the same feed (bounded to +/-20%, fresh at now).
    function movePrice(int16 moveBps, uint16 dtMin) external {
        _pre(0, dtMin);
        _mockPrice(moveBps);
        _post();
    }

    // ------------------------------------------------------------------ the real checkpoint (GF)

    /// The allocator's weights (refused for a non-ACTIVE agent; the handler never reverts on a refusal).
    function setWeights(uint16 a, uint16 b, uint16 dtMin) external {
        _pre(0, dtMin);
        uint16[] memory w = new uint16[](3);
        w[0] = uint16(_bound(a, 0, 10_000));
        w[1] = uint16(_bound(b, 0, 10_000 - w[0]));
        w[2] = uint16(10_000 - w[0] - w[1]);
        // weight only the books that read ACTIVE now, so some vectors pass
        for (uint256 k; k < 3; ++k) {
            (WarrantCore.Status s,,) = hw.status(ids[k]);
            if (s != WarrantCore.Status.ACTIVE && (a + k) % 2 == 0) w[k] = 0;
        }
        vm.prank(allocator);
        try fund.setWeights(w) {
            ++weightSets;
        } catch {}
        _post();
    }

    /// Anyone's checkpoint, at a fresh moved price, the current feed, or a stale one.
    function checkpoint(int16 moveBps, uint8 priceMode, uint16 dtMin) external {
        _pre(0, dtMin);
        if (priceMode % 4 == 0) _mockPrice(moveBps);
        else if (priceMode % 4 == 1) _mockStale();
        bool[3] memory r0;
        for (uint256 k; k < 3; ++k) {
            r0[k] = hw.responded(rhs[k]);
        }
        vm.recordLogs();
        inCheckpoint = true;
        vm.prank(outsider);
        try fund.checkpoint() {
            ++checkpoints;
            checkpointFresh = fund.staleRun() == 0;
            if (checkpointFresh) ++freshCheckpoints;
        } catch {
            checkpointFresh = false;
        }
        Vm.Log[] memory logs = vm.getRecordedLogs();
        _records(logs);
        for (uint256 k; k < 3; ++k) {
            if (!r0[k] && hw.responded(rhs[k])) {
                ++respondedFlips[k];
                if (fund.book(ids[k]).qBlock == 0) ++recordWithoutLatch;
            }
        }
        _allocCheck(logs);
        _post();
        inCheckpoint = false;
    }

    /// I-EXIT (GF): OPS's pull of the exit bucket never reverts and pays every unit.
    function withdrawExit(uint16 dtMin) external {
        _pre(0, dtMin);
        (uint256 t, uint256 h) = (fund.exitTusd(), fund.exitHbar());
        (uint256 t0, uint256 h0) = (tusd.balanceOf(ops), ops.balance);
        vm.prank(ops);
        try fund.withdrawExit() {
            ++withdrawals;
            if (tusd.balanceOf(ops) - t0 != t || ops.balance - h0 != h) ++withdrawShort;
        } catch {
            ++withdrawReverts;
        }
        _post();
    }

    /// I-ALLOC: every allocation goes to a book that is ACTIVE, unlatched and not VOID, at a fresh checkpoint, within
    /// its cumulative cap.
    function _allocCheck(Vm.Log[] memory logs) internal {
        for (uint256 k; k < logs.length; ++k) {
            if (logs[k].emitter != address(fund) || logs[k].topics[0] != ALLOCATED) continue;
            ++allocations;
            uint256 id = uint256(logs[k].topics[1]);
            Book memory b = fund.book(id);
            (WarrantCore.Status s,,) = hw.status(id);
            string memory why;
            if (!checkpointFresh) why = "an allocation at a stale checkpoint";
            else if (b.qBlock != 0 || b.voidAt != 0) why = "an allocation to a latched book";
            else if (s != WarrantCore.Status.ACTIVE) why = "an allocation to a non-ACTIVE book";
            else if (fund.mark(id).allocated > CAP) why = "an allocation past the cap";
            if (bytes(why).length != 0) {
                if (allocViolations == 0) firstAllocViolation = why;
                ++allocViolations;
            }
        }
    }

    function _mockStale() internal {
        (uint80 r0, int256 a,,,) = IFeedH(feed).latestRoundData();
        if (mockAnswer != 0) a = mockAnswer;
        uint256 t = vm.getBlockTimestamp() - fund.MAX_PRICE_AGE() - 1;
        ++r0;
        vm.mockCall(feed, abi.encodeWithSelector(IFeedH.latestRoundData.selector), abi.encode(r0, a, t, t, r0));
    }

    // ================================================================== observation (I-MONO)

    function _pre(uint8 which, uint16 dtMin) internal returns (uint256 i) {
        ++calls;
        _tick(uint256(dtMin % 121) * 1 minutes);
        if (vm.getBlockTimestamp() >= end) ++endActions;
        i = which % 3;
    }

    function _tick(uint256 dt) internal {
        vm.warp(vm.getBlockTimestamp() + dt);
        vm.roll(vm.getBlockNumber() + 1);
    }

    /// Records the served status of every book after each action, and any transition §3.1 / GH1 item 8a forbid.
    function _post() internal {
        uint256 now_ = vm.getBlockTimestamp();
        for (uint256 i; i < 3; ++i) {
            Book memory b = fund.book(ids[i]);
            if (firstQBlock[i] == 0 && b.qBlock != 0) {
                (firstQBlock[i], firstQReason[i]) = (b.qBlock, b.qReason);
                ++latchedBooks;
                if (b.qReason == hw.R_DRAWDOWN()) ++drawdownLatches;
            }
            if (firstVoidAt[i] == 0 && b.voidAt != 0) (firstVoidAt[i], firstVoidReason[i]) = (b.voidAt, b.voidReason);
            uint256 pk = fund.mark(ids[i]).peak;
            if (pk != lastPeak[i]) {
                string memory pv;
                if (!inCheckpoint) pv = "the peak moved outside a checkpoint";
                else if (!checkpointFresh) pv = "the peak moved at a stale checkpoint";
                else if (pk < lastPeak[i]) pv = "the peak fell";
                if (bytes(pv).length != 0) {
                    if (peakViolations == 0) firstPeakViolation = pv;
                    ++peakViolations;
                } else {
                    ++peakRaises;
                }
                lastPeak[i] = pk;
            }

            WarrantCore.Status s;
            uint8 r;
            try hw.status(ids[i]) returns (WarrantCore.Status s_, uint8 r_, uint64) {
                (s, r) = (s_, r_);
            } catch {
                ++statusReverts;
                continue;
            }
            WarrantCore.Status ps = lastS[i];
            uint8 pr = lastR[i];
            if (ps != s || pr != r) {
                string memory why = _illegal(ps, pr, s, r, now_);
                if (bytes(why).length != 0) {
                    if (monoViolations == 0) {
                        firstMonoViolation = string.concat(
                            why,
                            " book ",
                            vm.toString(i),
                            " ",
                            vm.toString(uint256(ps)),
                            "/",
                            vm.toString(pr),
                            " -> ",
                            vm.toString(uint256(s)),
                            "/",
                            vm.toString(r),
                            " at t-END=",
                            now_ >= end ? vm.toString(now_ - end) : string.concat("-", vm.toString(end - now_))
                        );
                    }
                    ++monoViolations;
                }
                if (ps == WarrantCore.Status.QUARANTINED && pr == hw.R_UNLATCHED_HEARTBEAT()) {
                    if (s != WarrantCore.Status.QUARANTINED) ++endTransitions;
                }
            }
            (lastS[i], lastR[i]) = (s, r);
        }
    }

    /// The transitions §3.1 and GH1 item 8a forbid over the served status ("" = allowed).
    function _illegal(WarrantCore.Status ps, uint8 pr, WarrantCore.Status s, uint8 r, uint256 now_)
        internal
        view
        returns (string memory)
    {
        if (s == WarrantCore.Status.UNBOUND) return "a bound book shows UNBOUND";
        if (ps == WarrantCore.Status.QUARANTINED) {
            if (pr != hw.R_UNLATCHED_HEARTBEAT()) return "a latched QUARANTINED changed";
            // the unlatched display: toward the latch, or the disclosed END exception (only these two, only at END)
            if (s == WarrantCore.Status.QUARANTINED) return "";
            if (now_ >= end && (s == WarrantCore.Status.VOID || (s == WarrantCore.Status.LAPSED && r == hw.R_ENDED()))) {
                return "";
            }
            return "R_UNLATCHED_HEARTBEAT left outside the END whitelist";
        }
        if (ps == WarrantCore.Status.VOID) {
            if (s == WarrantCore.Status.VOID || s == WarrantCore.Status.QUARANTINED) return "";
            return "VOID left toward a lower status";
        }
        if (ps == WarrantCore.Status.LAPSED && pr == hw.R_ENDED()) {
            if (s == WarrantCore.Status.VOID) return "";
            return "LAPSED/ENDED left toward something other than VOID";
        }
        return "";
    }

    // ================================================================== price

    function _price() internal view returns (bool ok, uint256 price) {
        try IFeedH(feed).latestRoundData() returns (uint80, int256 a, uint256, uint256, uint80) {
            if (a > 0) return (true, uint256(a));
        } catch {}
    }

    function _mockPrice(int16 moveBps) internal {
        int256 base = mockAnswer;
        uint80 rid = mockRound;
        if (base == 0) {
            (uint80 r0, int256 a,,,) = IFeedH(feed).latestRoundData();
            (base, rid) = (a, r0);
        }
        int256 m = int256(_bound(int256(moveBps), -2000, 2000));
        int256 a2 = base * (10_000 + m) / 10_000;
        if (a2 <= 0) a2 = 1;
        ++rid;
        (mockAnswer, mockRound) = (a2, rid);
        uint256 t = vm.getBlockTimestamp();
        vm.mockCall(feed, abi.encodeWithSelector(IFeedH.latestRoundData.selector), abi.encode(rid, a2, t, t, rid));
        ++priceMoves;
    }

    function _idx(uint256 id) internal view returns (uint256) {
        for (uint256 k; k < 3; ++k) {
            if (ids[k] == id) return k;
        }
        return 0;
    }
}
