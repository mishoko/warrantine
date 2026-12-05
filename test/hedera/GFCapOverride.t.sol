// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {HederaBase} from "./HederaBase.sol";

/// @notice gfd2-4: the fixture's env overrides of the caps (GF_G_ID, GF_G_VAL, GF_G_FEED, GF_G_REC, GF_G_POST,
///         GF_C_FRAME) reach the deployed fund and warrant. `script/ops/gf_live.py plan` runs these cells twice: once
///         with values that differ from the measured ones and from the defaults (the positive control: the override
///         takes effect), and once with the real caps (the cells it re-runs then use them). With
///         GF_EXPECT_OVERRIDE unset (an ordinary test run) they check the default path.
contract GFCapOverrideTest is HederaBase {
    function _gMin() internal view returns (uint256) {
        return (C_STEP + 4 * (G_ID * 64 / 63 + G_POST) + (G_FEED * 64 / 63 + G_POST) + (G_REC * 64 / 63 + G_POST)) * 64
            / 63;
    }

    function test_GF_env_override_of_G_REC_reaches_G_MIN() public {
        if (vm.envOr("GF_EXPECT_OVERRIDE", false)) {
            assertEq(G_REC, vm.envUint("GF_G_REC"), "G_REC follows GF_G_REC");
            assertEq(G_ID, vm.envUint("GF_G_ID"), "G_ID follows GF_G_ID");
            assertEq(G_VAL, vm.envUint("GF_G_VAL"), "G_VAL follows GF_G_VAL");
            assertEq(G_FEED, vm.envUint("GF_G_FEED"), "G_FEED follows GF_G_FEED");
        }
        assertEq(fund.G_MIN(), _gMin(), "G_MIN is the constructor formula with the fixture's caps");
        assertEq(hw.G_REC(), G_REC, "the warrant's G_REC");
        assertEq(hw.G_ID(), G_ID, "the warrant's G_ID");
        assertEq(hw.G_VAL(), G_VAL, "the warrant's G_VAL");
        assertEq(fund.G_ID(), G_ID, "the fund's G_ID");
        assertEq(fund.G_FEED(), G_FEED, "the fund's G_FEED");
        assertEq(venue.G_FEED(), G_FEED, "the venue's G_FEED");
        emit log_named_uint("G_MIN", fund.G_MIN());
        emit log_named_uint("G_REC", G_REC);
        emit log_named_uint("G_ID", G_ID);
        emit log_named_uint("G_VAL", G_VAL);
        emit log_named_uint("G_FEED", G_FEED);
    }

    function test_GF_env_override_of_G_POST_and_C_FRAME_reaches_the_warrant() public {
        if (vm.envOr("GF_EXPECT_OVERRIDE", false)) {
            assertEq(G_POST, vm.envUint("GF_G_POST"), "G_POST follows GF_G_POST");
            assertEq(C_FRAME, vm.envUint("GF_C_FRAME"), "C_FRAME follows GF_C_FRAME");
        } else {
            assertEq(G_POST, DEFAULT_G_POST, "the default G_POST");
            assertEq(C_FRAME, DEFAULT_C_FRAME, "the default C_FRAME");
        }
        assertEq(hw.G_POST(), G_POST, "the warrant's G_POST");
        assertEq(hw.C_FRAME(), C_FRAME, "the warrant's C_FRAME");
        assertEq(fund.G_MIN(), _gMin(), "G_MIN uses G_POST");
        emit log_named_uint("G_POST", G_POST);
        emit log_named_uint("C_FRAME", C_FRAME);
        emit log_named_uint("G_MIN", fund.G_MIN());
    }
}
