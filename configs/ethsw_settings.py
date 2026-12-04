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

"""Ethernet-switch component registration for the shared controller, plus the
switch topology, profile adaptation, and collection safety policy.

``framework.core.configuration.create_settings`` discovers this module from its
file name and calls ``create_component``; the module is also registered as a
pytest plugin via ``Component.pytest_plugin`` because it defines hooks.
"""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import re

import pytest
import yaml

from framework.core.configuration import get_settings, make_component

TOPOLOGY_FILE = "configs/HUB6_profile.yml"

WRITE_APIS = {
    "CcspHalEthSwInit", "CcspHalEthSwSetPortCfg",
    "CcspHalEthSwSetPortAdminStatus", "CcspHalEthSwSetAgingSpeed",
    "CcspHalExtSw_ethPortConfigure", "CcspHalExtSw_setEthWanEnable",
    "CcspHalExtSw_setEthWanPort", "GWP_RegisterEthWan_Callback",
    "CcspHalExtSw_ethAssociatedDevice_callback_register",
}

GLOBAL_WAN_APIS = {
    "CcspHalExtSw_ethPortConfigure", "CcspHalExtSw_setEthWanEnable",
    "CcspHalExtSw_setEthWanPort",
}


def device_unsupported_port_id(ports):
    return next((port for port in range(1, 19) if port not in ports), None)


def adapt_port_profile(profile, ports, wan_interfaces=()):
    profile = deepcopy(profile)
    wan_cases = profile.get("CcspHalExtSw_ethPortConfigure", {}).get("valid", {}).get("cases", [])
    expanded_wan_cases = []
    for case in wan_cases:
        if case.get("parameters", {}).get("ifname") == "$eth_wan_interfaces":
            for ifname in wan_interfaces:
                row = deepcopy(case)
                row["parameters"]["ifname"] = ifname
                expanded_wan_cases.append(row)
        else:
            expanded_wan_cases.append(case)
    if wan_cases:
        for number, case in enumerate(expanded_wan_cases, 1):
            case["Case_ID"] = number
        profile["CcspHalExtSw_ethPortConfigure"]["valid"]["cases"] = expanded_wan_cases
    for section in profile.values():
        if not isinstance(section, dict) or "PortId" not in section.get("columns", []):
            continue
        for category in ("valid", "invalid"):
            group = section.get(category)
            if not isinstance(group, dict) or not isinstance(group.get("cases"), list):
                continue
            cases, expanded = [], False
            for case in group["cases"]:
                parameters = case.get("parameters") if isinstance(case, dict) else None
                port = parameters.get("PortId") if isinstance(parameters, dict) else None
                if port == "$port_ids":
                    expanded = True
                    for port_id in ports:
                        row = deepcopy(case)
                        row["parameters"]["PortId"] = port_id
                        cases.append(row)
                elif port in ("$port_id", "$unsupported_port_id"):
                    selected = ports[0] if port == "$port_id" else device_unsupported_port_id(ports)
                    if selected is not None:
                        case["parameters"]["PortId"] = selected
                        cases.append(case)
                elif port not in range(1, 19) or port in ports:
                    cases.append(case)
            if expanded:
                for number, case in enumerate(cases, 1):
                    case["Case_ID"] = number
            group["cases"] = cases
    return profile


def integrate_component(component, root):
    path = Path(root) / TOPOLOGY_FILE
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))["ethsw"]
    except (OSError, KeyError, TypeError, yaml.YAMLError) as error:
        raise ValueError(f"Cannot load Ethernet-switch topology: {path}") from error
    if not isinstance(data, dict):
        raise ValueError(f"{path}: ethsw must be a mapping")
    ports = data.get("port_ids")
    if (not isinstance(ports, list) or not ports
            or any(type(port) is not int or not 1 <= port <= 18 for port in ports)
            or len(set(ports)) != len(ports)):
        raise ValueError(f"{path}: port_ids must be unique integers in 1..18")
    for key in ("protected_port_ids", "eth_wan_port_ids"):
        values = data.get(key)
        if (not isinstance(values, list)
                or any(type(port) is not int or port not in ports for port in values)
                or len(set(values)) != len(values)
                or (key == "eth_wan_port_ids" and not values)):
            raise ValueError(f"{path}: invalid {key} subset")
    mapping = data.get("port_interfaces")
    if (not isinstance(mapping, dict) or set(mapping) != set(ports)
            or any(type(port) is not int for port in mapping)
            or any(not isinstance(name, str) or not re.fullmatch(
                r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", name) for name in mapping.values())
            or len(set(mapping.values())) != len(mapping)):
        raise ValueError(f"{path}: port_interfaces must uniquely map every port")
    features = data.get("features")
    if (not isinstance(features, dict) or set(features) != {
            "FEATURE_RDKB_WAN_MANAGER", "FEATURE_RDKB_AUTO_PORT_SWITCH"}
            or any(type(value) is not bool for value in features.values())):
        raise ValueError(f"{path}: declare both feature flags as booleans")
    for key in ("hardware_approved", "out_of_band_management"):
        if type(data.get(key)) is not bool:
            raise ValueError(f"{path}: {key} must be a boolean")
    if type(data.get("wan_writes_approved", False)) is not bool:
        raise ValueError(f"{path}: wan_writes_approved must be a boolean")
    if type(data.get("ethwan_link_precondition", False)) is not bool:
        raise ValueError(f"{path}: ethwan_link_precondition must be a boolean")
    aging = data.get("aging_restore_speed")
    if aging is not None and (type(aging) is not int or aging < 0):
        raise ValueError(f"{path}: aging_restore_speed must be null or a non-negative integer")
    protected_names = {mapping[port] for port in data["protected_port_ids"]}
    wan_interfaces = data.get("wan_interfaces", [])
    if (not isinstance(wan_interfaces, list)
            or any(not isinstance(name, str) for name in wan_interfaces)
            or protected_names & set(wan_interfaces)):
        raise ValueError(
            f"{path}: wan_interfaces must be a list of names, none of a protected port")
    options = {
        **component.options, **data,
        "port_ids": tuple(ports),
        "protected_port_ids": tuple(data["protected_port_ids"]),
        "eth_wan_port_ids": tuple(data["eth_wan_port_ids"]),
        "unsupported_port_id": device_unsupported_port_id(ports),
        "aging_restore_speed": aging,
        "wan_writes_approved": bool(data.get("wan_writes_approved", False)),
        "ethwan_link_precondition": bool(data.get("ethwan_link_precondition", False)),
        "wan_interfaces": tuple(wan_interfaces),
    }
    return replace(
        component, options=options, pytest_plugin=__name__,
        profile_adapter=lambda profile: adapt_port_profile(
            profile, ports,
            tuple(mapping[port] for port in data["eth_wan_port_ids"]),
        ),
    )


def create_component(controller_root):
    """Entry point used by the framework to build the component registry."""
    component = make_component(
        "ethsw", controller_root,
        selector="--ethsw-api", magic=0x45535731,
        readiness_api="CcspHalExtSw_getEthWanEnable",
    )
    return integrate_component(component, controller_root)


def wan_write_reason(api, parameters, options):
    """Skip reason for a global WAN write, or None when it cannot reach a protected port.

    Evaluated only after the per-parameter protected-port check has passed, so
    setEthWanPort cases naming a protected port never arrive here.
    """
    protected = set(options["protected_port_ids"])
    if not options["wan_writes_approved"]:
        return "Global WAN changes require wan_writes_approved in the DUT profile"
    if api == "CcspHalExtSw_setEthWanEnable":
        if protected & set(options["eth_wan_port_ids"]):
            return "The configured WAN port is a protected management port"
        return None
    if api == "CcspHalExtSw_ethPortConfigure":
        if parameters.get("case_type") != "valid":
            return None  # the HAL rejects invalid input without changing state
        ifname = parameters.get("ifname")
        port = next((port for port, name in options["port_interfaces"].items()
                     if name == ifname), None)
        if port in protected:
            return "ethPortConfigure targets a protected management port"
        if port is None and ifname not in options["wan_interfaces"]:
            return f"ethPortConfigure interface {ifname!r} is not listed in wan_interfaces"
        return None
    return None


def pytest_collection_modifyitems(config, items):
    """Derive dut_write markers and apply topology safety skips for ethsw tests."""
    component = get_settings().components.get("ethsw")
    if component is None:
        return
    options = component.options
    for item in items:
        marker = item.get_closest_marker("component")
        if marker is None or marker.args != ("ethsw",):
            continue
        case = item.get_closest_marker("hal_case")
        api = case.kwargs.get("api") if case else None
        parameters = getattr(getattr(item, "callspec", None), "params", {})
        api = api or parameters.get("api_name")
        l2 = item.get_closest_marker("L2") is not None
        write = l2 or api in WRITE_APIS
        reason = None
        if not options["hardware_approved"]:
            reason = f"Verify {TOPOLOGY_FILE} on HUB6 and approve hardware_approved first"
        elif write:
            item.add_marker(pytest.mark.dut_write)
            if not config.getoption("--allow-dut-state-changes"):
                reason = "Ethernet-switch writes require --allow-dut-state-changes"
            elif not options["out_of_band_management"]:
                reason = "Ethernet-switch scenarios require confirmed out-of-band management"
            elif set(options["port_ids"]) <= set(options["protected_port_ids"]):
                reason = "No approved non-management Ethernet-switch test port"
            elif parameters.get("port_id", parameters.get("port")) in options["protected_port_ids"]:
                reason = "Ethernet-switch write targets a protected management port"
            elif api in GLOBAL_WAN_APIS:
                reason = wan_write_reason(api, parameters, options)
        features = options["features"]
        if api == "CcspHalExtSw_getCurrentWanHWConf" and not features["FEATURE_RDKB_AUTO_PORT_SWITCH"]:
            reason = "DUT profile disables FEATURE_RDKB_AUTO_PORT_SWITCH"
        if api == "CcspHalExtSw_ethPortConfigure" and not all(features.values()):
            reason = "ethPortConfigure requires both configured HAL feature flags"
        # The HAL has no aging getter: invalid cases never change state, but a
        # valid SET needs an approved profile value to write back afterwards.
        if (not l2 and api == "CcspHalEthSwSetAgingSpeed"
                and parameters.get("case_type") == "valid"
                and options["aging_restore_speed"] is None):
            reason = "Valid aging SET needs aging_restore_speed in the DUT profile"
        if reason:
            item.add_marker(pytest.mark.skip(reason=reason))

