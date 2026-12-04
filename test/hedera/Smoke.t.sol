// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {HederaBase} from "./HederaBase.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";
import {Book} from "../../src/hedera/IHedera.sol";

/// @notice GH1 smoke: the whole trade path on the 296 fork (bind, open, fund, buy, sell) with the real registries and
///         the real feed.
contract HederaSmokeTest is HederaBase {
    function test_smoke_bind_open_fund_buy_sell() public {
        _bindOpen(0);
        (WarrantCore.Status s,) = _status(0);
        assertEq(uint8(s), uint8(WarrantCore.Status.ACTIVE), "active after bind");
        _fundBook(0, 10e6);
        uint256 hbarOut = _trade(0, BUY, 4e6);
        assertGt(hbarOut, 0, "buy filled");
        Book memory b = _book(0);
        assertEq(b.tusd, 6e6);
        assertEq(b.hbar, hbarOut);
        assertEq(address(fund).balance, hbarOut, "fund holds the book's HBAR");
        vm.warp(block.timestamp + 30 minutes);
        uint256 usdOut = _trade(0, SELL, hbarOut / 2);
        assertGt(usdOut, 0, "sell filled");
        assertLt(usdOut, 2e6, "the spread is paid both ways");
        emit log_named_uint("G_ID", G_ID);
        emit log_named_uint("G_VAL", G_VAL);
        emit log_named_uint("G_FEED", G_FEED);
        emit log_named_uint("G_REC", G_REC);
    }
}
