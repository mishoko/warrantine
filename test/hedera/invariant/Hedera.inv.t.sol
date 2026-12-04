// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {HederaBase} from "../HederaBase.sol";
import {HederaHandler} from "./HederaHandler.sol";
import {HederaWarrant} from "../../../src/hedera/HederaWarrant.sol";
import {WarrantCore} from "../../../src/WarrantCore.sol";
import {Book, Terms} from "../../../src/hedera/IHedera.sol";
import {console2} from "forge-std/console2.sol";

/// @notice GH1 invariants re-run on the REAL checkpoint (GF), plus GF's I-PEAK and I-ALLOC (spec §4.3 GH1 item 14, "Invariants in GH1"): I-SOLV over the trade path, I-EXIT (item 13),
///         I-MONO over the served `status()` with wallet resets and NFT transfers (§3.1; item 8a's disclosed END
///         exception), I-WRITE (one terminal 0 per book) and I-BIND, over random sequences on the 296 fork with the
///         real ERC-8004 registries and the real Chainlink feed (a bounded mock of the same feed serves price moves).
///         Share moves go through the real checkpoint (GF): settlement, mint, burn, recall and the record (step 4b).
contract HederaInvariantTest is HederaBase {
    HederaHandler internal h;
    bytes32[3] internal rhs;
    address[3] internal owner0;
    address[3] internal wallet0;

    function setUp() public override {
        super.setUp();
        for (uint256 i; i < 3; ++i) {
            (owner0[i], wallet0[i]) = (IDENTITY.ownerOf(ids[i]), IDENTITY.getAgentWallet(ids[i]));
            rhs[i] = _bindOpen(i);
            _fundBook(i, 4e6); // the real checkpoint (GF); below the cap, so step 6 has room
        }
        h = new HederaHandler(fund, FEED, OPS, ALLOCATOR, ids, CURATOR, rhs);
        bytes4[] memory sel = new bytes4[](16);
        sel[0] = HederaHandler.trade.selector;
        sel[1] = HederaHandler.trade.selector; // trades weighted x2
        sel[2] = HederaHandler.heartbeat.selector;
        sel[3] = HederaHandler.warp.selector;
        sel[4] = HederaHandler.latchVoid.selector;
        sel[5] = HederaHandler.latchMissedHeartbeat.selector;
        sel[6] = HederaHandler.quarantine.selector;
        sel[7] = HederaHandler.resetWallet.selector;
        sel[8] = HederaHandler.transferNft.selector;
        sel[9] = HederaHandler.deposit.selector;
        sel[10] = HederaHandler.requestExit.selector;
        sel[11] = HederaHandler.movePrice.selector;
        sel[12] = HederaHandler.checkpoint.selector;
        sel[13] = HederaHandler.checkpoint.selector; // checkpoints weighted x2
        sel[14] = HederaHandler.setWeights.selector;
        sel[15] = HederaHandler.withdrawExit.selector;
        targetSelector(FuzzSelector({addr: address(h), selectors: sel}));
        targetContract(address(h));
    }

    /// I-SOLV: the fund's balances cover its counters, the books sum to the totals, and the venue covers its inventory.
    function invariant_I_SOLV() public view {
        uint256 st;
        uint256 sh;
        uint256 ss;
        for (uint256 i; i < 3; ++i) {
            Book memory b = fund.book(ids[i]);
            (st, sh, ss) = (st + b.tusd, sh + b.hbar, ss + b.shares);
        }
        assertEq(st, fund.bookTusd(), "sum of book tUSD");
        assertEq(sh, fund.bookHbar(), "sum of book HBAR");
        assertEq(ss, fund.totalShares(), "sum of book shares");
        assertGe(
            tusd.balanceOf(address(fund)),
            fund.bookTusd() + fund.idleTusd() + fund.pendingDeposit() + fund.exitTusd(),
            "fund tUSD"
        );
        assertGe(address(fund).balance, fund.bookHbar() + fund.idleHbar() + fund.exitHbar(), "fund HBAR");
        assertGe(tusd.balanceOf(address(venue)), venue.tusdInventory(), "venue tUSD");
        assertGe(address(venue).balance, venue.hbarInventory(), "venue HBAR");
    }

    /// I-EXIT (GH1 item 13): OPS's well-formed requestExit never reverted in any state the handler reached, and does
    /// not revert now.
    function invariant_I_EXIT() public {
        assertEq(h.exitReverts(), 0, "requestExit reverted in the handler");
        assertEq(h.withdrawReverts(), 0, "withdrawExit reverted in the handler");
        assertEq(h.withdrawShort(), 0, "OPS was paid less than the bucket");
        uint256 snap = vm.snapshotState();
        vm.prank(OPS);
        try fund.requestExit(1) {}
        catch {
            fail("requestExit(1) reverted");
        }
        vm.prank(OPS);
        try fund.requestExit(1e18) {}
        catch {
            fail("requestExit(1e18) reverted");
        }
        // the settlement: a full exit at the next checkpoint, then OPS receives every unit of the bucket. Weights go to
        // 0 first: a deposit pending at this checkpoint moves to idle AFTER the exit (§2 step 0) and step 6 would
        // allocate it, so "every book empty" is checked with nothing to allocate
        vm.prank(ALLOCATOR);
        fund.setWeights(new uint16[](3));
        vm.prank(OPS);
        fund.requestExit(1e18);
        try fund.checkpoint() {}
        catch {
            fail("the checkpoint reverted");
        }
        assertEq(fund.pendingExitWad(), 0, "the exit settled");
        (uint256 t, uint256 hb) = (fund.exitTusd(), fund.exitHbar());
        (uint256 t0, uint256 h0) = (tusd.balanceOf(OPS), OPS.balance);
        vm.prank(OPS);
        fund.withdrawExit();
        assertEq(tusd.balanceOf(OPS) - t0, t, "OPS received the tUSD");
        assertEq(OPS.balance - h0, hb, "OPS received the HBAR");
        for (uint256 i; i < 3; ++i) {
            assertEq(fund.book(ids[i]).shares, 0, "a full exit empties every book");
        }
        vm.revertToState(snap);
    }

    /// I-PEAK: the peak changes only at a checkpoint, only at a fresh price, and never falls.
    function invariant_I_PEAK() public view {
        assertEq(h.peakViolations(), 0, h.firstPeakViolation());
    }

    /// I-ALLOC: no allocation to a non-ACTIVE or latched book, none at a stale price, none past the cap.
    function invariant_I_ALLOC() public view {
        assertEq(h.allocViolations(), 0, h.firstAllocViolation());
        for (uint256 i; i < 3; ++i) {
            assertLe(fund.mark(ids[i]).allocated, CAP, "cumulative cap");
        }
    }

    /// I-MONO (§3.1; GH1 item 8a): over the served status after every action, a latched QUARANTINED never changes, VOID
    /// never returns to ACTIVE/STALE, LAPSED/ENDED is terminal except toward VOID, and R_UNLATCHED_HEARTBEAT leaves
    /// only toward a latch, or toward LAPSED/ENDED or VOID at now >= END_TIME. Both latches never move once set.
    function invariant_I_MONO() public view {
        assertEq(h.monoViolations(), 0, h.firstMonoViolation());
        assertEq(h.statusReverts(), 0, "status() reverted");
        for (uint256 i; i < 3; ++i) {
            Book memory b = fund.book(ids[i]);
            if (h.firstQBlock(i) != 0) {
                assertEq(b.qBlock, h.firstQBlock(i), "the quarantine latch never moves");
                assertEq(b.qReason, h.firstQReason(i), "the quarantine reason never changes");
                (WarrantCore.Status s, uint8 r,) = hw.status(ids[i]);
                assertEq(uint8(s), uint8(WarrantCore.Status.QUARANTINED), "QUARANTINED once latched");
                assertEq(r, h.firstQReason(i));
            }
            if (h.firstVoidAt(i) != 0) {
                assertEq(b.voidAt, h.firstVoidAt(i), "the VOID latch never moves");
                assertEq(b.voidReason, h.firstVoidReason(i), "the VOID reason never changes");
            }
        }
    }

    /// I-WRITE: the only ERC-8004 write is one terminal 0 per book, with our tag, and only for a latched book.
    function invariant_I_WRITE() public view {
        assertEq(h.recordWithoutLatch(), 0, "a record without a latch");
        for (uint256 i; i < 3; ++i) {
            assertLe(h.recordedEvents(i), 1, "at most one Recorded per book");
            assertLe(h.respondedFlips(i), 1, "at most one responded flip per book");
            (,, uint8 resp, bytes32 rhash, string memory tag, uint256 last) = VALIDATION.getValidationStatus(rhs[i]);
            if (hw.responded(rhs[i])) {
                Book memory b = fund.book(ids[i]);
                assertGt(b.qBlock, 0, "a record only for a latched book");
                assertEq(resp, 0, "terminal 0");
                assertEq(tag, "warrant:v1");
                assertEq(rhash, keccak256(abi.encode(ids[i], address(fund), b.qReason, b.qBlock)), "responseHash");
                assertGt(last, 0);
            } else {
                // lastUpdate is the request's time until a response; no tag and no responseHash means no response
                last;
                assertEq(bytes(tag).length, 0, "no response before the record");
                assertEq(rhash, bytes32(0));
                assertEq(resp, 0);
            }
        }
    }

    /// I-BIND: a bound book's policy hash commits to the fund's immutables and the stored mandate; owner and wallet
    /// are the values read at bind.
    function invariant_I_BIND() public view {
        for (uint256 i; i < 3; ++i) {
            Terms memory t = hw.terms(ids[i]);
            HederaWarrant.Policy memory p = HederaWarrant.Policy({
                fund: address(fund),
                venue: fund.VENUE(),
                priceFeed: fund.FEED(),
                maxPriceAge: uint32(fund.MAX_PRICE_AGE()),
                maxDrawdownBps: t.maxDrawdownBps,
                heartbeat: t.heartbeat,
                maxNotionalUsd: t.maxNotionalUsd,
                minTradeInterval: t.minTradeInterval,
                version: t.version
            });
            bytes32 ph = keccak256(abi.encode(keccak256("warrantine-v1/hedera-policy"), p));
            assertEq(hw.policy(ids[i]), ph, "policy = the fund's immutables + the mandate");
            assertEq(t.policyHash, ph);
            assertEq(t.requestHash, rhs[i], "the filed request");
            assertEq(t.owner, owner0[i], "owner at bind");
            assertEq(t.wallet, wallet0[i], "wallet at bind");
            assertGt(t.bindTime, 0);
        }
    }

    /// Coverage: what each run reached, logged; and a campaign-wide check that the handler hit the trade, latch,
    /// quarantine and END paths, so a vacuous campaign cannot pass. A single run need not hit all four (the shrinker
    /// would always find one that misses), so the counts of every run of >= 48 calls are summed across runs in the
    /// process environment, and the check fires from the 16th such run on.
    function afterInvariant() public {
        console2.log("cov calls buys sells", h.calls(), h.buys(), h.sells());
        console2.log("cov realFeedTrades tradeLatch hbLatch", h.realFeedTrades(), h.tradeLatches(), h.heartbeatLatches());
        console2.log("cov missedLatch voidLatch quarantine", h.missedLatches(), h.voidLatches(), h.quarantines());
        console2.log("cov records endActions endTransitions", h.records(), h.endActions(), h.endTransitions());
        console2.log("cov resets nft deposits", h.walletResets(), h.nftTransfers(), h.deposits());
        console2.log("cov exits checkpoints fresh", h.exits(), h.checkpoints(), h.freshCheckpoints());
        console2.log("cov allocations peakRaises ddLatches", h.allocations(), h.peakRaises(), h.drawdownLatches());
        console2.log("cov withdrawals weightSets", h.withdrawals(), h.weightSets());
        console2.log("cov latchedBooks priceMoves", h.latchedBooks(), h.priceMoves());
        if (h.calls() < 48) return;
        uint256 runs = _acc("HINV_RUNS", 1);
        uint256 trades = _acc("HINV_TRADES", h.buys() + h.sells());
        uint256 latches = _acc("HINV_LATCHES", h.latchedBooks());
        uint256 qs = _acc("HINV_QUARANTINES", h.quarantines());
        uint256 ends = _acc("HINV_ENDS", h.endActions());
        uint256 endT = _acc("HINV_END_TRANSITIONS", h.endTransitions());
        uint256 allocs = _acc("HINV_ALLOCATIONS", h.allocations());
        uint256 peaks = _acc("HINV_PEAK_RAISES", h.peakRaises());
        uint256 cps = _acc("HINV_FRESH_CHECKPOINTS", h.freshCheckpoints());
        console2.log("cum allocations peakRaises freshCheckpoints", allocs, peaks, cps);
        console2.log("cum runs trades latches", runs, trades, latches);
        console2.log("cum quarantines endActions endTransitions", qs, ends, endT);
        if (runs < 16) return;
        assertGt(trades, 0, "coverage: no trade filled");
        assertGt(latches, 0, "coverage: no latch");
        assertGt(qs, 0, "coverage: no quarantine");
        assertGt(ends, 0, "coverage: END_TIME never crossed");
        assertGt(allocs, 0, "coverage: no allocation");
        assertGt(peaks, 0, "coverage: the peak never moved");
        assertGt(cps, 0, "coverage: no fresh checkpoint");
    }

    function _acc(string memory key, uint256 add) internal returns (uint256 sum) {
        sum = vm.envOr(key, uint256(0)) + add;
        vm.setEnv(key, vm.toString(sum));
    }
}
