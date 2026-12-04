// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

import {Test} from "forge-std/Test.sol";
import {WarrantCore} from "../../src/WarrantCore.sol";

/// @notice A callee that answers any call with chosen bytes, reverts, or burns all its gas (an outsider's registry,
///         or a broken one: spec §2 isolation rule, H16).
contract Callee {
    bytes public ret;
    uint8 public mode; // 0 return `ret`, 1 revert with `ret`, 2 burn all gas, 3 return 200,000 bytes of memory

    function set(bytes calldata r, uint8 m) external {
        (ret, mode) = (r, m);
    }

    fallback() external {
        bytes memory r = ret;
        uint8 m = mode;
        if (m == 2) {
            while (true) {}
        }
        if (m == 3) {
            assembly {
                return(0, 200000) // a real return bomb: cheap for the callee, costly to copy
            }
        }
        assembly {
            switch m
            case 1 { revert(add(r, 0x20), mload(r)) }
            default { return(add(r, 0x20), mload(r)) }
        }
    }
}

contract CoreHarness {
    function readAddress(address t, uint256 cap) external view returns (bool, address) {
        return WarrantCore.readAddress(t, abi.encodeWithSignature("ownerOf(uint256)", 1), cap);
    }

    function readUnanswered(address t, uint256 cap) external view returns (bool, address, uint256) {
        return WarrantCore.readUnanswered(t, bytes32(uint256(1)), cap);
    }

    function writeZero(address t, uint256 cap, uint256 post) external returns (bool) {
        return WarrantCore.writeZero(t, bytes32(uint256(1)), bytes32(uint256(2)), cap, post);
    }
}

contract WarrantCoreTest is Test {
    Callee internal c;
    CoreHarness internal h;

    function setUp() public {
        c = new Callee();
        h = new CoreHarness();
    }

    // ------------------------------------------------------------------ readAddress

    function testFuzz_readAddress_ok_only_on_one_clean_word(bytes calldata r) public {
        c.set(r, 0);
        (bool ok, address a) = h.readAddress(address(c), 50_000);
        bool clean = r.length == 32 && uint256(bytes32(r)) >> 160 == 0;
        assertEq(ok, clean);
        if (clean) assertEq(a, address(uint160(uint256(bytes32(r)))));
        else assertEq(a, address(0));
    }

    function testFuzz_readAddress_clean_word_positive_control(address x) public {
        c.set(abi.encode(x), 0);
        (bool ok, address a) = h.readAddress(address(c), 50_000);
        assertTrue(ok);
        assertEq(a, x);
    }

    function test_readAddress_refuses_a_dirty_word() public {
        for (uint256 k = 160; k < 256; k += 19) {
            c.set(abi.encode(uint256(1) << k | uint256(uint160(address(0xBEEF)))), 0);
            (bool ok, address a) = h.readAddress(address(c), 50_000);
            assertFalse(ok, "a word with any upper bit set is not an address");
            assertEq(a, address(0));
        }
        c.set(abi.encode(address(0xBEEF)), 0); // PC
        (bool ok2, address a2) = h.readAddress(address(c), 50_000);
        assertTrue(ok2);
        assertEq(a2, address(0xBEEF));
    }

    function test_readAddress_revert_burn_and_bomb_are_soft_and_capped() public {
        c.set(abi.encode(address(1)), 1); // revert
        (bool ok,) = h.readAddress(address(c), 50_000);
        assertFalse(ok);
        c.set("", 2); // burns its gas
        uint256 g = gasleft();
        (ok,) = h.readAddress(address(c), 50_000);
        assertFalse(ok);
        assertLt(g - gasleft(), 50_000 + 20_000, "at most the cap and the call's own cost");
        c.set("", 3); // a return bomb from memory (c-m1): refused and never copied
        g = gasleft();
        (ok,) = h.readAddress(address(c), 3_000_000);
        uint256 bombA = g - gasleft();
        assertFalse(ok);
        g = gasleft();
        (bool okU,,) = h.readUnanswered(address(c), 3_000_000);
        uint256 bombU = g - gasleft();
        assertFalse(okU);
        // the callee's own memory expansion is ~95k; copying its 200,000 bytes would add ~110k more
        assertLt(bombA, 130_000, "the bomb was not copied (readAddress)");
        assertLt(bombU, 130_000, "the bomb was not copied (readUnanswered)");
        (ok,) = h.readAddress(address(0xdead), 50_000); // no code: an empty return
        assertFalse(ok);
    }

    // ------------------------------------------------------------------ readUnanswered

    function _status(address v, uint256 id, uint256 resp, bytes32 rh, uint256 off, uint256 last, uint256 len)
        internal
        pure
        returns (bytes memory)
    {
        return abi.encodePacked(uint256(uint160(v)), id, resp, rh, off, last, len);
    }

    /// each field is valid half the time, so single-field departures from the unanswered shape are reached (r5 sweep)
    function testFuzz_readUnanswered_accepts_only_the_exact_unanswered_shape(
        address v,
        uint256 id,
        uint8 sel,
        uint8 resp,
        bytes32 rh,
        uint8 offAlt,
        uint256 last,
        uint8 len
    ) public {
        if (sel & 1 == 0) resp = 0;
        if (sel & 2 == 0) rh = bytes32(0);
        uint256 off = sel & 4 == 0 ? 0xc0 : uint256(offAlt);
        if (sel & 8 == 0) len = 0;
        c.set(_status(v, id, resp, rh, off, last, len), 0);
        (bool ok, address a, uint256 rid) = h.readUnanswered(address(c), 99_000);
        bool want = resp == 0 && rh == bytes32(0) && off == 0xc0 && len == 0;
        assertEq(ok, want);
        if (want) {
            assertEq(a, v);
            assertEq(rid, id);
        }
    }

    /// r5 sweep: from the clean unanswered shape, each word changed alone is refused
    function test_readUnanswered_each_word_alone_is_checked() public {
        c.set(_status(address(7), 1, 0, 0, 0xc0, 5, 0), 0);
        (bool ok,,) = h.readUnanswered(address(c), 99_000);
        assertTrue(ok, "PC: the clean shape");
        bytes[5] memory bad = [
            _status(address(7), 1, 1, 0, 0xc0, 5, 0), // a response
            _status(address(7), 1, 0, bytes32(uint256(1)), 0xc0, 5, 0), // a response hash
            _status(address(7), 1, 0, 0, 0xa0, 5, 0), // another tag offset
            _status(address(7), 1, 0, 0, 0xc0, 5, 1), // a tag length
            abi.encodePacked(uint256(1) << 200 | uint256(7), uint256(1), uint256(0), bytes32(0), uint256(0xc0), uint256(5), uint256(0)) // a dirty validator word
        ];
        for (uint256 i; i < 5; ++i) {
            c.set(bad[i], 0);
            (ok,,) = h.readUnanswered(address(c), 99_000);
            assertFalse(ok, "a single changed word is refused");
        }
    }

    /// any return, of any length, reverting or not, is refused softly and never copied short (MU-102)
    function testFuzz_readUnanswered_never_reverts_on_any_return(bytes calldata r, bool rev) public {
        c.set(r, rev ? 1 : 0);
        (bool ok,,) = h.readUnanswered(address(c), 99_000);
        if (rev || r.length != 224) assertFalse(ok);
    }

    function test_readUnanswered_refuses_longer_and_dirty_returns() public {
        // a real answer carries a tag: 256 bytes or more
        c.set(abi.encode(address(7), uint256(1), uint8(0), bytes32(uint256(9)), "warrant:v1", uint256(5)), 0);
        (bool ok,,) = h.readUnanswered(address(c), 99_000);
        assertFalse(ok);
        // a dirty validator word
        c.set(_status(address(7), 1, 0, 0, 0xc0, 5, 0), 0);
        (ok,,) = h.readUnanswered(address(c), 99_000);
        assertTrue(ok, "PC: the clean unanswered shape reads");
        bytes memory d = _status(address(7), 1, 0, 0, 0xc0, 5, 0);
        d[0] = 0x01;
        c.set(d, 0);
        (ok,,) = h.readUnanswered(address(c), 99_000);
        assertFalse(ok);
        c.set("", 1);
        (ok,,) = h.readUnanswered(address(c), 99_000);
        assertFalse(ok, "an unfiled hash reverts");
    }

    // ------------------------------------------------------------------ writeZero's guard

    function test_writeZero_guard_reverts_when_the_caller_starves_it() public {
        c.set("", 0);
        uint256 cap = 448_000;
        uint256 post = 40_000;
        (bool ok,) = address(h).call{gas: cap * 64 / 63 + post - 10_000}(
            abi.encodeCall(CoreHarness.writeZero, (address(c), cap, post))
        );
        assertFalse(ok, "starved: the whole call reverts, nothing soft-fails");
        ok = h.writeZero(address(c), cap, post); // PC
        assertTrue(ok);
        c.set("", 2); // a callee that burns its gas fails softly, inside the cap
        uint256 g = gasleft();
        ok = h.writeZero(address(c), cap, post);
        assertFalse(ok);
        assertLt(g - gasleft(), cap + 30_000);
    }
}
