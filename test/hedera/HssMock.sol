// SPDX-License-Identifier: MIT
pragma solidity 0.8.26;

/// @notice TEST ONLY: a model of the Hedera Schedule Service at 0x16b (the fork's 0x16b is a reverting stub; G0). Its
///         real behaviour (fees, timing, the scheduled call's sender) is proven only by labelled live 296 runs
///         (audits/g0/hedera.json `hss`). Etched at 0x16b, so its storage starts empty: every flag defaults to the
///         honest behaviour. It records each schedule, and the fund's `lastCheck` at the moment of scheduling, so a cell
///         can see whether the clock rescheduled before or after the checkpoint ran.
contract HssMock {
    struct Sched {
        address to;
        uint256 expiry;
        uint256 gasLimit;
        bytes data;
        bool done;
        uint256 fundLastCheck; // the fund's lastCheck when the schedule was created
    }

    // 0 honest | 1 scheduleCall reverts | 2 short return | 3 rc != 22 | 4 zero schedule address | 5 dirty address word
    // | 6 scheduleCall reverts with a success-shaped (22, address) payload
    uint256 public mode;
    // 0 honest | 1 the probe reverts with a word 1 | 2 the probe returns two words (1, 1)
    uint256 public probeMode;
    bool public noCapacity;
    address public fund;
    Sched[] internal _s;

    function setMode(uint256 m) external {
        mode = m;
    }

    function setProbeMode(uint256 m) external {
        probeMode = m;
    }

    function setNoCapacity(bool b) external {
        noCapacity = b;
    }

    function setFund(address f) external {
        fund = f;
    }

    function hasScheduleCapacity(uint256, uint256) external view returns (bool) {
        uint256 pm = probeMode;
        if (pm == 1) {
            assembly {
                mstore(0, 1)
                revert(0, 32)
            }
        }
        if (pm == 2) {
            assembly {
                mstore(0, 1)
                mstore(32, 1)
                return(0, 64)
            }
        }
        return !noCapacity;
    }

    function scheduleCall(address to, uint256 expiry, uint256 gasLimit, uint64, bytes calldata data)
        external
        returns (int64, address)
    {
        uint256 m = mode;
        if (m == 1) revert("hss: refused");
        if (m == 2) {
            assembly {
                mstore(0, 22)
                return(0, 32)
            }
        }
        if (m == 3) return (int64(21), address(0x5c4ed));
        if (m == 4) return (int64(22), address(0));
        if (m == 6) {
            assembly {
                mstore(0, 22)
                mstore(32, 0x5c4ed)
                revert(0, 64)
            }
        }
        if (m == 5) {
            assembly {
                mstore(0, 22)
                mstore(32, not(0))
                return(0, 64)
            }
        }
        uint256 lc;
        if (fund != address(0)) {
            (bool ok, bytes memory r) = fund.staticcall(abi.encodeWithSignature("lastCheck()"));
            if (ok && r.length == 32) lc = abi.decode(r, (uint256));
        }
        _s.push(Sched(to, expiry, gasLimit, data, false, lc));
        return (int64(22), address(uint160(0x5c4ed000 + _s.length)));
    }

    function count() external view returns (uint256) {
        return _s.length;
    }

    function get(uint256 k) external view returns (Sched memory) {
        return _s[k];
    }

    function markDone(uint256 k) external {
        _s[k].done = true;
    }

    /// @notice The seq a schedule calls (tick(seq)).
    function seqOf(uint256 k) external view returns (uint256 seq) {
        bytes memory d = _s[k].data;
        assembly {
            seq := mload(add(d, 36))
        }
    }
}
