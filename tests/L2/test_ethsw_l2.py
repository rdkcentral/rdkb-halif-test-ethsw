# If not stated otherwise in this file or this component's LICENSE file the
# following copyright and licenses apply:
#
# Copyright 2026 RDK Management
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Port configuration, administrative status and EthWAN hardware L2 checks.

Run serially on dedicated test ports with a compatible connected partner.
Use a real hardware HAL, not the mock, for physical verification.
Port-configuration ethtool checks execute on the DUT through RAFT.
Associated-device checks query the DUT OVS FDB on brlan0 directly.
WAN port/role bridge and interface checks execute on the DUT through RAFT.
All other Linux checks also execute on the DUT through RAFT, never in WSL.
HAL API calls continue to use the configured RAFT DUT transport.
Interfaces are resolved from ethsw.port_interfaces in configs/profile.yml.
Install ethtool on the DUT for port-configuration tests; other tests need
their Linux tools, mapped interfaces and profile commands available on the DUT.
Linux observations query the DUT directly, including baseline and
restoration checks. JSON setup profiles are still read by the controller.
ETHSW_L2_PORT_MAP optionally restricts testing to approved ports and
cross-checks profile names for the admin-status test only; port-configuration
tests use the profile port_interfaces mapping directly.
Never select a port carrying SSH/management traffic. Without a map, tests
attempt every port in their parameter lists; use only on an isolated device.
Disruptive setters use execution.py's DUT-local restoration watchdog, held
until L2 observations finish (with a bounded 120-second verification lease).
WAN-port setters instead use a test-local detached worker that restores on
release or lease expiry, without the shared watchdog's fixed startup delay.
For EthWAN, select a dedicated WAN port using eth_wan_port_ids in the DUT
profile. These are WAN API indexes; do not infer them from interface names.
Every L1-valid WAN-port input runs init, getter snapshot, setter, exact getter
readback, a DUT `ip link` check of the mapped interface (UP, not a brlan*
member) and verified restoration (getter plus Linux baseline). The optional
ETHSW_L2_WAN_PORT_MAP scenarios add bridge-membership expectations on top.
The profile does not supply MaxEthPort; getter upper-bound conformance is
not established by these tests.
WAN-enable cases check HAL status, getter readback and restoration;
they do not independently verify Linux WAN role or physical connectivity.
WAN disable does not portably imply netdev DOWN.
Use out-of-band management: changing EthWAN can interrupt network access.

Dynamic API inputs come exclusively from valid rows of configs/ethsw_hal.json
(or the selected --profile/--ethsw-profile override), just as in L1.
PortId inputs in JSON and scripted cases use configs/profile.yml.
Other API inputs remain static in this file. Hardware setup profiles
provide independent expectations and safe mappings, not dynamic API inputs.
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import re
import shlex
import time
import uuid

import pytest

from framework.core.configuration import get_settings
from framework.raft.execution import _mark_unrecovered, assert_equal, command, emit, field, run, text_field

pytestmark = [pytest.mark.raft, pytest.mark.component("ethsw"), pytest.mark.L2]
DEVICE_PORTS = get_settings().components["ethsw"].options["port_ids"]
PROTECTED_PORTS = tuple(get_settings().components["ethsw"].options.get("protected_port_ids", ()))
ETH_WAN_PORTS = tuple(get_settings().components["ethsw"].options["eth_wan_port_ids"])
PORT_INTERFACES = get_settings().components["ethsw"].options.get("port_interfaces", {})
DEFAULT_PORT = DEVICE_PORTS[0]
API = "CcspHalEthSwSetPortCfg"
SPEEDS = {1: 10, 2: 100, 3: 1000, 4: 2500, 5: 5000, 6: 10000}
DUPLEX = {1: "Half", 2: "Full"}
RATE_BY_SPEED = {speed: rate for rate, speed in SPEEDS.items()}
DUPLEX_BY_NAME = {name: duplex for duplex, name in DUPLEX.items()}
# CCSP_HAL_ETHSW_LINK_STATUS: Up, Down, Disconnected, NA
LINK_STATUS_UP, LINK_STATUS_DOWN, LINK_STATUS_DISCONNECTED, LINK_STATUS_NA = range(4)

# Same enumerations as tests/L1/ethsw/test_ethsw_l1_api.py.
VALID_PORTS = DEVICE_PORTS
LINK_RATES = tuple(range(0, 8))           # LINK_NULL, 10M, 100M, 1G, 2.5G, 5G, 10G, Auto
LINK_AUTO = 7
DUPLEX_MODES = (0, 1, 2)                  # Auto, Half, Full
DUPLEX_AUTO = 0

# Exactly the valid rows of L1 test_04_ethsw_set_port_cfg, in the same order:
# one input varies per sweep; baseline is DEFAULT_PORT / Auto / Auto, and the
# baseline shared between sweeps is executed only once (first occurrence).
VALID_CASES = list(dict.fromkeys([
    *[(port, LINK_AUTO, DUPLEX_AUTO) for port in VALID_PORTS],
    *[(DEFAULT_PORT, rate, DUPLEX_AUTO) for rate in LINK_RATES],
    *[(DEFAULT_PORT, LINK_AUTO, duplex) for duplex in DUPLEX_MODES],
]))


def _set_port_cfg_marks(index, port, rate, duplex):
    """hal_case metadata plus the L1 protected-port skip for forced rate/duplex."""
    marks = [pytest.mark.hal_case(api=API, case_type="valid", case_id=index)]
    if port in PROTECTED_PORTS and (rate != LINK_AUTO or duplex != DUPLEX_AUTO):
        marks.append(pytest.mark.skip(
            reason=f"port {port} is protected (carries the controller link); "
                   f"{API} would cut the SSH session"))
    return marks


def load_mapping(path):
    mapping = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(mapping, dict):
        raise ValueError("Port mapping must be a JSON object")
    for port, name in mapping.items():
        if port not in {str(i) for i in range(1, 19)}:
            raise ValueError(f"Invalid HAL PortId: {port}")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", name):
            raise ValueError(f"Invalid Linux interface for PortId {port}")
    if len(set(mapping.values())) != len(mapping):
        raise ValueError("Map each port to its own physical Linux interface")
    return mapping


def parse_ethtool(output):
    def value(label):
        matches = re.findall(rf"(?m)^[ \t]*{re.escape(label)}:[ \t]*([^\r\n]+)", output)
        assert len(matches) == 1, f"Missing/duplicate ethtool field: {label}"
        return matches[0].strip()

    speed = re.fullmatch(r"(\d+)Mb/s", value("Speed"))
    return {
        "speed": int(speed[1]) if speed else None,
        "duplex": value("Duplex"),
        "autoneg": value("Auto-negotiation"),
        "link": value("Link detected"),
    }


def supported_modes(output):
    match = re.search(
        r"(?ms)^[ \t]*Supported link modes:[ \t]*(.*?)(?=^[ \t]*[A-Za-z][^\n:]*:|\Z)",
        output,
    )
    assert match, "ethtool did not report supported link modes"
    return {(int(speed), duplex) for speed, duplex in
            re.findall(r"(\d+)base[^\s/]*/(Half|Full)", match[1])}


def ethtool(raft_env, interface):
    """Read port-configuration state on the same DUT as the HAL."""
    command = "LC_ALL=C ethtool " + shlex.quote(interface) + " 2>&1"
    emit("COMMAND", command)
    result = raft_env.run_command_result(command, timeout=10)
    emit("RESPONSE", result["output"])
    assert_equal(
        result["returncode"], 0, "DUT ethtool command exit",
        f"DUT ethtool failed for {interface}: {result['output']}",
    )
    return result["output"]


def hal(raft_env, api, **parameters):
    result = run("ethsw", raft_env, api, parameters=parameters)
    assert_equal(result["returncode"], 0, f"{api} CLI exit", str(result))
    assert_equal(field(result["output"], "status"), 0, f"{api} status")
    return result["output"]


def _json(parameters):
    """Compact JSON payload for --json SET inputs (platform convention)."""
    return json.dumps(parameters, separators=(",", ":"))


def hal_set(raft_env, api, **parameters):
    """SET-style HAL call passing its inputs as a single --json payload."""
    result = run("ethsw", raft_env, api, parameters_json=_json(parameters))
    assert_equal(result["returncode"], 0, f"{api} CLI exit", str(result))
    assert_equal(field(result["output"], "status"), 0, f"{api} status")
    return result["output"]


@contextmanager
def dut_restoration(raft_env, api, **saved):
    """Keep execution.py's DUT-local watchdog armed during L2 observations.

    L1 can restore immediately after SET; L2 must first observe the changed
    state. The watchdog therefore waits for a release marker, bounded to
    120 seconds even if pytest or SSH disappears. The framework still owns
    detached execution, restoration-status validation and lost-reply handling.
    No mutation is allowed until the watchdog worker is observed running.
    Only use for short disruptive checks, not the long aging experiment.
    """
    directory = "/tmp/ethsw-l2-guard-" + uuid.uuid4().hex
    quoted = shlex.quote(directory)
    release = shlex.quote(directory + "/release")
    ready = shlex.quote(directory + "/ready")
    wait = (
        f'i=0; while ! test -f {release} && test "$i" -lt 120; '
        'do sleep 1; i=$((i + 1)); done; '
    )
    hold = f"touch {ready} || exit 1; {wait}test -f {release}"
    restore = wait + command("ethsw", api, parameters_json=_json(saved))
    result = raft_env.run_command_result(f"umask 077 && mkdir {quoted}")
    assert_equal(result["returncode"], 0, "L2 restoration guard directory", result["output"])
    restored = False
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(
                raft_env.run_command_with_restore, hold, restore, timeout=180,
            )
            try:
                deadline = time.monotonic() + 20
                while True:
                    if pending.done():
                        pending.result()
                        raise RuntimeError("DUT restoration guard ended before L2 mutation")
                    probe = raft_env.run_command_result(
                        f"test -f {ready}", timeout=5,
                    )
                    if probe["returncode"] == 0:
                        break
                    assert_equal(probe["returncode"], 1, "L2 guard readiness probe", probe["output"])
                    if time.monotonic() >= deadline:
                        raise RuntimeError("DUT restoration guard did not become ready")
                    time.sleep(1)
                emit("RECOVERY", "L2 restoration guard ready; verification window is 120s")
                yield
            finally:
                try:
                    released = raft_env.run_command_result(
                        f"touch {release}", timeout=5,
                    )
                    assert_equal(released["returncode"], 0, "Release L2 restoration guard",
                                 released["output"])
                finally:
                    result = pending.result()
                    # The framework already checked the saved SET's CLI/API status.
                    restored = True
                    assert_equal(result["returncode"], 0, "L2 guard verification window",
                                 "L2 verification exceeded the 120s restoration lease")
    finally:
        if restored:
            cleanup = raft_env.run_command_result(f"rm -rf {quoted}", timeout=5)
            assert_equal(cleanup["returncode"], 0, "L2 restoration guard cleanup", cleanup["output"])
        else:
            emit("RECOVERY", f"L2 guard evidence retained at {directory}", "error")


def get_config(raft_env, port):
    output = hal(raft_env, "CcspHalEthSwGetPortCfg", PortId=port)
    return {"LinkRate": field(output, "link_rate"),
            "DuplexMode": field(output, "duplex_mode")}


def get_status(raft_env, port):
    output = hal(raft_env, "CcspHalEthSwGetPortStatus", PortId=port)
    return {"LinkRate": field(output, "link_rate"),
            "DuplexMode": field(output, "duplex_mode"),
            "LinkStatus": field(output, "link_status")}


@pytest.mark.feature(name="port_status")
@pytest.mark.parametrize("port_id", [
    pytest.param(port, id=f"PortId-{port}", marks=pytest.mark.hal_case(
        api="CcspHalEthSwGetPortStatus", case_type="valid", case_id=index,
    )) for index, port in enumerate(DEVICE_PORTS, 1)
])
def test_get_port_status(raft_env, port_id):
    """Init, read HAL port status, read ethtool on the DUT, then assert.

    1. CcspHalEthSwInit
    2. CcspHalEthSwGetPortStatus(PortId)
    3. `ethtool <mapped interface>` on the DUT
    4. Assert: HAL link status matches "Link detected"; for an up link the
       HAL link rate/duplex equal the ethtool speed/duplex.
    A status of NA has no portable Linux verification rule. No SET is performed.
    """
    # 1. Init
    hal(raft_env, "CcspHalEthSwInit")
    # 2. HAL port status
    status = get_status(raft_env, port_id)
    assert_equal(
        status["LinkRate"] in range(8), True, "reported link-rate enum",
        f"PortId={port_id}: unexpected port status {status}",
    )
    assert_equal(
        status["DuplexMode"] in (0, *DUPLEX), True, "reported duplex enum",
        f"PortId={port_id}: unexpected port status {status}",
    )
    assert_equal(
        status["LinkStatus"] in range(4), True, "reported link-status enum",
        f"PortId={port_id}: unexpected port status {status}",
    )
    if status["LinkStatus"] == LINK_STATUS_NA:
        pytest.skip(f"PortId={port_id}: link status NA has no portable Linux verification rule")
    # 3. Linux command on the DUT
    interface = resolve_interface(raft_env, port_id)
    linux = parse_ethtool(ethtool(raft_env, interface))
    # 4. Assert HAL status against Linux
    up = status["LinkStatus"] == LINK_STATUS_UP
    assert_equal(
        linux["link"], "yes" if up else "no", "HAL link status vs ethtool Link detected",
        f"PortId={port_id} interface={interface}: HAL status={status}, ethtool={linux}",
    )
    if up:
        assert_equal(
            linux["speed"], SPEEDS.get(status["LinkRate"]), "HAL link rate vs ethtool Speed",
            f"PortId={port_id} interface={interface}: HAL status={status}, ethtool={linux}",
        )
        assert_equal(
            linux["duplex"], DUPLEX.get(status["DuplexMode"]), "HAL duplex vs ethtool Duplex",
            f"PortId={port_id} interface={interface}: HAL status={status}, ethtool={linux}",
        )
    emit("ASSERT", {"PortId": port_id, "interface": interface,
                    "status": status, "ethtool": linux}, "passed")


@pytest.mark.feature(name="port_cfg")
@pytest.mark.parametrize("port_id", [
    pytest.param(port, id=f"PortId-{port}", marks=pytest.mark.hal_case(
        api="CcspHalEthSwGetPortCfg", case_type="valid", case_id=index,
    )) for index, port in enumerate(DEVICE_PORTS, 1)
])
def test_get_port_cfg(raft_env, port_id):
    """Compare HAL configuration with ethtool on the mapped DUT interface.

    Fixed values must match the live link. Auto rate requires Linux autoneg
    enabled; negotiated values are taken from the live ethtool speed/duplex
    (HAL port status is verified separately by test_get_port_status).
    A down link or LINK_NULL cannot establish physical configuration agreement.
    No port initialization or SET is performed.
    """
    observed = get_config(raft_env, port_id)
    assert_equal(
        observed["LinkRate"] in range(8), True, "configured link-rate enum",
        f"PortId={port_id}: unexpected configuration {observed}",
    )
    assert_equal(
        observed["DuplexMode"] in (0, *DUPLEX), True, "configured duplex enum",
        f"PortId={port_id}: unexpected configuration {observed}",
    )
    interface = resolve_interface(raft_env, port_id)
    linux = parse_ethtool(ethtool(raft_env, interface))
    assert_equal(
        linux["link"] in ("yes", "no"), True, "DUT Linux link indication",
        f"PortId={port_id} interface={interface}: unexpected ethtool state {linux}",
    )
    if linux["link"] == "no":
        pytest.skip(
            f"PortId={port_id} interface={interface}: link down; "
            "physical speed/duplex verification requires a connected link partner"
        )
    if observed["LinkRate"] == 0:
        pytest.skip("LINK_NULL has no portable Linux speed verification rule")
    verify_linux(
        raft_env, interface, port_id,
        observed["LinkRate"], observed["DuplexMode"],
    )
    assert_equal(
        get_config(raft_env, port_id), observed,
        "HAL configuration unchanged during DUT Linux verification",
    )


def resolve_interface(raft_env, port):
    """Resolve a HAL PortId without running a Linux or DUT command."""
    mapping = get_settings().components["ethsw"].options["port_interfaces"]
    if type(port) is not int or port not in mapping:
        raise ValueError(f"No profile interface mapping for PortId={port!r}")
    interface = mapping[port]
    emit("ASSERT", {"PortId": port, "interface": interface}, "passed")
    return interface


def verify_linux(raft_env, interface, port, rate, duplex, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        observed = parse_ethtool(ethtool(raft_env, interface))
        matches = observed["link"] == "yes"
        if rate == 7 or duplex == 0:
            if rate == 7:
                matches = matches and observed["autoneg"] == "on"
            matches = (
                matches
                and observed["speed"] in SPEEDS.values()
                and observed["duplex"] in DUPLEX.values()
            )
            if rate != 7:
                matches = matches and observed["speed"] == SPEEDS[rate]
            if duplex != 0:
                matches = matches and observed["duplex"] == DUPLEX[duplex]
        else:
            matches = (matches and observed["speed"] == SPEEDS[rate]
                       and observed["duplex"] == DUPLEX[duplex])
        if matches:
            emit("ASSERT", {"interface": interface, "observed": observed}, "passed")
            return
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"PortId={port} interface={interface}: Linux did not converge to "
                f"rate={rate}, duplex={duplex}; last observation={observed}"
            )
        time.sleep(1)


def readback_matches(raft_env, interface, port, desired, observed):
    """True when the GET readback reflects the SET.

    Fixed values must be echoed exactly. For Auto (LinkRate 7 / DuplexMode 0)
    some HALs report the negotiated operational value instead of the Auto
    enum; accept that only when the link is up and the value equals the
    negotiated rate/duplex observed by ethtool on the mapped DUT interface.
    """
    if observed == desired:
        return True
    rate, duplex = desired["LinkRate"], desired["DuplexMode"]
    if rate != 7 and duplex != 0:
        return False
    linux = parse_ethtool(ethtool(raft_env, interface))
    if linux["link"] != "yes":                     # link must be up to negotiate
        return False
    negotiated_rate = RATE_BY_SPEED.get(linux["speed"])
    negotiated_duplex = DUPLEX_BY_NAME.get(linux["duplex"])
    rate_ok = (observed["LinkRate"] == rate if rate != 7 else
               negotiated_rate is not None and observed["LinkRate"] in (7, negotiated_rate))
    duplex_ok = (observed["DuplexMode"] == duplex if duplex != 0 else
                 negotiated_duplex is not None and observed["DuplexMode"] in (0, negotiated_duplex))
    if rate_ok and duplex_ok:
        emit("VERIFICATION", {
            "PortId": port, "requested": desired, "readback": observed,
            "negotiated": {"LinkRate": negotiated_rate, "DuplexMode": negotiated_duplex},
            "scope": "Auto request accepted via negotiated value matching DUT ethtool",
        })
    return rate_ok and duplex_ok


def exercise(raft_env, interface, port, rate, duplex):
    """init -> GetPortCfg -> SetPortCfg -> GET == SET -> GET vs DUT ethtool.

    1. CcspHalEthSwInit must succeed.
    2. CcspHalEthSwGetPortCfg snapshots the original configuration.
    3. CcspHalEthSwSetPortCfg(PortId, LinkRate, DuplexMode) must succeed.
    4. CcspHalEthSwGetPortCfg must read back the SET values (exactly, or the
       negotiated value for an Auto request as documented in readback_matches).
    5. `ethtool <mapped interface>` on the DUT must agree with the GET
       readback: fixed rate/duplex must equal the ethtool Speed/Duplex, an
       Auto rate requires autoneg on with a negotiated speed/duplex. When
       the port has no link partner ethtool reports Speed/Duplex Unknown,
       so this step is reported as unverifiable (the case is marked
       skipped only after step 6 has completed).
    6. The watchdog restores the original configuration; the getter must
       read it back.
    """
    hal(raft_env, "CcspHalEthSwInit")
    saved = get_config(raft_env, port)
    emit("VERIFICATION", {"PortId": port, "interface": interface, "original": saved})
    desired = {"LinkRate": rate, "DuplexMode": duplex}
    linux_unverified = None
    try:
        with dut_restoration(raft_env, API, PortId=port, **saved):
            hal_set(raft_env, API, PortId=port, **desired)
            deadline = time.monotonic() + 30
            while True:
                observed = get_config(raft_env, port)
                matched = readback_matches(raft_env, interface, port, desired, observed)
                if matched or time.monotonic() >= deadline:
                    assert_equal(
                        matched, True, "configured HAL readback",
                        f"PortId={port}: expected configuration={desired} "
                        f"(or negotiated value for Auto); last GET configuration={observed}",
                    )
                    break
                time.sleep(1)
            emit("ASSERT", {"PortId": port, "set": desired, "get": observed}, "passed")
            # Compare the GET readback (not the requested value) with Linux.
            linux = parse_ethtool(ethtool(raft_env, interface))
            if linux["link"] == "yes":
                verify_linux(raft_env, interface, port,
                             observed["LinkRate"], observed["DuplexMode"])
                emit("ASSERT", {"PortId": port, "interface": interface, "get": observed,
                                "linux": "ethtool agrees with GET readback"}, "passed")
            else:
                linux_unverified = (f"PortId={port} interface={interface}: link down; "
                                    "ethtool reports Speed/Duplex Unknown without a "
                                    "connected link partner")
                emit("VERIFICATION", {"PortId": port, "interface": interface,
                                      "get": observed, "linux": linux,
                                      "note": linux_unverified})
    finally:
        assert_equal(get_config(raft_env, port), saved, "restored HAL configuration")
    if linux_unverified:
        pytest.skip(linux_unverified)


@pytest.mark.feature(name="port_cfg")
@pytest.mark.parametrize(
    "port_id, link_rate, duplex_mode",
    [pytest.param(*row, marks=_set_port_cfg_marks(index, *row))
     for index, row in enumerate(VALID_CASES, 1)],
)
def test_set_port_cfg(raft_env, port_id, link_rate, duplex_mode):
    """Same valid inputs as L1 test_04_ethsw_set_port_cfg (VALID_CASES)."""
    if link_rate == 0:
        pytest.skip("LINK_NULL has no portable Linux (ethtool) speed verification rule")
    interface = resolve_interface(raft_env, port_id)
    exercise(raft_env, interface, port_id, link_rate, duplex_mode)


ADMIN_API = "CcspHalEthSwSetPortAdminStatus"
ADMIN_UP, ADMIN_DOWN = 0, 1
# Match L1 valid inputs exactly: both statuses for Ethernet ports, and
# status 1 (the current L1 ADMIN_UP value) for other supported port types.
ADMIN_VALID_CASES = [
    *[(port, status) for port in DEVICE_PORTS if 1 <= port <= 8
      for status in (0, 1)],
    *[(port, 1) for port in DEVICE_PORTS if 9 <= port <= 18],
]


def get_admin(raft_env, port):
    output = hal(raft_env, "CcspHalEthSwGetPortAdminStatus", PortId=port)
    return field(output, "admin_status")


def _admin_marks(index, port, status):
    """hal_case metadata plus the L1 protected-port skip for AdminDown/AdminTest."""
    marks = [pytest.mark.hal_case(api=ADMIN_API, case_type="valid", case_id=index)]
    if port in PROTECTED_PORTS and status != ADMIN_UP:
        marks.append(pytest.mark.skip(
            reason=f"port {port} is protected (carries the controller link); "
                   f"{ADMIN_API} would cut the SSH session"))
    return marks


def _wan_port_marks(index, port):
    """hal_case metadata plus the L1 protected-port skip for the WAN-port setter."""
    marks = [pytest.mark.hal_case(api=WAN_PORT_API, case_type="valid", case_id=index)]
    if port in PROTECTED_PORTS:
        marks.append(pytest.mark.skip(
            reason=f"port {port} is protected (carries the controller link); "
                   f"{WAN_PORT_API} would cut the SSH session"))
    return marks


def linux_command(raft_env, command):
    """Run Linux checks and trusted profile commands only on the DUT."""
    return dut_linux_command(raft_env, command)


def read_admin_linux(raft_env, interface):
    name = shlex.quote(interface)
    command = f"LC_ALL=C ip -j link show dev {name}"
    output = linux_command(raft_env, command)
    devices = json.loads(output)
    assert isinstance(devices, list) and len(devices) == 1, "Expected one Linux interface"
    device = devices[0]
    assert device.get("ifname") == interface, "Unexpected Linux interface returned"
    flags = device.get("flags")
    assert isinstance(flags, list) and all(isinstance(flag, str) for flag in flags), "Missing interface flags"
    return {"admin_up": "UP" in flags, "flags": flags}


def verify_admin_linux(raft_env, interface, status, timeout=30):
    assert status in (ADMIN_UP, ADMIN_DOWN), "No portable AdminTest verification"
    deadline = time.monotonic() + timeout
    while True:
        observed = read_admin_linux(raft_env, interface)
        # The UP flag is administrative state; carrier/operstate may differ.
        matches = observed["admin_up"] == (status == ADMIN_UP)
        if matches:
            emit("ASSERT", {"interface": interface, "AdminStatus": status,
                            "observed": observed}, "passed")
            return
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"{interface}: Linux did not converge to AdminStatus={status}; "
                f"last observation={observed}"
            )
        time.sleep(1)


def exercise_admin(raft_env, interface, port, status):
    hal(raft_env, "CcspHalEthSwInit")
    saved = get_admin(raft_env, port)
    if saved not in (ADMIN_UP, ADMIN_DOWN):
        pytest.skip("Original admin state has no portable Linux restoration check")
    verify_admin_linux(raft_env, interface, saved)
    try:
        with dut_restoration(raft_env, ADMIN_API, PortId=port, AdminStatus=saved):
            hal_set(raft_env, ADMIN_API, PortId=port, AdminStatus=status)
            assert_equal(get_admin(raft_env, port), status, "configured HAL admin readback")
            verify_admin_linux(raft_env, interface, status)
    finally:
        assert_equal(get_admin(raft_env, port), saved, "restored HAL admin readback")
        verify_admin_linux(raft_env, interface, saved)


@pytest.mark.feature(name="port_admin_status")
@pytest.mark.parametrize(
    "port_id, admin_status",
    [pytest.param(*row, marks=_admin_marks(index, *row))
     for index, row in enumerate(ADMIN_VALID_CASES, 1)],
)
def test_set_port_admin_status(raft_env, port_id, admin_status):
    path = os.environ.get("ETHSW_L2_PORT_MAP")
    mapping = load_mapping(path) if path else None
    if mapping is not None and str(port_id) not in mapping:
        pytest.skip(f"No physical Linux interface mapping for PortId={port_id}")
    interface = resolve_interface(raft_env, port_id)
    if mapping is not None:
        assert_equal(interface, mapping[str(port_id)], "profile interface mapping")
    exercise_admin(raft_env, interface, port_id, admin_status)


WAN_ENABLE_API = "CcspHalExtSw_setEthWanEnable"


def get_wan_enable(raft_env):
    output = hal(raft_env, "CcspHalExtSw_getEthWanEnable")
    enabled = field(output, "enable")
    assert enabled in (0, 1), f"Invalid EthWAN enable value: {enabled}"
    return enabled


@contextmanager
def wan_interface_precondition(raft_env):
    """Stage the profile WAN interface for WAN mode before setEthWanEnable.

    On HUB6 the EthWAN enable flag is only committed once the WAN port's
    interface has been configured for WAN mode (CcspHalExtSw_ethPortConfigure
    WanMode=1); without it the setter reports success but the getter keeps
    the old value. Unlike wan_port_precondition this does not touch the
    enable flag itself, so the flag snapshot/readback remains meaningful.
    The interface's original role (inferred from its DUT Linux baseline) is
    restored afterwards and the Linux baseline is re-verified.
    """
    port, interface = profile_wan_port()
    baseline = read_wan_interface_linux(raft_env, interface)
    original_mode = wan_mode_of(baseline)
    emit("VERIFICATION", {
        "precondition": WAN_CONFIGURE_API, "profile_wan_port": port,
        "interface": interface, "linux_baseline": baseline,
        "original_wan_mode": original_mode, "WanMode": 1,
    })
    configured = run("ethsw", raft_env, WAN_CONFIGURE_API,
                     parameters_json=_json({"ifname": interface, "WanMode": 1}))
    if field(configured["output"], "status") != 0:
        emit("RECOVERY", f"precondition ethPortConfigure({interface}, WanMode=1) failed: "
                         f"{configured['output']}", "warning")
    try:
        yield
    finally:
        if original_mode != 1:
            restored = run("ethsw", raft_env, WAN_CONFIGURE_API,
                           parameters_json=_json({"ifname": interface,
                                                  "WanMode": original_mode}))
            if field(restored["output"], "status") != 0:
                emit("RECOVERY", f"Failed to restore {interface} WanMode="
                                 f"{original_mode}: {restored['output']}", "warning")
        verify_wan_interface_baseline_linux(raft_env, interface, baseline)


def exercise_wan_enable(raft_env, flag):
    hal(raft_env, "CcspHalEthSwInit")
    saved = get_wan_enable(raft_env)
    emit("VERIFICATION", {
        "api": WAN_ENABLE_API,
        "Flag": flag,
        "scope": "ethPortConfigure(WanMode=1) precondition, HAL status, getter "
                 "readback and original-state restoration only",
        "independent_linux_wan_role_verified": False,
    })
    try:
        with wan_interface_precondition(raft_env), \
                dut_restoration(raft_env, WAN_ENABLE_API, Flag=saved):
            hal_set(raft_env, WAN_ENABLE_API, Flag=flag)
            assert_equal(get_wan_enable(raft_env), flag,
                         f"configured EthWAN HAL readback (Flag={flag})")
    finally:
        assert_equal(get_wan_enable(raft_env), saved, "restored EthWAN HAL readback")


@pytest.mark.feature(name="ethwan_enable")
@pytest.mark.parametrize("flag", [
    pytest.param(flag, id=f"Flag-{flag}", marks=pytest.mark.hal_case(
        api=WAN_ENABLE_API, case_type="valid", case_id=index,
    )) for index, flag in enumerate((1, 0), 1)
])
def test_set_eth_wan_enable(raft_env, flag):
    """Cover both valid L1 flags with HAL readback, not Linux role verification."""
    exercise_wan_enable(raft_env, flag)


WAN_PORT_API = "CcspHalExtSw_setEthWanPort"
WAN_CONFIGURE_API = "CcspHalExtSw_ethPortConfigure"


@contextmanager
def restore_wan_enable(raft_env):
    """L1 restore_fields equivalent: snapshot the EthWAN enable flag, restore it after."""
    saved = get_wan_enable(raft_env)
    try:
        yield saved
    finally:
        if get_wan_enable(raft_env) != saved:
            restored = run("ethsw", raft_env, WAN_ENABLE_API,
                           parameters_json=_json({"Flag": saved}))
            if field(restored["output"], "status") != 0:
                emit("RECOVERY", f"Failed to restore EthWAN enable {saved}: "
                                 f"{restored['output']}", "warning")
            assert_equal(get_wan_enable(raft_env), saved, "restored EthWAN enable readback")


@contextmanager
def restore_wan_port(raft_env):
    """L1 _restore_wan_port: restore the EthWAN port only when it changed.

    CcspHalExtSw_getEthWanPort may report a port the setter rejects (HUB6
    reports 1 while only eth_wan_port_ids are accepted). Restore the snapshot
    when it is an accepted port, otherwise fall back to the first accepted
    port; a rejected restore setter is reported as a warning.
    """
    original = get_wan_port(raft_env)
    test_error = None
    try:
        yield original
    except Exception as error:
        test_error = error
        raise
    finally:
        try:
            current = run("ethsw", raft_env, "CcspHalExtSw_getEthWanPort")
            changed = (field(current["output"], "status") != 0
                       or field(current["output"], "port") != original)
            if changed:
                target = original if original in ETH_WAN_PORTS else ETH_WAN_PORTS[0]
                restored = run("ethsw", raft_env, WAN_PORT_API,
                               parameters_json=_json({"Port": target}))
                if field(restored["output"], "status") != 0:
                    emit("RECOVERY", f"Failed to restore WAN port {target}: "
                                     f"{restored['output']}", "warning")
        except Exception as cleanup_error:
            if test_error is not None:
                raise cleanup_error from test_error
            raise


@contextmanager
def restore_wan_state(raft_env):
    """L1 _restore_wan_state: restore EthWAN enable flag and port after the block."""
    with restore_wan_enable(raft_env):
        with restore_wan_port(raft_env):
            yield


@contextmanager
def wan_port_precondition(raft_env, port):
    """L1 _wan_port_precondition: state CcspHalExtSw_setEthWanPort needs on HUB6.

    setEthWanPort(<eth_wan_port_ids>) only succeeds after the port's interface
    has been configured for WAN mode (CcspHalExtSw_ethPortConfigure) and EthWAN
    has been enabled (CcspHalExtSw_setEthWanEnable). The interface is put back
    to LAN mode afterwards; enable flag and port are restored by the enclosing
    restore_wan_state.
    """
    ifname = PORT_INTERFACES.get(port)
    if ifname is not None:
        configured = run("ethsw", raft_env, WAN_CONFIGURE_API,
                         parameters_json=_json({"ifname": ifname, "WanMode": 1}))
        if field(configured["output"], "status") != 0:
            emit("RECOVERY", f"precondition ethPortConfigure({ifname}, WanMode=1) failed: "
                             f"{configured['output']}", "warning")
    enabled = run("ethsw", raft_env, WAN_ENABLE_API, parameters_json=_json({"Flag": 1}))
    if field(enabled["output"], "status") != 0:
        emit("RECOVERY", f"precondition setEthWanEnable(1) failed: {enabled['output']}",
             "warning")
    try:
        yield
    finally:
        if ifname is not None:
            run("ethsw", raft_env, WAN_CONFIGURE_API,
                parameters_json=_json({"ifname": ifname, "WanMode": 0}))


def get_wan_port(raft_env):
    """Read a WAN API index, without assuming it is a general HAL PortId.

    The topology does not declare MaxEthPort, so only UINT representation can
    be checked here. Device-specific upper-bound conformance is not claimed.
    """
    port = field(hal(raft_env, "CcspHalExtSw_getEthWanPort"), "port")
    assert_equal(0 <= port <= 0xFFFFFFFF, True, "EthWAN port is a UINT")
    return port


@pytest.mark.feature(name="ethwan_port")
@pytest.mark.hal_case(api="CcspHalExtSw_getEthWanPort", case_type="valid", case_id=1)
def test_get_eth_wan_port(raft_env):
    """Exercise L1's valid output-pointer case without initializing or setting."""
    get_wan_port(raft_env)


@contextmanager
def wan_port_restoration(raft_env, saved):
    """Arm one DUT-local rollback before SET; release immediately after checks.

    This WAN-only worker avoids the shared watchdog's fixed 182-second delay.
    It also restores after 120 seconds if the controller disappears. Never
    retry an ambiguous launch or replay a failed setter. Recovery is judged
    by getter readback of the saved port; a restore setter the HAL rejects
    is reported as a warning only when that readback matches.
    """
    directory = "/tmp/ethsw-l2-wan-" + uuid.uuid4().hex
    quoted = shlex.quote(directory)
    # L1 rule: restore the snapshot only when the HAL accepts it, else the
    # first accepted WAN port (HUB6 reports port 1 but rejects Port=1).
    target = saved if saved in ETH_WAN_PORTS else ETH_WAN_PORTS[0]
    restore = command("ethsw", WAN_PORT_API, parameters_json=_json({"Port": target}))
    worker = (
        "touch ready || exit 1; i=0; "
        'while ! test -f release && test "$i" -lt 120; '
        'do sleep 1; i=$((i + 1)); done; '
        "test -f release; echo $? >lease.rc; "
        f"sh -c {shlex.quote(restore)} >restore.out 2>&1; "
        "echo $? >restore.rc; touch done"
    )
    launch = (
        f"umask 077; command -v nohup >/dev/null && mkdir {quoted} && "
        f"cd {quoted} && "
        f"{{ nohup sh -c {shlex.quote(worker)} </dev/null >worker.out 2>&1 & }}"
    )
    primary = None
    completed = False
    try:
        result = raft_env.run_command_result(launch)
        assert_equal(result["returncode"], 0, "WAN rollback launch", result["output"])
        deadline = time.monotonic() + 20
        while True:
            result = raft_env.run_command_result(
                f"cd {quoted} && test -f ready && ! test -f done", timeout=5,
            )
            if result["returncode"] == 0:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("WAN rollback worker did not become ready; no SET issued")
            time.sleep(1)
        emit("RECOVERY", "WAN rollback armed; verification lease is 120s")
        yield
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            # A launch acknowledgement may have been lost. Release/probe the
            # same directory, never start a second worker.
            result = raft_env.run_command_result(f"touch {quoted}/release", timeout=5)
            assert_equal(result["returncode"], 0, "Release WAN rollback", result["output"])
            deadline = time.monotonic() + 150
            while True:
                result = raft_env.run_command_result(
                    f"cd {quoted} && test -f done && "
                    "printf 'lease: ' && cat lease.rc && "
                    "printf 'restore_exit: ' && cat restore.rc && cat restore.out",
                    timeout=10,
                )
                if result["returncode"] == 0:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("WAN rollback could not be verified")
                time.sleep(1)
            emit("RECOVERY", result["output"])
            # The DUT state is the recovery evidence. The rollback replays the
            # same setter, which the HAL may reject even for the original value
            # (observed on HUB6: Port=1 rejected while the getter still reads 1).
            # A matching getter readback proves recovery; a rejected restore
            # setter is then reported, not treated as an unrecovered DUT.
            assert_equal(get_wan_port(raft_env), saved, "restored EthWAN port readback")
            restore_exit = field(result["output"], "restore_exit")
            restore_status = (field(result["output"], "status")
                              if re.search(r"(?m)^status:", result["output"]) else None)
            if restore_exit != 0 or restore_status != 0:
                emit("RECOVERY", {
                    "note": "WAN rollback setter rejected; original port verified "
                            "unchanged by getter readback",
                    "restore_exit": restore_exit, "restore_status": restore_status,
                    "saved_port": saved,
                }, "warning")
            assert_equal(field(result["output"], "lease"), 0, "WAN verification lease")
            completed = True
        except BaseException as cleanup_error:
            _mark_unrecovered("Ethernet-switch rollback unverified; inspect " + directory)
            emit("RECOVERY", f"WAN rollback unverified; evidence: {directory}: {cleanup_error}",
                 "error")
            if primary is not None:
                # Keep the original API assertion as the final error while
                # retaining the cleanup failure as its explicit cause.
                raise primary from cleanup_error
            raise
        finally:
            if completed:
                try:
                    result = raft_env.run_command_result(
                        f"rm -f {quoted}/ready {quoted}/release {quoted}/lease.rc "
                        f"{quoted}/restore.rc {quoted}/restore.out {quoted}/done "
                        f"{quoted}/worker.out && rmdir {quoted}", timeout=5,
                    )
                    if result["returncode"] != 0:
                        raise RuntimeError(result["output"])
                except Exception:
                    emit("RECOVERY", f"WAN evidence cleanup failed: {directory}", "warning")


def load_wan_port_mapping(path):
    """Read approved zero-based EthWAN ports, not general HAL PortId enums.

    ETHSW_L2_WAN_PORT_MAP names a controller-side JSON file, for example:
    {"0": {"interface": "eth0", "wan_master": null, "lan_master": "brlan0"},
     "2": {"interface": "eth2", "wan_master": null, "lan_master": "brlan0"}}
    Names and memberships must be confirmed on the actual platform.
    null means unbridged. Include the original WAN port for safe restoration.
    Only include supported dedicated test ports; never management ports.
    """
    mapping = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError("WAN port mapping must be a nonempty JSON object")
    name_pattern = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}"
    names = []
    for port, entry in mapping.items():
        if port not in {str(i) for i in range(20)}:
            raise ValueError(f"Invalid EthWAN test port: {port}")
        if not isinstance(entry, dict) or set(entry) != {"interface", "wan_master", "lan_master"}:
            raise ValueError(f"Port {port} requires interface, wan_master and lan_master")
        name = entry["interface"]
        if not isinstance(name, str) or not re.fullmatch(name_pattern, name):
            raise ValueError(f"Invalid interface for EthWAN port {port}")
        for key in ("wan_master", "lan_master"):
            master = entry[key]
            if master is not None and (
                not isinstance(master, str) or not re.fullmatch(name_pattern, master)
                or master == name
            ):
                raise ValueError(f"Invalid {key} for EthWAN port {port}")
        if entry["wan_master"] == entry["lan_master"]:
            raise ValueError(f"Port {port} needs distinguishable WAN/LAN bridge membership")
        names.append(name)
    if len(set(names)) != len(names):
        raise ValueError("Each EthWAN port must map to a distinct Linux interface")
    return mapping


def dut_linux_command(raft_env, command):
    """Read Linux state on the DUT, never in the controller's namespace."""
    emit("COMMAND", command)
    result = raft_env.run_command_result(command, timeout=10)
    emit("RESPONSE", result["output"])
    assert_equal(result["returncode"], 0, "DUT Linux command exit", result["output"])
    return result["output"]


def read_wan_port_linux(raft_env, mapping):
    """Read WAN membership and administrative state from the HAL's DUT."""
    bridges = json.loads(dut_linux_command(raft_env, "LC_ALL=C bridge -j link show"))
    assert isinstance(bridges, list) and all(isinstance(row, dict) for row in bridges), \
        "Expected bridge link JSON array"
    observed = {}
    for entry in mapping.values():
        name = entry["interface"]
        devices = json.loads(dut_linux_command(
            raft_env, "LC_ALL=C ip -j link show dev " + shlex.quote(name),
        ))
        assert isinstance(devices, list) and len(devices) == 1, "Expected one Linux interface"
        device = devices[0]
        assert isinstance(device, dict) and device.get("ifname") == name, \
            "Unexpected WAN interface returned"
        flags = device.get("flags")
        assert isinstance(flags, list) and all(isinstance(flag, str) for flag in flags), \
            "Missing WAN interface flags"
        members = [row for row in bridges if row.get("ifname") == name]
        assert len(members) <= 1, f"Duplicate bridge entry for {name}"
        observed[name] = {
            "master": device.get("master"),
            "bridge_master": members[0].get("master") if members else None,
            "admin_up": "UP" in flags,
        }
    return observed


def verify_wan_port_linux(raft_env, mapping, port, baseline=None, timeout=30):
    deadline = time.monotonic() + timeout
    while True:
        observed = read_wan_port_linux(raft_env, mapping)
        if baseline is not None:
            matches = observed == baseline
        else:
            matches = all(
                observed[entry["interface"]]["master"] == entry[
                    "wan_master" if key == str(port) else "lan_master"
                ]
                and observed[entry["interface"]]["bridge_master"] == entry[
                    "wan_master" if key == str(port) else "lan_master"
                ]
                for key, entry in mapping.items()
            )
        if matches:
            emit("ASSERT", {"wan_port": port, "interfaces": observed}, "passed")
            return observed
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"WAN port {port}: Linux mapping did not converge; observed={observed}"
            )
        time.sleep(1)


def exercise_wan_port(raft_env, mapping, port):
    hal(raft_env, "CcspHalEthSwInit")
    with restore_wan_state(raft_env):
        saved = get_wan_port(raft_env)
        if str(saved) not in mapping:
            pytest.skip("Original WAN port must be included in ETHSW_L2_WAN_PORT_MAP")
        if get_wan_enable(raft_env) != 1:
            pytest.skip("EthWAN must already be enabled to verify active Linux port mapping")
        before = verify_wan_port_linux(raft_env, mapping, saved)
        with wan_port_precondition(raft_env, port):
            with wan_port_restoration(raft_env, saved):
                hal_set(raft_env, WAN_PORT_API, Port=port)
                assert_equal(
                    get_wan_port(raft_env), port, "configured EthWAN port readback",
                )
                verify_wan_port_linux(raft_env, mapping, port)
        verify_wan_port_linux(raft_env, mapping, saved, baseline=before)


def exercise_fixed_wan_port(raft_env, port):
    """Init -> get -> set -> get -> Linux check -> restoration -> get/Linux check.

    1. CcspHalEthSwInit must succeed.
    2. CcspHalExtSw_getEthWanPort snapshots the original port; the Linux
       state of the mapped interfaces is snapshotted as the baseline.
    3. CcspHalExtSw_setEthWanPort(Port) must succeed.
    4. CcspHalExtSw_getEthWanPort must read back exactly Port.
    5. On the DUT, `ip -j link show dev <port_interfaces[Port]>` must show
       the interface present, administratively UP and not enslaved to a
       LAN bridge (brlan*): the Linux result must agree with the set/get value.
    6. The rollback worker restores the original port; the getter must read
       it back and the Linux state must return to the baseline.
    """
    hal(raft_env, "CcspHalEthSwInit")
    with restore_wan_state(raft_env):
        saved = get_wan_port(raft_env)
        interface = wan_port_interface(port)
        assert_equal(interface is not None, True, "profile interface for EthWAN port",
                     f"Port={port} has no ethsw.port_interfaces entry in the profile")
        emit("VERIFICATION", {
            "api": WAN_PORT_API, "profile_wan_port": port, "interface": interface,
            "original_wan_port": saved,
            "scope": "init, getter snapshot, setter status, exact getter readback, "
                     "DUT Linux interface role, verified restoration",
        })
        baseline = {}
        for name in dict.fromkeys((interface, wan_port_interface(saved))):
            if name is not None:
                baseline[name] = read_wan_interface_linux(raft_env, name)
        emit("VERIFICATION", {"linux_baseline": baseline})
        with wan_port_precondition(raft_env, port):
            with wan_port_restoration(raft_env, saved):
                hal_set(raft_env, WAN_PORT_API, Port=port)
                configured = get_wan_port(raft_env)
                assert_equal(configured, port, "configured EthWAN port readback")
                linux = verify_wan_port_role_linux(raft_env, port)
                emit("ASSERT", {"set": port, "get": configured, "interface": interface,
                                "linux": linux}, "passed")
        # Getter restoration is asserted inside wan_port_restoration.
        for name, state in baseline.items():
            verify_wan_interface_baseline_linux(raft_env, name, state)


LAN_BRIDGE_PREFIX = "brlan"
OVS_DATAPATH = "ovs-system"


def wan_port_interface(port):
    """Linux interface of a WAN API index via profile port_interfaces, else None."""
    mapping = get_settings().components["ethsw"].options["port_interfaces"]
    return mapping.get(port)


def read_wan_interface_linux(raft_env, interface):
    """Read one interface's master/admin/operational state on the DUT."""
    devices = json.loads(dut_linux_command(
        raft_env, "LC_ALL=C ip -j link show dev " + shlex.quote(interface),
    ))
    assert isinstance(devices, list) and len(devices) == 1, "Expected one Linux interface"
    device = devices[0]
    assert isinstance(device, dict) and device.get("ifname") == interface, \
        "Unexpected Linux interface returned"
    flags = device.get("flags")
    assert isinstance(flags, list) and all(isinstance(flag, str) for flag in flags), \
        "Missing Linux interface flags"
    master = device.get("master")
    if master == OVS_DATAPATH:
        # ovs-system is the OVS datapath, not the logical bridge; ask OVS
        # which bridge (for example brlan0) the port actually belongs to.
        bridge = dut_linux_command(
            raft_env,
            "ovs-vsctl iface-to-br " + shlex.quote(interface) + " 2>/dev/null || true",
        ).strip()
        master = bridge or master
    return {"master": master, "admin_up": "UP" in flags,
            "operstate": device.get("operstate")}


def verify_wan_port_role_linux(raft_env, port, timeout=30):
    """Assert Linux shows the selected WAN port's interface in a WAN role.

    The interface must exist, be administratively UP and not be a member of
    a LAN bridge (brlan*). Carrier is not required: a WAN cable need not be
    connected to select the port.
    """
    interface = wan_port_interface(port)
    deadline = time.monotonic() + timeout
    while True:
        observed = read_wan_interface_linux(raft_env, interface)
        lan_member = str(observed["master"] or "").startswith(LAN_BRIDGE_PREFIX)
        if observed["admin_up"] and not lan_member:
            emit("ASSERT", {"wan_port": port, "interface": interface,
                            "observed": observed}, "passed")
            return observed
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"EthWAN port {port} ({interface}): Linux did not show a WAN role "
                f"(expected UP and not a {LAN_BRIDGE_PREFIX}* member); "
                f"last observation={observed}"
            )
        time.sleep(1)


def verify_wan_interface_baseline_linux(raft_env, interface, baseline, timeout=30):
    """Assert an interface's Linux state returned to its pre-test baseline."""
    deadline = time.monotonic() + timeout
    while True:
        observed = read_wan_interface_linux(raft_env, interface)
        if observed == baseline:
            emit("ASSERT", {"interface": interface, "restored_linux": observed}, "passed")
            return
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"{interface}: Linux state did not return to baseline {baseline}; "
                f"last observation={observed}"
            )
        time.sleep(1)


@pytest.mark.feature(name="ethwan_port")
@pytest.mark.requires_apis("CcspHalExtSw_getEthWanPort")
@pytest.mark.parametrize("port_id", [
    pytest.param(port, marks=_wan_port_marks(index, port))
    for index, port in enumerate(ETH_WAN_PORTS, 1)
])
def test_set_eth_wan_port(raft_env, port_id):
    """init -> get -> set -> get -> DUT Linux check -> restoration -> get/Linux.

    Profile values are WAN API indexes, not inferred Linux interface numbers.
    A rejected configured-valid input remains a failure, never an alias/skip.
    """
    exercise_fixed_wan_port(raft_env, port_id)


@pytest.mark.feature(name="ethwan_port_linux_role")
@pytest.mark.requires_apis("CcspHalExtSw_getEthWanPort", "CcspHalExtSw_getEthWanEnable")
@pytest.mark.parametrize("port_id", [
    pytest.param(port, marks=_wan_port_marks(index, port))
    for index, port in enumerate(ETH_WAN_PORTS, 1)
])
def test_set_eth_wan_port_linux_role(raft_env, port_id):
    """Optional platform integration checks, separate from baseline coverage."""
    path = os.environ.get("ETHSW_L2_WAN_PORT_MAP")
    if not path:
        pytest.skip("Set ETHSW_L2_WAN_PORT_MAP to approved WAN port/interface/bridge expectations")
    mapping = load_wan_port_mapping(path)
    if str(port_id) not in mapping:
        pytest.skip(f"EthWAN port {port_id} is not approved for this platform")
    exercise_wan_port(raft_env, mapping, port_id)


WAN_LINK_API = "GWP_GetEthWanLinkStatus"


def verify_wan_link(raft_env, interface, timeout=30):
    """Compare the HAL with current DUT carrier state, without changing it."""
    deadline = time.monotonic() + timeout
    while True:
        # Adapter status is call success; link_status is the HAL return value.
        status = field(hal(raft_env, WAN_LINK_API), "link_status")
        assert status in (-1, 0, 1), f"EthWAN link status is out of contract: {status}"
        command = "LC_ALL=C ip -j link show dev " + shlex.quote(interface)
        emit("COMMAND", command)
        result = raft_env.run_command_result(command, timeout=10)
        emit("RESPONSE", result["output"])
        assert_equal(result["returncode"], 0, "DUT Linux command exit", result["output"])
        devices = json.loads(result["output"])
        assert isinstance(devices, list) and len(devices) == 1, "Expected one WAN interface"
        device = devices[0]
        assert isinstance(device, dict) and device.get("ifname") == interface, \
            "Unexpected WAN interface returned"
        flags = device.get("flags")
        assert isinstance(flags, list) and all(isinstance(flag, str) for flag in flags), \
            "Missing WAN interface flags"
        operstate = device.get("operstate")
        if ("UP" in flags and "LOWER_UP" in flags
                and "NO-CARRIER" not in flags and operstate == "UP"):
            expected = 1
        elif "LOWER_UP" not in flags and operstate == "DOWN":
            # Current-state verification includes administratively down devices.
            # This does not claim that the cable is physically disconnected.
            expected = 0
        else:
            expected = None
        observed = {
            "link_status": status, "flags": flags, "operstate": device.get("operstate"),
            "dut_expected_link_status": expected,
        }
        if expected is not None and status == expected:
            emit("ASSERT", {"interface": interface, **observed}, "passed")
            return
        if time.monotonic() >= deadline:
            if status == -1:
                raise AssertionError(
                    f"{interface}: {WAN_LINK_API} kept returning -1 (HAL could not read "
                    f"the EthWAN link state) while Linux reports {observed}"
                )
            raise AssertionError(
                f"{interface}: HAL link did not match a definite DUT Linux carrier state; "
                f"last observation={observed}"
            )
        time.sleep(1)


def profile_wan_port():
    """EthWAN PortId and Linux interface from the DUT profile (eth_wan_port_ids)."""
    options = get_settings().components["ethsw"].options
    port = options["eth_wan_port_ids"][0]
    return port, options["port_interfaces"][port]


@pytest.mark.feature(name="ethwan_link_status")
@pytest.mark.hal_case(api=WAN_LINK_API, case_type="valid", case_id=1)
def test_get_eth_wan_link_status(raft_env):
    """Compare the API link result with Linux on the profile WAN interface.

    The EthWAN interface comes from the DUT profile (eth_wan_port_ids ->
    port_interfaces, eth4 on HUB6). By default this test does not initialize
    the switch, select a WAN port or change DUT configuration. A HAL read
    error (-1) remains a failure, not a Linux link-down result (0).

    When the DUT profile sets ethwan_link_precondition: true, the HAL only
    reports the EthWAN link once EthWAN is active, so the test first stages
    the profile WAN port (ethPortConfigure WanMode=1, setEthWanEnable(1),
    setEthWanPort(<profile port>)) and restores the original enable flag,
    port and interface mode afterwards. That path is a global WAN write and
    therefore also needs wan_writes_approved and a non-protected WAN port.
    EthWAN must read back enabled. The port selection is best-effort: when
    the HAL keeps reporting another port (HUB6 accepts setEthWanPort(4) but
    still reports 1), a RECOVERY warning is emitted and the link is compared
    against the interface mapped to the port the HAL actually reports.
    """
    port, interface = profile_wan_port()
    options = get_settings().components["ethsw"].options
    if not options["ethwan_link_precondition"]:
        emit("VERIFICATION", {"profile_wan_port": port, "profile_interface": interface,
                              "scope": "Read-only API versus DUT Linux link state"})
        verify_wan_link(raft_env, interface)
        return
    if not options["wan_writes_approved"]:
        pytest.skip("ethwan_link_precondition needs wan_writes_approved in the DUT profile")
    if port in PROTECTED_PORTS:
        pytest.skip("The configured WAN port is a protected management port")
    emit("VERIFICATION", {
        "profile_wan_port": port, "profile_interface": interface,
        "precondition": [WAN_CONFIGURE_API, WAN_ENABLE_API, WAN_PORT_API],
        "scope": "API versus DUT Linux link state with EthWAN staged on the "
                 "profile WAN port; enable flag, port and interface mode restored",
    })
    hal(raft_env, "CcspHalEthSwInit")
    with restore_wan_state(raft_env):
        with wan_port_precondition(raft_env, port):
            hal_set(raft_env, WAN_PORT_API, Port=port)
            assert_equal(get_wan_enable(raft_env), 1, "staged EthWAN enable readback")
            reported = get_wan_port(raft_env)
            if reported != port:
                effective = wan_port_interface(reported) or interface
                emit("RECOVERY", f"HAL reports EthWAN port {reported} after "
                                 f"setEthWanPort({port}); comparing link against "
                                 f"{effective}", "warning")
                interface = effective
            emit("VERIFICATION", {"staged_wan_port": reported,
                                  "link_interface": interface})
            verify_wan_link(raft_env, interface)


@pytest.mark.feature(name="ethwan_interface_name")
@pytest.mark.hal_case(api="GWP_GetEthWanInterfaceName", case_type="valid", case_id=1)
def test_get_eth_wan_interface_name(raft_env):
    """Verify the HAL-returned interface exists on the DUT, regardless of carrier state."""
    hal(raft_env, "CcspHalEthSwInit")
    # The CLI adapter supplies the output buffer locally to the HAL.
    output = hal(raft_env, "GWP_GetEthWanInterfaceName", maxSize=64)
    interface = text_field(output, "interface")
    assert re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", interface), \
        "HAL returned an empty or invalid EthWAN interface name"
    command = "LC_ALL=C ip -j link show dev " + shlex.quote(interface)
    emit("COMMAND", command)
    result = raft_env.run_command_result(command, timeout=10)
    emit("RESPONSE", result["output"])
    assert_equal(result["returncode"], 0, "DUT Linux command exit", result["output"])
    devices = json.loads(result["output"])
    assert isinstance(devices, list) and len(devices) == 1, \
        "Expected exactly one Linux interface matching the HAL name"
    assert isinstance(devices[0], dict), "Expected a Linux interface object"
    assert_equal(devices[0].get("ifname"), interface, "EthWAN interface exists on DUT")


PORT_STATS_API = "CcspHalEthSwGetEthPortStats"
PORT_STATS_FIELDS = {
    "BytesSent": ("tx", "bytes"),
    "BytesReceived": ("rx", "bytes"),
    "PacketsSent": ("tx", "packets"),
    "PacketsReceived": ("rx", "packets"),
    "ErrorsSent": ("tx", "errors"),
    "ErrorsReceived": ("rx", "errors"),
    "DiscardPacketsSent": ("tx", "dropped"),
    "DiscardPacketsReceived": ("rx", "dropped"),
}
PORT_STATS_DRIVER_FIELDS = {
    "UnicastPacketsSent": "tx_unicast_packets",
    "UnicastPacketsReceived": "rx_unicast_packets",
    "MulticastPacketsSent": "tx_multicast_packets",
    "MulticastPacketsReceived": "rx_multicast_packets",
    "BroadcastPacketsSent": "tx_broadcast_packets",
    "BroadcastPacketsReceived": "rx_broadcast_packets",
    "UnknownProtoPacketsReceived": "rx_unknown_protocol_packets",
}


def parse_port_stats_driver(output):
    """Use exact counter names, never fuzzy matches or inferred zeros."""
    wanted = set(PORT_STATS_DRIVER_FIELDS.values())
    counters = {}
    for line in output.splitlines():
        match = re.fullmatch(r"\s*([A-Za-z0-9_]+):\s*(.*?)\s*", line)
        if not match or match[1] not in wanted:
            continue
        name, value = match.groups()
        assert name not in counters, f"Duplicate DUT driver counter: {name}"
        assert re.fullmatch(r"\d+", value), f"Invalid DUT driver counter {name}: {value!r}"
        counters[name] = int(value)
    return {name: counters[key] for name, key in PORT_STATS_DRIVER_FIELDS.items()
            if key in counters}


def read_port_stats_linux(raft_env, interface):
    """Read Linux counters on the same DUT as the HAL, never the controller."""
    command = "LC_ALL=C ip -j -s link show dev " + shlex.quote(interface)
    emit("COMMAND", command)
    response = raft_env.run_command_result(command, timeout=10)
    emit("RESPONSE", response["output"])
    assert_equal(response["returncode"], 0, "DUT statistics command exit",
                 response["output"])
    devices = json.loads(response["output"])
    assert isinstance(devices, list) and len(devices) == 1, \
        "Expected one Linux interface for statistics"
    device = devices[0]
    assert isinstance(device, dict) and device.get("ifname") == interface, \
        "Unexpected statistics interface"
    stats = device.get("stats64", device.get("stats"))
    assert isinstance(stats, dict), "Missing Linux interface statistics"
    result = {}
    for name, (direction, counter) in PORT_STATS_FIELDS.items():
        counters = stats.get(direction)
        assert isinstance(counters, dict), f"Missing Linux {direction} statistics"
        if counter not in counters and counter not in ("bytes", "packets"):
            continue
        value = counters.get(counter)
        assert type(value) is int and value >= 0, f"Invalid Linux {name}: {value!r}"
        result[name] = value
    command = "LC_ALL=C ethtool -S " + shlex.quote(interface) + " 2>&1"
    emit("COMMAND", command)
    response = raft_env.run_command_result(command, timeout=10)
    emit("RESPONSE", response["output"])
    if response["returncode"] == 0:
        result.update(parse_port_stats_driver(response["output"]))
    else:
        emit("VERIFICATION", {
            "interface": interface, "driver_statistics": "unavailable",
            "returncode": response["returncode"], "reason": response["output"],
        })
    return result


def verify_port_stats(raft_env, interface, port):
    # Bracket the HAL sample to accommodate traffic between Linux commands.
    before = read_port_stats_linux(raft_env, interface)
    output = hal(raft_env, PORT_STATS_API, PortId=port)
    observed = {name: field(output, name)
                for name in (*PORT_STATS_FIELDS, *PORT_STATS_DRIVER_FIELDS)}
    after = read_port_stats_linux(raft_env, interface)
    emit("STATS", {
        "PortId": port, "interface": interface,
        "linux_before": before, "hal": observed, "linux_after": after,
    })
    verified = {}
    unavailable = {}
    for name, value in observed.items():
        assert value >= 0, f"Negative HAL {name}: {value}"
        if name not in before or name not in after:
            unavailable[name] = "No matching DUT reference in both snapshots"
            continue
        assert after[name] >= before[name], \
            f"{interface}: {name} reset/wrapped during sampling; rerun with stable counters"
        assert before[name] <= value <= after[name], (
            f"PortId={port} interface={interface} {name}: "
            f"HAL={value}, Linux interval=[{before[name]}, {after[name]}]. "
            "Verify the mapping, counter origin and HAL/Linux accounting semantics."
        )
        verified[name] = value
        emit("ASSERT", {"PortId": port, "field": name,
                        "linux_before": before[name], "hal": value,
                        "linux_after": after[name]}, "passed")
    emit("VERIFICATION", {
        "PortId": port, "interface": interface,
        "verified_fields": list(verified), "unverified_fields": unavailable,
        "coverage": f"{len(verified)}/{len(observed)}", "complete": not unavailable,
        "scope": (
            "DUT accounting consistency, not vendor semantic conformance. "
            "Linux errors/dropped and exact-named driver packet counters must "
            "have equivalent HAL accounting semantics. Missing is not zero."
        ),
    })
    emit("ASSERT", {"PortId": port, "interface": interface,
                    "verified_statistics": verified}, "passed")


@pytest.mark.feature(name="port_stats")
@pytest.mark.parametrize("port_id", [
    pytest.param(port, marks=pytest.mark.hal_case(
        api=PORT_STATS_API, case_type="valid", case_id=port,
    )) for port in DEVICE_PORTS
])
def test_get_eth_port_stats(raft_env, port_id):
    """Use profile.yml port_interfaces for HAL/Linux counter comparison.

    Profile interfaces must expose equivalent HAL/Linux accounting counters.
    Idle counters must match exactly; active counters must fit the Linux
    sampling interval. No configuration or counters are modified/reset.
    """
    interface = resolve_interface(raft_env, port_id)
    hal(raft_env, "CcspHalEthSwInit")
    verify_port_stats(raft_env, interface, port_id)


WAN_HW_API = "CcspHalExtSw_getCurrentWanHWConf"


def ethernet_default_route_interfaces(routes, links, interfaces):
    """Find default-route devices backed by the selected Ethernet ports.

    Follow Ethernet-to-master and parent-to-VLAN links. This checks the Linux
    routing role, not switch registers or a platform's inactive WAN settings.
    """
    records = {}
    for line in links.splitlines():
        match = re.match(r"^\d+:\s+([^:]+):\s+<([^>]*)>", line)
        if not match:
            continue
        name, _, parent = match[1].partition("@")
        master = re.search(r"\bmaster\s+(\S+)", line)
        records[name] = {
            "parent": parent,
            "master": master[1] if master else None,
            "ethernet": bool(re.search(r"\blink/ether\s", line)),
        }
    assert records, "DUT ip link output contained no recognizable interfaces"
    for interface in interfaces:
        assert interface in records, f"Profile Ethernet interface missing on DUT: {interface}"
        assert records[interface]["ethernet"], f"Not an Ethernet interface: {interface}"

    reachable = set(interfaces)
    while True:
        expanded = reachable | {
            record["master"] for name, record in records.items()
            if name in reachable and record["master"]
        } | {
            name for name, record in records.items()
            if record["parent"] in reachable
        }
        if expanded == reachable:
            break
        reachable = expanded

    default_devices = set()
    for line in routes.splitlines():
        if not re.match(r"^\s*default(?:\s|$)", line):
            continue
        devices = re.findall(r"\bdev\s+(\S+)", line)
        assert devices, f"Default route has no verifiable interface: {line}"
        default_devices.update(devices)
    assert default_devices <= records.keys(), (
        f"Default-route interfaces missing from ip link: {default_devices - records.keys()}"
    )
    return sorted(default_devices & reachable)


@pytest.mark.feature(name="ethwan_hw_config")
@pytest.mark.profile(
    section=WAN_HW_API,
    groups=("valid",),
    inputs={"expected_result": "ExpectedResult"},
)
def test_get_current_wan_hw_conf(raft_env, case_type, expected_result):
    """Compare the HAL role with default routing on the DUT's Ethernet ports.

    Requires ethsw.features.FEATURE_RDKB_AUTO_PORT_SWITCH in configs/profile.yml.
    expected_result is retained only for JSON marker compatibility, not asserted.
    Ports under test are ethsw.eth_wan_port_ids mapped by port_interfaces.
    TRUE requires an IPv4 default route backed by those ports; FALSE requires
    no such route. This verifies Linux routing, not hardware registers or
    inactive WAN configuration. No configuration is changed by this test.
    """
    options = get_settings().components["ethsw"].options
    if not options["features"]["FEATURE_RDKB_AUTO_PORT_SWITCH"]:
        pytest.skip("Requires ethsw.features.FEATURE_RDKB_AUTO_PORT_SWITCH=true in configs/profile.yml")
    hal(raft_env, "CcspHalEthSwInit")
    # This HAL returns BOOLEAN directly; adapter status is not that BOOLEAN.
    wan = field(hal(raft_env, WAN_HW_API), "wan_hw_conf")
    assert wan in (0, 1), f"Invalid WAN hardware configuration: {wan}"
    observations = []
    for command in ("LC_ALL=C ip route show default", "LC_ALL=C ip -o link show"):
        emit("COMMAND", command)
        result = raft_env.run_command_result(command, timeout=10)
        emit("RESPONSE", result["output"])
        assert_equal(result["returncode"], 0, "DUT Linux command exit", result["output"])
        observations.append(result["output"])
    interfaces = [
        options["port_interfaces"][port] for port in options["eth_wan_port_ids"]
    ]
    default_devices = ethernet_default_route_interfaces(*observations, interfaces)
    assert_equal(
        bool(default_devices), bool(wan), "DUT Ethernet default-route role",
        f"HAL wan_hw_conf={wan}, Ethernet ports={interfaces}, "
        f"matching default-route devices={default_devices}",
    )
    emit("ASSERT", {
        "api": WAN_HW_API, "case_type": case_type,
        "wan_hw_conf": wan, "interfaces": interfaces,
        "default_route_devices": default_devices,
    }, "passed")


def l2_profile(variable):
    """Load a required controller-side, platform-verified JSON profile."""
    path = os.environ.get(variable)
    if not path:
        pytest.skip(f"Set {variable} to a platform-verified test profile")
    return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))


def checked_interface(name):
    assert isinstance(name, str) and re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", name,
    ), f"Invalid interface: {name!r}"
    return name


def checked_mac(mac):
    assert isinstance(mac, str) and re.fullmatch(
        r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", mac,
    ), f"Invalid MAC: {mac!r}"
    assert int(mac[:2], 16) & 1 == 0 and mac.lower() != "00:00:00:00:00:00", \
        "Requires a nonzero unicast client MAC"
    return mac.lower()


def learned_mac(raft_env, interface, mac):
    """Only dynamic FDB entries qualify; static/local entries cannot age."""
    rows = json.loads(linux_command(
        raft_env, "LC_ALL=C bridge -j fdb show dev " + shlex.quote(interface),
    ))
    assert isinstance(rows, list) and all(isinstance(row, dict) for row in rows), \
        "Expected bridge FDB JSON array"
    return any(
        str(row.get("mac", "")).lower() == mac
        and row.get("dev", interface) == interface
        and row.get("state") not in ("permanent", "static", "local")
        and not {"permanent", "static", "local"} & set(row.get("flags", []))
        for row in rows
    )


def client_profile():
    """ETHSW_L2_CLIENTS: complete, stable, nonempty known-client JSON list.

    Each row: {"mac":"02:00:00:00:00:01", "interface":"eth1",
    "port":0, "lookup_port":1, "vlan":1, "tx_rate":1000,
    "rx_rate":1000, "active":1}. Rates use platform-confirmed HAL units.
    port is the associated-device external index; lookup_port is the MAC
    lookup API's independent port numbering. Keep clients transmitting.
    """
    clients = l2_profile("ETHSW_L2_CLIENTS")
    assert isinstance(clients, list) and clients, "Expected a nonempty client inventory"
    required = {"mac", "interface", "port", "lookup_port", "vlan",
                "tx_rate", "rx_rate", "active"}
    seen = set()
    for client in clients:
        assert isinstance(client, dict) and set(client) == required, \
            f"Each client requires exactly {sorted(required)}"
        client["mac"] = checked_mac(client["mac"])
        checked_interface(client["interface"])
        for key in required - {"mac", "interface"}:
            assert type(client[key]) is int, f"{key} must be an integer"
        assert client["port"] >= 0 and client["lookup_port"] >= 0
        assert 1 <= client["vlan"] <= 4094
        assert client["tx_rate"] >= 0 and client["rx_rate"] >= 0
        assert client["active"] == 1, "Use currently connected, transmitting clients"
        assert client["mac"] not in seen, "Duplicate inventory MAC"
        seen.add(client["mac"])
    return clients


@pytest.mark.feature(name="mac_port_lookup")
@pytest.mark.profile(
    section="CcspHalEthSwLocatePortByMacAddress",
    groups=("valid",),
    inputs={"mac": "mac", "output_pointer": "output_pointer"},
    expected={"expected_status": "expected_status"},
)
def test_locate_port_by_mac_address(
    raft_env, case_type, mac, output_pointer, expected_status,
):
    """Use the JSON MAC/pointer; inventory supplies only wiring expectations."""
    clients = client_profile()
    normalized = checked_mac(mac)
    matches = [client for client in clients if client["mac"] == normalized]
    if not matches:
        pytest.skip(f"No approved known-client wiring for profile MAC {mac}")
    client = matches[0]
    assert expected_status == 0, "Valid L2 cases must expect HAL success"
    hal(raft_env, "CcspHalEthSwInit")
    assert learned_mac(raft_env, client["interface"], normalized), \
        f"Client is not dynamically learned on {client['interface']}: {mac}"
    result = run(
        "ethsw", raft_env, "CcspHalEthSwLocatePortByMacAddress",
        parameters={"mac": mac}, output_pointer=output_pointer,
    )
    assert_equal(result["returncode"], 0, "MAC lookup CLI exit", str(result))
    assert_equal(field(result["output"], "status"), expected_status, "MAC lookup status")
    assert_equal(field(result["output"], "port"), client["lookup_port"], "known client port")


def parse_associated_devices(output):
    count = field(output, "count")
    assert count >= 0, "Negative associated-device count"
    devices = {}
    pattern = (
        r"device\[(\d+)\]: mac=((?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}) "
        r"port=(-?\d+) vlan=(-?\d+) tx_rate=(-?\d+) rx_rate=(-?\d+) active=(-?\d+)"
    )
    lines = [line for line in output.splitlines() if line.startswith("device[")]
    assert len(lines) == count, "Associated-device count does not match serialized records"
    for index, line in enumerate(lines):
        match = re.fullmatch(pattern, line)
        assert match and int(match[1]) == index, "Malformed/duplicate device index"
        mac = checked_mac(match[2])
        assert mac not in devices, "Duplicate associated-device MAC"
        devices[mac] = dict(zip(
            ("port", "vlan", "tx_rate", "rx_rate", "active"),
            map(int, match.groups()[2:]),
        ))
    return devices


def associated_device_profile():
    """Validate the verification contract before accessing the DUT."""
    options = get_settings().components["ethsw"].options
    config = options.get("associated_devices")
    if config is None:
        pytest.skip("Configure ethsw.associated_devices for this device")
    assert isinstance(config, dict), "associated_devices must be a mapping"
    required = {
        "backend", "bridge", "inventory", "rates", "tx_counter", "rx_counter",
        "active", "vlan_min", "vlan_max", "allow_empty",
    }
    assert set(config) == required, (
        f"Associated-device keys: missing={sorted(required - set(config))}, "
        f"unknown={sorted(set(config) - required)}"
    )
    for key, supported in (
        ("backend", "ovs"), ("inventory", "exact_fdb"),
        ("rates", "interface_bytes"), ("active", "learned_is_online"),
    ):
        if config[key] != supported:
            pytest.skip(
                f"Associated-device {key}={config[key]!r} is unsupported; "
                f"implemented mode: {supported}; no full verification performed"
            )
    checked_interface(config["bridge"])
    assert {config["tx_counter"], config["rx_counter"]} == {
        "tx_rate", "rx_rate"
    }, "Counter directions must select distinct tx_rate/rx_rate OVS counters"
    assert type(config["allow_empty"]) is bool, "allow_empty must be Boolean"
    assert (
        type(config["vlan_min"]) is int and type(config["vlan_max"]) is int
        and 0 <= config["vlan_min"] <= config["vlan_max"] <= 4094
    ), "VLAN policy must be an integer interval within 0..4094"
    mapped = options.get("port_interfaces")
    assert isinstance(mapped, dict) and mapped, "Configure port_interfaces"
    names = [checked_interface(name) for name in mapped.values()]
    assert len(names) == len(set(names)), "Duplicate profile interfaces"
    ids = [int(port) for port in mapped]
    assert len(ids) == len(set(ids)) and all(port >= 0 for port in ids), (
        "Profile HAL port IDs must be unique and nonnegative"
    )
    return config


def read_associated_ovs(raft_env):
    """Read learned wired-client (HAL port, VLAN) pairs from DUT OVS.

    Resolve OVS port numbers through interface names, then restrict sampling
    to profile-mapped Ethernet interfaces. OVS port numbers are not assumed
    to equal HAL external-port indexes. VLAN 0 is OVS's untagged context.
    """
    bridge = checked_interface(associated_device_profile()["bridge"])
    cmd = f"LC_ALL=C ovs-ofctl show {bridge}"
    emit("COMMAND", cmd)
    result = raft_env.run_command_result(cmd, timeout=10)
    emit("RESPONSE", result["output"])
    assert_equal(result["returncode"], 0, "DUT OVS port-map command exit",
                 result["output"])

    ports = {}
    for line in result["output"].splitlines():
        match = re.match(r"^\s*(\d+)\(([^)]+)\):", line)
        if match:
            number, name = int(match[1]), match[2]
            assert number not in ports, f"Duplicate OVS port: {number}"
            ports[number] = name

    interface_ports = {}
    for hal_port, name in get_settings().components["ethsw"].options[
        "port_interfaces"
    ].items():
        name = checked_interface(name)
        assert name not in interface_ports, f"Duplicate profile interface: {name}"
        interface_ports[name] = int(hal_port)
    assert set(interface_ports) & set(ports.values()), \
        f"No profile-mapped Ethernet interfaces found in OVS {bridge}"

    cmd = f"LC_ALL=C ovs-appctl fdb/show {bridge}"
    emit("COMMAND", cmd)
    result = raft_env.run_command_result(cmd, timeout=10)
    emit("RESPONSE", result["output"])
    assert_equal(result["returncode"], 0, "DUT OVS FDB command exit",
                 result["output"])

    clients = {}
    header_seen = False
    for line in result["output"].splitlines():
        tokens = line.split()
        if tokens == ["port", "VLAN", "MAC", "Age"]:
            header_seen = True
            continue
        if not header_seen or not tokens:
            continue
        # Ignore interleaved console messages; reject malformed FDB rows.
        if not (tokens[0].isdigit() or tokens[0] == "LOCAL"):
            continue
        assert len(tokens) == 4, f"Malformed OVS FDB row: {line}"
        if tokens[0] == "LOCAL":
            continue

        number = int(tokens[0])
        assert number in ports, f"OVS FDB port missing from port map: {number}"
        if ports[number] not in interface_ports:
            continue

        assert tokens[1].isdigit() and 0 <= int(tokens[1]) <= 4094, \
            f"Invalid OVS VLAN: {line}"
        mac = tokens[2]
        assert re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", mac), \
            f"Invalid DUT OVS MAC: {mac!r}"
        if int(mac[:2], 16) & 1 or mac.lower() == "00:00:00:00:00:00":
            continue
        clients.setdefault(checked_mac(mac), set()).add(
            (interface_ports[ports[number]], int(tokens[1]))
        )
    assert header_seen, "Missing OVS FDB header; refusing an unparsed empty inventory"
    return clients


def read_associated_counters(raft_env):
    """Read interface byte counters for this DUT's counter-valued rate fields."""
    bridge = checked_interface(associated_device_profile()["bridge"])
    cmd = f"LC_ALL=C ovs-ofctl dump-ports {bridge}"
    emit("COMMAND", cmd)
    result = raft_env.run_command_result(cmd, timeout=10)
    emit("RESPONSE", result["output"])
    assert_equal(result["returncode"], 0, "DUT OVS counters command exit",
                 result["output"])
    counters = {}
    pattern = (
        r'^\s*port\s+"?([^"\s:]+)"?:\s+rx pkts=\d+,\s+bytes=(\d+),[^\n]*'
        r'\n\s+tx pkts=\d+,\s+bytes=(\d+),'
    )
    for match in re.finditer(pattern, result["output"], re.MULTILINE):
        name, rx, tx = match.groups()
        assert name not in counters, f"Duplicate OVS counter interface: {name}"
        counters[name] = {"tx_rate": int(tx), "rx_rate": int(rx)}
    mapped = get_settings().components["ethsw"].options["port_interfaces"]
    return {
        int(port): counters[checked_interface(name)]
        for port, name in mapped.items() if name in counters
    }


def verify_associated_ovs(observed, expected, counters_before, counters_after):
    """Verify OVS attachments and this DUT's interface-counter semantics."""
    config = associated_device_profile()
    assert observed or config["allow_empty"], (
        "Device profile requires at least one associated client"
    )
    assert_equal(
        set(observed),
        set(expected),
        "DUT OVS associated-client MAC inventory",
    )

    for mac, device in observed.items():
        # One HAL record must match the complete mapped OVS attachment set.
        assert_equal(
            {(device["port"], device["vlan"])},
            expected[mac],
            f"{mac}: exact DUT OVS port/VLAN inventory",
            f"{mac}: HAL port/VLAN {(device['port'], device['vlan'])} "
            f"does not exactly match mapped DUT OVS entries {expected[mac]}",
        )

        port = device["port"]
        assert config["vlan_min"] <= device["vlan"] <= config["vlan_max"], (
            f"{mac}: VLAN {device['vlan']} outside configured policy "
            f"{config['vlan_min']}..{config['vlan_max']}"
        )
        assert port in counters_before and port in counters_after, (
            f"{mac}: missing OVS byte counters for HAL port {port}"
        )
        for key in ("tx_rate", "rx_rate"):
            source = config["tx_counter" if key == "tx_rate" else "rx_counter"]
            lower = counters_before[port][source]
            upper = counters_after[port][source]
            assert lower <= upper, (
                f"{mac}: {key} OVS counter decreased ({lower} -> {upper}); "
                "counter reset/wrap invalidates sampling; rerun"
            )
            assert_equal(
                lower <= device[key] <= upper, True,
                f"{mac}: {key} within independently sampled OVS byte counters",
                f"{mac}: HAL {key}={device[key]}, expected {lower} <= value "
                f"<= {upper} bytes on HAL port {port}",
            )
        # Platform policy: clients learned in both snapshots must be active.
        # This does not prove physical reachability or cover offline clients.
        assert_equal(device["active"], 1, f"{mac}: learned client active")

    emit("VERIFICATION", {
        "device_profile": config,
        "mac_inventory": (
            "exact equality with DUT OVS FDB restricted to "
            "profile-mapped Ethernet interfaces"
        ),
        "vlan": (
            "exact per-MAC VLAN-set equality with OVS; "
            "VLAN 0 accepted only when OVS reports 0"
        ),
        "verification_scope": (
            "DUT OVS consistency, not strict specification VLAN conformance"
        ),
        "port": "exact OVS port -> interface -> profile HAL port mapping",
        "rates": (
            "DUT-specific interface byte-counter interpretation; "
            "before <= HAL <= after, no arbitrary tolerance; "
            "exact equality when counters are unchanged"
        ),
        "active": (
            "exactly 1 for stable FDB-learned clients (platform policy); "
            "offline state and physical reachability not verified"
        ),
        "empty_inventory": not observed,
    })



@pytest.mark.feature(name="associated_devices")
@pytest.mark.hal_case(
    api="CcspHalExtSw_getAssociatedDevice",
    case_type="valid",
    case_id=1,
)
def test_get_associated_devices(raft_env):
    """Verify the contract selected by ethsw.associated_devices in profile.yml.

    The implemented backend samples one configured OVS bridge. Only mapped
    interfaces on that bridge contribute to the exact expected inventory;
    LOCAL and unmapped interfaces are excluded. Include every relevant wired
    interface in port_interfaces and keep clients transmitting during sampling.
    Multiple bridges and non-OVS backends are not implemented.

    VLAN bounds and empty-inventory acceptance come from the profile.
    The interface_bytes mode bounds HAL fields using before/after OVS byte
    counters, with configurable direction mapping and no arbitrary tolerance.
    It is not a portable speed measurement. Counter resets invalidate sampling.
    learned_is_online requires active=1 for stable learned clients, not proof
    of physical reachability or offline-state behavior.
    Missing or unsupported contracts skip before HAL initialization.
    """
    associated_device_profile()
    hal(raft_env, "CcspHalEthSwInit")

    before = read_associated_ovs(raft_env)
    counters_before = read_associated_counters(raft_env)
    observed = parse_associated_devices(
        hal(raft_env, "CcspHalExtSw_getAssociatedDevice")
    )
    counters_after = read_associated_counters(raft_env)
    after = read_associated_ovs(raft_env)

    assert_equal(
        before,
        after,
        "stable DUT OVS MAC/port/VLAN inventory during HAL sampling",
        "Client inventory changed during sampling; keep traffic stable and rerun",
    )
    verify_associated_ovs(observed, after, counters_before, counters_after)

def read_aging_setting(raft_env, command):
    output = linux_command(raft_env, command).strip()
    assert re.fullmatch(r"\d+", output), "Aging read command must print one integer HAL-unit value"
    value = int(output)
    assert value <= 2147483647, "Aging value exceeds HAL INT range"
    return value


@pytest.mark.feature(name="aging_speed")
@pytest.mark.profile(
    section="CcspHalEthSwSetAgingSpeed",
    groups=("valid",),
    inputs={"port_id": "PortId", "aging_speed": "AgingSpeed"},
    expected={"expected_status": "expected_status"},
)
def test_set_aging_speed(raft_env, case_type, port_id, aging_speed, expected_status):
    """API port/value come only from the selected valid JSON case.

    ETHSW_L2_AGING_PROFILE supplies trusted per-port hardware setup only:
    {"1":{"interface":"eth1", "mac":"02:00:00:00:00:01",
     "read_command":"platform-aging-get --port 1",
     "learn_command":"platform-send-one-client-burst",
     "expires_within":30}}

    Commands execute on the DUT through RAFT. read_command must read the actual hardware
    setting in HAL units, not a cached desired value. learn_command must
    synchronously generate a finite burst FROM the known client then stop;
    that client must otherwise remain silent. Use a dedicated isolated port.
    HAL units and expiry limits are vendor-specific; no units are assumed.
    The original setting is read before mutation and restored in finally.
    """
    profile = l2_profile("ETHSW_L2_AGING_PROFILE")
    assert isinstance(profile, dict)
    port = port_id
    assert type(port) is int and 1 <= port <= 18
    assert type(aging_speed) is int and 0 <= aging_speed <= 2147483647
    assert expected_status == 0, "Valid L2 cases must expect HAL success"
    if str(port) not in profile:
        pytest.skip(f"No approved aging setup for profile PortId={port}")
    setup = profile[str(port)]
    assert isinstance(setup, dict) and set(setup) == {
        "interface", "mac", "read_command", "learn_command", "expires_within",
    }
    interface = checked_interface(setup["interface"])
    mac = checked_mac(setup["mac"])
    for key in ("read_command", "learn_command"):
        assert isinstance(setup[key], str) and setup[key].strip() and "\0" not in setup[key]
    assert type(setup["expires_within"]) is int and 1 <= setup["expires_within"] <= 300
    if aging_speed == 0:
        pytest.skip("Zero aging requires a vendor-specific disabled/immediate-aging rule")
    assert_equal(resolve_interface(raft_env, port), interface, "approved aging interface")
    hal(raft_env, "CcspHalEthSwInit")
    saved = read_aging_setting(raft_env, setup["read_command"])
    try:
        hal_set(raft_env, "CcspHalEthSwSetAgingSpeed", PortId=port, AgingSpeed=aging_speed)
        assert_equal(read_aging_setting(raft_env, setup["read_command"]),
                     aging_speed, "hardware aging setting")
        linux_command(raft_env, setup["learn_command"])
        assert learned_mac(raft_env, interface, mac), "Burst did not create a dynamic FDB entry"
        deadline = time.monotonic() + setup["expires_within"]
        while learned_mac(raft_env, interface, mac):
            assert time.monotonic() < deadline, "Client FDB entry did not age out"
            time.sleep(1)
    finally:
        hal_set(raft_env, "CcspHalEthSwSetAgingSpeed", PortId=port, AgingSpeed=saved)
        assert_equal(read_aging_setting(raft_env, setup["read_command"]),
                     saved, "restored hardware aging setting")


def profile_wan_interface(ifname):
    """Resolve the EthWAN interface from configs/profile.yml, not the JSON row.

    The JSON ifname must name an eth_wan_port_ids entry through the profile's
    port_interfaces mapping; the profile value is what the DUT is queried with.
    """
    options = get_settings().components["ethsw"].options
    for port in options["eth_wan_port_ids"]:
        interface = options["port_interfaces"][port]
        if interface == ifname:
            return port, checked_interface(interface)
    raise AssertionError(
        f"{ifname!r} is not an eth_wan_port_ids interface in configs/profile.yml "
        f"(mapped WAN interfaces: "
        f"{[options['port_interfaces'][p] for p in options['eth_wan_port_ids']]})"
    )


def wan_mode_of(observed):
    """1 when the DUT interface is outside any LAN bridge (brlan*), else 0."""
    return 0 if str(observed["master"] or "").startswith(LAN_BRIDGE_PREFIX) else 1


def verify_port_configure_linux(raft_env, interface, wan_mode, baseline, timeout=30):
    """Assert `LC_ALL=C ip -j link show dev <ifname>` on the DUT reflects WanMode.

    WanMode=1: the interface must leave its LAN role: either it is no longer
    a brlan* member, or (while EthWAN is disabled the HAL only stages the
    port) it is taken administratively DOWN from an UP baseline. The bridge
    move itself is verified by test_set_eth_wan_port once EthWAN is enabled.
    WanMode=0: interface present and a brlan* member. Carrier is not required.
    """
    deadline = time.monotonic() + timeout
    while True:
        observed = read_wan_interface_linux(raft_env, interface)
        if wan_mode == 1:
            left_bridge = wan_mode_of(observed) == 1
            taken_down = baseline["admin_up"] and not observed["admin_up"]
            matches = left_bridge or taken_down
            evidence = ("removed from LAN bridge" if left_bridge
                        else "administratively DOWN (WAN staged, EthWAN disabled)")
        else:
            matches = wan_mode_of(observed) == 0
            evidence = "member of LAN bridge"
        if matches:
            emit("ASSERT", {"interface": interface, "WanMode": wan_mode,
                            "observed": observed, "evidence": evidence}, "passed")
            return observed
        if time.monotonic() >= deadline:
            raise AssertionError(
                f"{interface}: DUT ip link did not converge to WanMode={wan_mode} "
                f"(expected {'removal from or admin DOWN within' if wan_mode else 'membership of'} "
                f"{LAN_BRIDGE_PREFIX}*); baseline={baseline}; last observation={observed}"
            )
        time.sleep(1)


@pytest.mark.feature(name="ethwan_port_configure")
@pytest.mark.profile(
    section="CcspHalExtSw_ethPortConfigure",
    groups=("valid",),
    inputs={"ifname": "ifname", "wan_mode": "WanMode"},
    expected={"expected_status": "expected_status"},
)
def test_eth_port_configure(raft_env, case_type, ifname, wan_mode, expected_status):
    """init -> Linux baseline -> ethPortConfigure -> DUT ip link check -> restore.

    Requires both FEATURE_RDKB_WAN_MANAGER and FEATURE_RDKB_AUTO_PORT_SWITCH,
    declared in ethsw.features in configs/profile.yml to match the DUT build.
    The interface comes from configs/profile.yml (eth_wan_port_ids ->
    port_interfaces); the JSON ifname must match it. After the SET,
    `LC_ALL=C ip -j link show dev <ifname>` on the DUT must show the port
    leaving its LAN role for WanMode=1 (removed from brlan*, or taken admin
    DOWN while EthWAN is disabled) or LAN bridge membership for WanMode=0.
    The original role, inferred from the Linux baseline, is
    restored with ethPortConfigure and the baseline is re-verified. Use a
    dedicated non-management interface and out-of-band management.
    """
    features = get_settings().components["ethsw"].options["features"]
    if not (features["FEATURE_RDKB_WAN_MANAGER"]
            and features["FEATURE_RDKB_AUTO_PORT_SWITCH"]):
        pytest.skip("Requires ethsw.features.FEATURE_RDKB_WAN_MANAGER=true and "
                    "ethsw.features.FEATURE_RDKB_AUTO_PORT_SWITCH=true in configs/profile.yml")
    port, interface = profile_wan_interface(ifname)
    assert type(wan_mode) is int and wan_mode in (0, 1)
    assert expected_status == 0, "Valid L2 cases must expect HAL success"
    hal(raft_env, "CcspHalEthSwInit")
    baseline = read_wan_interface_linux(raft_env, interface)
    original_mode = wan_mode_of(baseline)
    emit("VERIFICATION", {
        "api": "CcspHalExtSw_ethPortConfigure",
        "profile_wan_port": port, "interface": interface,
        "linux_baseline": baseline, "original_wan_mode": original_mode,
        "scope": "API status, DUT ip link role check, role and EthWAN state restoration",
    })
    with restore_wan_state(raft_env):
        try:
            result = run(
                "ethsw", raft_env, "CcspHalExtSw_ethPortConfigure",
                parameters_json=_json({"ifname": interface, "WanMode": wan_mode}),
            )
            assert_equal(result["returncode"], 0, "ethPortConfigure CLI exit", str(result))
            assert_equal(field(result["output"], "status"), expected_status,
                         "ethPortConfigure status")
            linux = verify_port_configure_linux(raft_env, interface, wan_mode, baseline)
            emit("ASSERT", {"interface": interface, "WanMode": wan_mode,
                            "linux": linux}, "passed")
        finally:
            if wan_mode != original_mode:
                restored = run(
                    "ethsw", raft_env, WAN_CONFIGURE_API,
                    parameters_json=_json({"ifname": interface, "WanMode": original_mode}),
                )
                if field(restored["output"], "status") != 0:
                    emit("RECOVERY", f"Failed to restore {interface} WanMode="
                                     f"{original_mode}: {restored['output']}", "warning")
            verify_wan_interface_baseline_linux(raft_env, interface, baseline)
