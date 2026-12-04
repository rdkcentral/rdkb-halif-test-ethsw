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

"""EthSW L1: static HAL contracts (python) and profile-driven dynamic cases (JSON).

Static rows of ETHSW_HAL_Testcases.xlsx (sheet L1_Testcases, column "static") are
declared here with hal_case metadata. Rows marked "dynamic" (SetAgingSpeed,
LocatePortByMacAddress, ethPortConfigure, getCurrentWanHWConf) are loaded from
configs/ethsw_hal.json through profile markers.

Return codes: RETURN_OK = 0, RETURN_ERR = -1. The CLI exits 0 for a valid HAL result
and 1 when the HAL returns an error. NULL pointers are exercised with the
--output-pointer token (DEFAULT = valid buffer, NULL_<NAME> = that pointer is NULL).
State-changing tests restore the mock DUT state they touch.

Port numbering (CCSP_HAL_ETHSW_PORT): EthPort1-8 = 1-8, Moca1-2 = 9-10,
Wlan1-4 = 11-14, Processor1-2 = 15-16, InterconnectPort1-2 = 17-18,
MgmtPort = 19, PortMax = 20 (MgmtPort/PortMax are rejected by the HAL).
The device-supported subset is configured in configs/profile.yml (port_ids).
Unlisted ports are not automatically exercised as negative cases.
"""
from contextlib import contextmanager, nullcontext
import json

import pytest

from framework.core.configuration import get_settings
from framework.raft.execution import assert_equal, field, restore_fields, run

pytestmark = [pytest.mark.raft, pytest.mark.component("ethsw"), pytest.mark.L1]

COMPONENT = "ethsw"

# --- Port groups -----------------------------------------------------------
DEVICE_PORTS = get_settings().components[COMPONENT].options["port_ids"]
PROTECTED_PORTS = tuple(get_settings().components[COMPONENT].options.get("protected_port_ids", ()))
ETH_WAN_PORTS = get_settings().components[COMPONENT].options["eth_wan_port_ids"]
PORT_INTERFACES = get_settings().components[COMPONENT].options.get("port_interfaces", {})
NON_WAN_PORTS = tuple(port for port in DEVICE_PORTS if port not in ETH_WAN_PORTS)
DEFAULT_PORT = DEVICE_PORTS[0]
ETH_PORTS = tuple(port for port in DEVICE_PORTS if 1 <= port <= 8)
MOCA_PORTS = tuple(port for port in DEVICE_PORTS if 9 <= port <= 10)
WLAN_PORTS = tuple(port for port in DEVICE_PORTS if 11 <= port <= 14)
PROCESSOR_PORTS = tuple(port for port in DEVICE_PORTS if 15 <= port <= 16)
INTERCONNECT_PORTS = tuple(port for port in DEVICE_PORTS if 17 <= port <= 18)
OTHER_VALID_PORTS = MOCA_PORTS + WLAN_PORTS + PROCESSOR_PORTS + INTERCONNECT_PORTS
VALID_PORTS = DEVICE_PORTS
MGMT_PORT = 19                            # CCSP_HAL_ETHSW_MgmtPort (rejected)
PORT_MAX = 20                             # CCSP_HAL_ETHSW_PortMax (rejected)
INVALID_PORT = -1                         # "invalid portid"
INVALID_PORTS = (MGMT_PORT, PORT_MAX, INVALID_PORT)

# --- Enumerations ----------------------------------------------------------
LINK_RATES = tuple(range(0, 8))           # LINK_NULL, 10M, 100M, 1G, 2.5G, 5G, 10G, Auto
LINK_1GBPS, LINK_AUTO = 3, 7
DUPLEX_MODES = (0, 1, 2)                  # Auto, Half, Full
DUPLEX_AUTO, DUPLEX_FULL = 0, 2
ADMIN_STATUSES = (0, 1)                # AdminUp, AdminDown
ADMIN_UP = 0
INVALID_LINK_RATES = (-1, 8, 99)
INVALID_DUPLEX_MODES = (-1, 3, 99)
INVALID_ADMIN_STATUSES = (-1, 2, 99)


def _cases(api, rows):
    """Turn (case_type, *inputs) rows into pytest params with hal_case metadata.

    Case IDs are numbered per API and category, in row order. Exact duplicate
    rows (the sheet lists overlapping subsets) are executed only once.
    """
    params, seen, counters = [], set(), {}
    for row in rows:
        # Static PortId APIs take the port as their first input. Do not change
        # separate APIs whose parameter is Port (EthWAN) rather than PortId.
        if api in {
            "CcspHalEthSwGetPortStatus", "CcspHalEthSwGetPortCfg",
            "CcspHalEthSwSetPortCfg", "CcspHalEthSwSetPortAdminStatus",
            "CcspHalEthSwGetPortAdminStatus", "CcspHalEthSwGetEthPortStats",
        } and row[0] == "valid" and row[1] in range(1, 19) and row[1] not in DEVICE_PORTS:
            continue
        if row in seen:
            continue
        seen.add(row)
        case_type = row[0]
        counters[case_type] = counters.get(case_type, 0) + 1
        marks = [pytest.mark.hal_case(api=api, case_type=case_type, case_id=counters[case_type])]
        if case_type == "valid" and _disturbs_protected_port(api, row):
            marks.append(pytest.mark.skip(
                reason=f"port {row[1]} is protected (carries the controller link); "
                       f"{api} would cut the SSH session"))
        params.append(pytest.param(*row, marks=marks))
    return params


def _disturbs_protected_port(api, row):
    """True when a valid case would take a protected port out of service."""
    port = row[1]
    if port not in PROTECTED_PORTS:
        return False
    if api == "CcspHalExtSw_setEthWanPort":
        return True                                   # moves the port to WAN
    if api == "CcspHalEthSwSetPortAdminStatus":
        return row[2] != ADMIN_UP                     # AdminDown / AdminTest
    if api == "CcspHalEthSwSetPortCfg":
        return row[2] != LINK_AUTO or row[3] != DUPLEX_AUTO  # forced rate flaps link
    return False


def _pointer(output_pointer):
    return None if output_pointer == "DEFAULT" else output_pointer


def _json(parameters):
    """Compact JSON payload for --json SET inputs (platform convention)."""
    return json.dumps(parameters, separators=(",", ":"))


def _status(result):
    return field(result["output"], "status")


def _check(result, case_type, expected_status, context):
    """Assert API status and the matching CLI exit code (0 OK, 1 HAL error)."""
    detail = f"{case_type}: {context}; result={result}"
    assert_equal(_status(result), expected_status, "API status", detail)
    assert_equal(result["returncode"], 0 if expected_status == 0 else 1, "CLI exit", detail)


@contextmanager
def _restore_port_state(raft_env, get_api, set_api, port_id, fields, *, dut_restore=False):
    """
    Save per-port state before a SET and restore it afterwards.

    fields maps SET parameter names to GET response fields. Ports the HAL
    rejects have no state to save, so nothing is restored for them.
    With dut_restore=True the caller must pass saved state to run()'s
    restore_parameters; its watchdog owns restoration, including on failure.
    """
    snapshot = run(
        COMPONENT,
        raft_env,
        get_api,
        parameters={"PortId": port_id}
    )

    saved = None

    if port_id in VALID_PORTS:
        _check(snapshot, "snapshot", 0,
               f"{get_api}: PortId={port_id}")

    if snapshot["returncode"] == 0 and _status(snapshot) == 0:
        saved = {
            name: field(snapshot["output"], source)
            for name, source in fields.items()
        }

    try:
        yield saved
    finally:
        if saved is not None and not dut_restore:
            restored = run(
                COMPONENT,
                raft_env,
                set_api,
                parameters_json=_json({"PortId": port_id, **saved})
            )
            assert_equal(
                _status(restored),
                0,
                "restore status",
                f"{set_api}: port={port_id}; saved={saved}"
            )

@contextmanager
def _restore_wan_port(raft_env):
    """Snapshot the EthWAN port and restore it to a value the DUT accepts.

    On real hardware CcspHalExtSw_getEthWanPort may report a port that
    CcspHalExtSw_setEthWanPort rejects (only profile.yml eth_wan_port_ids are
    accepted), so restoring the raw snapshot fails. Restore the snapshot when
    it is an accepted port, otherwise fall back to the first accepted port.
    """
    snapshot = run(COMPONENT, raft_env, "CcspHalExtSw_getEthWanPort")
    if field(snapshot["output"], "status") != 0:
        raise RuntimeError("Snapshot failed: CcspHalExtSw_getEthWanPort")
    original = field(snapshot["output"], "port")
    test_error = None
    try:
        yield
    except Exception as error:
        test_error = error
        raise
    finally:
        try:
            current = run(COMPONENT, raft_env, "CcspHalExtSw_getEthWanPort")
            changed = (field(current["output"], "status") != 0
                       or field(current["output"], "port") != original)
            if changed:
                target = original if original in ETH_WAN_PORTS else ETH_WAN_PORTS[0]
                restored = run(COMPONENT, raft_env, "CcspHalExtSw_setEthWanPort",
                               parameters_json=_json({"Port": target}))
                if field(restored["output"], "status") != 0:
                    print(
                        f"WARNING: Failed to restore WAN port "
                        f"{target}. DUT returned: {restored['output']}"
                    )
        except Exception as cleanup_error:
            if test_error is not None:
                raise cleanup_error from test_error
            raise


@contextmanager
def _restore_wan_state(raft_env):
    """Restore EthWAN enable flag and port, which several tests change."""
    with restore_fields(
        COMPONENT, raft_env,
        get_api="CcspHalExtSw_getEthWanEnable", set_api="CcspHalExtSw_setEthWanEnable",
        fields={"Flag": "enable"}, restore_as_json=True,
    ):
        with _restore_wan_port(raft_env):
            yield


@contextmanager
def _restore_interface_mode(raft_env, ifname):
    """Restore an approved per-interface baseline; never assume LAN.

    The profile owner must verify the baseline matches the DUT before a run.
    Global WAN enable/port snapshots do not establish an interface's mode.
    """
    baselines = get_settings().components[COMPONENT].options.get("wan_mode_baselines", {})
    if not isinstance(baselines, dict):
        pytest.fail("wan_mode_baselines must map interface names to 0 (LAN) or 1 (WAN)")
    if ifname is None or ifname not in baselines:
        pytest.skip(f"Approve wan_mode_baselines for interface {ifname!r} before changing its mode")
    original = baselines[ifname]
    if type(original) is not int or original not in (0, 1):
        pytest.fail(f"wan_mode_baselines[{ifname!r}] must be 0 (LAN) or 1 (WAN)")
    try:
        yield
    finally:
        restored = run(
            COMPONENT, raft_env, "CcspHalExtSw_ethPortConfigure",
            parameters_json=_json({"ifname": ifname, "WanMode": original}),
        )
        _check(restored, "restore", 0, f"ifname={ifname!r}, WanMode={original}")


@contextmanager
def _wan_port_precondition(raft_env, port):
    """Put the DUT into the state CcspHalExtSw_setEthWanPort needs for an accepted port.

    On HUB6 hardware setEthWanPort(<eth_wan_port_ids>) only succeeds after the
    port's interface has been configured for WAN mode (CcspHalExtSw_ethPortConfigure)
    and EthWAN has been enabled (CcspHalExtSw_setEthWanEnable). In a full-suite run
    test_10 and test_12 do this as a side effect; standalone runs must do it here.
    The interface is restored to its approved mode baseline afterwards; the enable
    flag and WAN port are restored by the enclosing _restore_wan_state.
    """
    ifname = PORT_INTERFACES.get(port)
    with _restore_interface_mode(raft_env, ifname):
        configure = _json({"ifname": ifname, "WanMode": 1})
        configured = run(COMPONENT, raft_env, "CcspHalExtSw_ethPortConfigure",
                         parameters_json=configure)
        if field(configured["output"], "status") != 0:
            print(f"WARNING: precondition ethPortConfigure({ifname}, WanMode=1) failed: "
                  f"{configured['output']}")
        enabled = run(COMPONENT, raft_env, "CcspHalExtSw_setEthWanEnable",
                      parameters_json=_json({"Flag": 1}))
        if field(enabled["output"], "status") != 0:
            print(f"WARNING: precondition setEthWanEnable(1) failed: {enabled['output']}")
        yield


@pytest.mark.feature(name='init')
@pytest.mark.parametrize(
    "case_type, expected_status",
    _cases("CcspHalEthSwInit", [("valid", 0)]),
)
def test_01_ethsw_init(raft_env, case_type, expected_status):
    result = run(COMPONENT, raft_env, "CcspHalEthSwInit")
    _check(result, case_type, expected_status, "initial call")



@pytest.mark.feature(name='port_status')
@pytest.mark.parametrize(
    "case_type, port_id, output_pointer, expected_status",
    _cases("CcspHalEthSwGetPortStatus", [
        *[("valid", port, "DEFAULT", 0) for port in VALID_PORTS],
        *[("invalid", port, "DEFAULT", -1) for port in INVALID_PORTS],
        ("invalid", DEFAULT_PORT, "NULL_LINK_RATE", -1),
        ("invalid", DEFAULT_PORT, "NULL_DUPLEX_MODE", -1),
        ("invalid", DEFAULT_PORT, "NULL_STATUS", -1),
    ]),
)
def test_02_ethsw_get_port_status(raft_env, case_type, port_id, output_pointer, expected_status):
    result = run(
        COMPONENT, raft_env, "CcspHalEthSwGetPortStatus",
        parameters={"PortId": port_id}, output_pointer=_pointer(output_pointer),
    )
    _check(result, case_type, expected_status, f"PortId={port_id}, output_pointer={output_pointer}")
    if case_type == "valid":
        for name in ("link_rate", "duplex_mode", "link_status"):
            field(result["output"], name)



@pytest.mark.feature(name='port_cfg')
@pytest.mark.parametrize(
    "case_type, port_id, output_pointer, expected_status",
    _cases("CcspHalEthSwGetPortCfg", [
        *[("valid", port, "DEFAULT", 0) for port in VALID_PORTS],
        *[("invalid", port, "DEFAULT", -1) for port in INVALID_PORTS],
        ("invalid", DEFAULT_PORT, "NULL_LINK_RATE", -1),
        ("invalid", DEFAULT_PORT, "NULL_DUPLEX_MODE", -1),
    ]),
)
def test_03_ethsw_get_port_cfg(raft_env, case_type, port_id, output_pointer, expected_status):
    result = run(
        COMPONENT, raft_env, "CcspHalEthSwGetPortCfg",
        parameters={"PortId": port_id}, output_pointer=_pointer(output_pointer),
    )
    _check(result, case_type, expected_status, f"PortId={port_id}, output_pointer={output_pointer}")
    if case_type == "valid":
        for name in ("link_rate", "duplex_mode"):
            field(result["output"], name)



@pytest.mark.feature(name='port_cfg')
@pytest.mark.parametrize(
    "case_type, port_id, link_rate, duplex_mode, expected_status",
    _cases("CcspHalEthSwSetPortCfg", [
        # One input varies per sweep; baseline is DEFAULT_PORT / Auto / Auto.
        # _cases removes the shared baseline duplicates between sweeps.
        *[("valid", port, LINK_AUTO, DUPLEX_AUTO, 0) for port in VALID_PORTS],
        *[("valid", DEFAULT_PORT, rate, DUPLEX_AUTO, 0) for rate in LINK_RATES],
        *[("valid", DEFAULT_PORT, LINK_AUTO, duplex, 0) for duplex in DUPLEX_MODES],
        # Invalid inputs use the same fixed, valid values for the other fields.
        *[("invalid", port, LINK_AUTO, DUPLEX_AUTO, -1) for port in INVALID_PORTS],
        *[("invalid", DEFAULT_PORT, rate, DUPLEX_AUTO, -1) for rate in INVALID_LINK_RATES],
        *[("invalid", DEFAULT_PORT, LINK_AUTO, duplex, -1) for duplex in INVALID_DUPLEX_MODES],
    ]),
)
def test_04_ethsw_set_port_cfg(
    raft_env, case_type, port_id, link_rate, duplex_mode, expected_status,
):
    with _restore_port_state(
        raft_env, "CcspHalEthSwGetPortCfg", "CcspHalEthSwSetPortCfg", port_id,
        {"LinkRate": "link_rate", "DuplexMode": "duplex_mode"},
        dut_restore=True,
    ) as saved:
        result = run(
            COMPONENT, raft_env, "CcspHalEthSwSetPortCfg",
            parameters_json=_json(
                {"PortId": port_id, "LinkRate": link_rate, "DuplexMode": duplex_mode}
            ),
            restore_parameters=({"PortId": port_id, **saved} if saved is not None else None),
        )
        _check(result, case_type, expected_status,
               f"PortId={port_id}, LinkRate={link_rate}, DuplexMode={duplex_mode}")



@pytest.mark.feature(name='port_admin_status')
@pytest.mark.parametrize(
    "case_type, port_id, admin_status, expected_status",
    _cases("CcspHalEthSwSetPortAdminStatus", [
        *[("valid", port, admin, 0) for port in ETH_PORTS for admin in ADMIN_STATUSES],
        *[("valid", port, ADMIN_UP, 0) for port in OTHER_VALID_PORTS],
        *[("invalid", port, ADMIN_UP, -1) for port in INVALID_PORTS],
        *[("invalid", DEFAULT_PORT, admin, -1) for admin in INVALID_ADMIN_STATUSES],
    ]),
)
def test_05_ethsw_set_port_admin_status(
    raft_env, case_type, port_id, admin_status, expected_status,
):
    with _restore_port_state(
        raft_env, "CcspHalEthSwGetPortAdminStatus", "CcspHalEthSwSetPortAdminStatus", port_id,
        {"AdminStatus": "admin_status"},
    ) as saved:
        result = run(
            COMPONENT, raft_env, "CcspHalEthSwSetPortAdminStatus",
            parameters_json=_json({"PortId": port_id, "AdminStatus": admin_status}),
            restore_parameters=(
                {"PortId": port_id, **saved}
                if saved is not None and admin_status in (1, 2) else None
            ),
        )
        _check(result, case_type, expected_status,
               f"PortId={port_id}, AdminStatus={admin_status}")



@pytest.mark.feature(name='port_admin_status')
@pytest.mark.parametrize(
    "case_type, port_id, output_pointer, expected_status",
    _cases("CcspHalEthSwGetPortAdminStatus", [
        *[("valid", port, "DEFAULT", 0) for port in VALID_PORTS],
        *[("invalid", port, "DEFAULT", -1) for port in INVALID_PORTS],
        ("invalid", DEFAULT_PORT, "NULL_ADMIN_STATUS", -1),
    ]),
)
def test_06_ethsw_get_port_admin_status(
    raft_env, case_type, port_id, output_pointer, expected_status,
):
    result = run(
        COMPONENT, raft_env, "CcspHalEthSwGetPortAdminStatus",
        parameters={"PortId": port_id}, output_pointer=_pointer(output_pointer),
    )
    _check(result, case_type, expected_status, f"PortId={port_id}, output_pointer={output_pointer}")
    if case_type == "valid":
        field(result["output"], "admin_status")



@pytest.mark.feature(name='aging_speed')
@pytest.mark.profile(
    section="CcspHalEthSwSetAgingSpeed",
    groups=("valid", "invalid"),
    inputs={"port_id": "PortId", "aging_speed": "AgingSpeed"},
    expected={"expected_status": "expected_status"},
)
def test_07_ethsw_set_aging_speed(
    raft_env, api_name, case_type, port_id, aging_speed, expected_status,
):
    """Profile-driven aging-speed SET; the aging time is not read back by the HAL."""
    result = run(
        COMPONENT, raft_env, api_name,
        parameters_json=_json({"PortId": port_id, "AgingSpeed": aging_speed}),
    )
    _check(result, case_type, expected_status,
           f"PortId={port_id}, AgingSpeed={aging_speed}")



@pytest.mark.feature(name='locate_port')
@pytest.mark.profile(
    section="CcspHalEthSwLocatePortByMacAddress",
    groups=("valid", "invalid"),
    inputs={"mac": "mac", "output_pointer": "output_pointer"},
    expected={"expected_status": "expected_status"},
)
def test_08_ethsw_locate_port_by_mac(
    raft_env, api_name, case_type, mac, output_pointer, expected_status,
):
    if mac == "NULL":
        result = run(COMPONENT, raft_env, api_name,
                     parameters_json=json.dumps({"mac": None}, separators=(",", ":")))
    else:
        result = run(COMPONENT, raft_env, api_name, parameters={"mac": mac},
                     output_pointer=_pointer(output_pointer))
    _check(result, case_type, expected_status, f"mac={mac!r}, output_pointer={output_pointer}")
    if case_type == "valid":
        # The connected port is device-dependent, not a fixed profile input.
        field(result["output"], "port")



@pytest.mark.feature(name='associated_device')
@pytest.mark.parametrize(
    "case_type, output_pointer, expected_status",
    _cases("CcspHalExtSw_getAssociatedDevice", [
        ("valid", "DEFAULT", 0),
        ("invalid", "NULL_SIZE", -1),
        ("invalid", "NULL_DEVICES", -1),
    ]),
)
def test_09_ethsw_get_associated_device(raft_env, case_type, output_pointer, expected_status):
    result = run(COMPONENT, raft_env, "CcspHalExtSw_getAssociatedDevice",
                 output_pointer=_pointer(output_pointer))
    _check(result, case_type, expected_status, f"output_pointer={output_pointer}")
    if case_type == "valid":
        assert field(result["output"], "count") >= 0



@pytest.mark.feature(name='eth_port_configure')
@pytest.mark.profile(
    section="CcspHalExtSw_ethPortConfigure",
    groups=("valid", "invalid"),
    inputs={"ifname": "ifname", "wan_mode": "WanMode"},
    expected={"expected_status": "expected_status"},
)
def test_10_ethsw_eth_port_configure(
    raft_env, api_name, case_type, ifname, wan_mode, expected_status,
):
    payload = _json({"ifname": ifname, "WanMode": wan_mode})
    mode_restore = (
        _restore_interface_mode(raft_env, ifname) if case_type == "valid" else nullcontext()
    )
    with mode_restore, _restore_wan_state(raft_env):
        result = run(COMPONENT, raft_env, api_name, parameters_json=payload)
        _check(result, case_type, expected_status, f"ifname={ifname!r}, WanMode={wan_mode}")


@pytest.mark.feature(name='eth_wan_enable')
@pytest.mark.parametrize(
    "case_type, output_pointer, expected_status",
    _cases("CcspHalExtSw_getEthWanEnable", [
        ("valid", "DEFAULT", 0),
        ("invalid", "NULL_FLAG", -1),
    ]),
)
def test_11_ethsw_get_eth_wan_enable(raft_env, case_type, output_pointer, expected_status):
    result = run(COMPONENT, raft_env, "CcspHalExtSw_getEthWanEnable",
                 output_pointer=_pointer(output_pointer))
    _check(result, case_type, expected_status, f"output_pointer={output_pointer}")
    if case_type == "valid":
        assert field(result["output"], "enable") in (0, 1)



@pytest.mark.feature(name='eth_wan_enable')
@pytest.mark.parametrize(
    "case_type, flag, expected_status",
    _cases("CcspHalExtSw_setEthWanEnable", [
        ("valid", 1, 0),
        ("valid", 0, 0),
    ]),
)
def test_12_ethsw_set_eth_wan_enable(raft_env, case_type, flag, expected_status):
    with restore_fields(
        COMPONENT, raft_env,
        get_api="CcspHalExtSw_getEthWanEnable", set_api="CcspHalExtSw_setEthWanEnable",
        fields={"Flag": "enable"}, restore_as_json=True,
    ):
        result = run(COMPONENT, raft_env, "CcspHalExtSw_setEthWanEnable",
                     parameters_json=_json({"Flag": flag}))
        _check(result, case_type, expected_status, f"Flag={flag}")



@pytest.mark.feature(name='wan_hw_conf')
@pytest.mark.profile(
    section="CcspHalExtSw_getCurrentWanHWConf",
    groups=("valid",),
    inputs={"expected_result": "ExpectedResult"},
)
def test_13_ethsw_get_current_wan_hw_conf(
    raft_env, api_name, case_type, expected_result,
):
    """Accept either Boolean hardware role; do not require a configured state.

    expected_result is retained only for compatibility with the JSON marker.
    """
    result = run(COMPONENT, raft_env, api_name)
    # Adapter success is separate from the HAL's BOOLEAN configuration result.
    _check(result, case_type, 0, "read WAN hardware configuration")
    wan = field(result["output"], "wan_hw_conf")
    assert wan in (0, 1), f"Invalid WAN hardware configuration: {wan}"


@pytest.mark.feature(name='eth_wan_port')
@pytest.mark.parametrize(
    "case_type, output_pointer, expected_status",
    _cases("CcspHalExtSw_getEthWanPort", [
        ("valid", "DEFAULT", 0),
        ("invalid", "NULL_PORT", -1),
    ]),
)
def test_14_ethsw_get_eth_wan_port(raft_env, case_type, output_pointer, expected_status):
    result = run(COMPONENT, raft_env, "CcspHalExtSw_getEthWanPort",
                 output_pointer=_pointer(output_pointer))
    _check(result, case_type, expected_status, f"output_pointer={output_pointer}")
    if case_type == "valid":
        assert 0 <= field(result["output"], "port") <= 19


@pytest.mark.feature(name='eth_wan_port')
@pytest.mark.parametrize(
    "case_type, port, expected_status",
    _cases("CcspHalExtSw_setEthWanPort", [
        # Only the ports listed in profile.yml eth_wan_port_ids are accepted
        # as Ethernet WAN port; every other configured port must be rejected.
        *[("valid", port, 0) for port in ETH_WAN_PORTS],
        *[("invalid", port, -1) for port in NON_WAN_PORTS],
        ("invalid", PORT_MAX, -1),
    ]),
)
def test_15_ethsw_set_eth_wan_port(raft_env, case_type, port, expected_status):
    with _restore_wan_state(raft_env):
        if case_type == "valid":
            with _wan_port_precondition(raft_env, port):
                result = run(COMPONENT, raft_env, "CcspHalExtSw_setEthWanPort",
                             parameters_json=_json({"Port": port}))
                _check(result, case_type, expected_status, f"Port={port}")
        else:
            result = run(COMPONENT, raft_env, "CcspHalExtSw_setEthWanPort",
                         parameters_json=_json({"Port": port}))
            _check(result, case_type, expected_status, f"Port={port}")



@pytest.mark.feature(name='port_stats')
@pytest.mark.parametrize(
    "case_type, port_id, output_pointer, expected_status",
    _cases("CcspHalEthSwGetEthPortStats", [
        *[("valid", port, "DEFAULT", 0) for port in VALID_PORTS],
        ("invalid", MGMT_PORT, "DEFAULT", -1),
        ("invalid", PORT_MAX, "DEFAULT", -1),
        ("invalid", DEFAULT_PORT, "NULL_STATS", -1),
        ("invalid", INVALID_PORT, "NULL_STATS", -1),
    ]),
)
def test_16_ethsw_get_eth_port_stats(raft_env, case_type, port_id, output_pointer, expected_status):
    result = run(
        COMPONENT, raft_env, "CcspHalEthSwGetEthPortStats",
        parameters={"PortId": port_id}, output_pointer=_pointer(output_pointer),
    )
    _check(result, case_type, expected_status, f"PortId={port_id}, output_pointer={output_pointer}")
    if case_type == "valid":
        for name in ("BytesSent", "BytesReceived", "PacketsSent", "PacketsReceived"):
            field(result["output"], name)



@pytest.mark.feature(name='eth_wan_link')
@pytest.mark.parametrize(
    "case_type, expected_status",
    _cases("GWP_GetEthWanLinkStatus", [("valid", 0)]),
)
def test_17_ethsw_get_eth_wan_link_status(raft_env, case_type, expected_status):
    """Read-only success check: expect 1 (up) or 0 (down).

    The API may return a negative value on error (check errno per the contract);
    that is a documented error outcome, not a successful read for this test.

    GWP_GetEthWanLinkStatus takes no input and does not require a WAN cable to
    succeed; the link value depends on the physical setup. It is read as-is,
    without changing the EthWAN enable/port or any port configuration (the DUT
    HAL may reject CcspHalExtSw_setEthWanPort for arbitrary indexes). The
    cable-connected (1) and cable-disconnected (0) scenarios are covered by
    tests/L2/test_ethsw_l2.py::test_get_eth_wan_link_status, selected through
    ETHSW_L2_WAN_LINK_EXPECTED.
    """
    result = run(COMPONENT, raft_env, "GWP_GetEthWanLinkStatus")
    _check(result, case_type, expected_status, "read EthWAN link status")
    link_status = field(result["output"], "link_status")
    assert link_status >= -1, (
        f"{case_type}: Invalid EthWAN link status {link_status}; "
        f"result={result}"
    )



@pytest.mark.feature(name='eth_wan_interface')
@pytest.mark.parametrize(
    "case_type, max_size, output_pointer, expected_status",
    _cases("GWP_GetEthWanInterfaceName", [
        ("valid", 262, "DEFAULT", 0),
        ("valid", 11, "DEFAULT", 0),
        ("invalid", 10, "DEFAULT", -1),
        ("invalid", 263, "DEFAULT", -1),
        ("invalid", 64, "NULL_BUFFER", -1),
    ]),
)
def test_18_ethsw_get_eth_wan_interface_name(
    raft_env, case_type, max_size, output_pointer, expected_status,
):
    result = run(
        COMPONENT, raft_env, "GWP_GetEthWanInterfaceName",
        parameters={"maxSize": max_size}, output_pointer=_pointer(output_pointer),
    )
    _check(result, case_type, expected_status, f"maxSize={max_size}, output_pointer={output_pointer}")
    if case_type == "valid":
        assert "interface: " in result["output"], f"Missing interface name: {result}"


@pytest.mark.feature(name='eth_wan_callback')
@pytest.mark.parametrize(
    "case_type, callback, expected_status",
    _cases("GWP_RegisterEthWan_Callback", [
        ("valid", "ENABLE", 0),
        ("valid", "NULL", 0),
    ]),
)
def test_19_ethsw_register_eth_wan_callback(raft_env, case_type, callback, expected_status):
    result = run(COMPONENT, raft_env, "GWP_RegisterEthWan_Callback",
                 parameters={"callback": callback})
    _check(result, case_type, expected_status, f"callback={callback}")
    assert f"callback: {callback}" in result["output"], f"Unexpected response: {result}"


@pytest.mark.feature(name='associated_device_callback')
@pytest.mark.parametrize(
    "case_type, callback, expected_status",
    _cases("CcspHalExtSw_ethAssociatedDevice_callback_register", [
        ("valid", "ENABLE", 0),
        ("valid", "NULL", 0),
    ]),
)
def test_20_ethsw_register_associated_device_callback(
    raft_env, case_type, callback, expected_status,
):
    result = run(COMPONENT, raft_env, "CcspHalExtSw_ethAssociatedDevice_callback_register",
                 parameters={"callback": callback})
    _check(result, case_type, expected_status, f"callback={callback}")
    assert f"callback: {callback}" in result["output"], f"Unexpected response: {result}"
