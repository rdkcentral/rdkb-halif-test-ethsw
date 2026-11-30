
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

"""EthSW-owned defaults and registration for the shared controller."""
from copy import deepcopy
import os
from pathlib import Path
import re
import yaml
from framework.configuration import Component
from framework import execution


def device_port_ids(root, name):
    path = Path(root) / "configs/profile.yml"
    try:
        ports = yaml.safe_load(path.read_text(encoding="utf-8"))[name]["port_ids"]
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        raise ValueError(f"Cannot load device port profile: {path}") from error
    if (not isinstance(ports, list) or not ports
            or any(type(port) is not int or not 1 <= port <= 18 for port in ports)
            or len(set(ports)) != len(ports)):
        raise ValueError(f"{path}: port_ids must be unique HAL port IDs in 1..18")
    return tuple(ports)


def device_unsupported_port_id(ports):
    """First HAL port in 1..18 that profile.yml does not list (None if all are listed).

    Used as the "unsupported by this DUT" negative input so that every port
    value in the test suite follows configs/profile.yml instead of a literal.
    """
    return next((port for port in range(1, 19) if port not in ports), None)


def device_protected_port_ids(root, name, ports):
    """Ports the controller must never disturb (e.g. the one carrying SSH).

    Optional ``protected_port_ids`` profile entry; defaults to no protection.
    """
    path = Path(root) / "configs/profile.yml"
    try:
        protected = yaml.safe_load(path.read_text(encoding="utf-8"))[name].get(
            "protected_port_ids") or []
    except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError) as error:
        raise ValueError(f"Cannot load device port profile: {path}") from error
    if (not isinstance(protected, list)
            or any(type(port) is not int or port not in ports for port in protected)
            or len(set(protected)) != len(protected)):
        raise ValueError(f"{path}: protected_port_ids must be a unique subset of port_ids")
    return tuple(protected)


def device_eth_wan_port_ids(root, name, ports):
    """Ports CcspHalExtSw_setEthWanPort accepts; every other port is invalid."""
    path = Path(root) / "configs/profile.yml"
    try:
        wan_ports = yaml.safe_load(path.read_text(encoding="utf-8"))[name]["eth_wan_port_ids"]
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        raise ValueError(f"Cannot load device Ethernet WAN port profile: {path}") from error
    if (not isinstance(wan_ports, list) or not wan_ports
            or any(type(port) is not int or port not in ports for port in wan_ports)
            or len(set(wan_ports)) != len(wan_ports)):
        raise ValueError(f"{path}: eth_wan_port_ids must be a non-empty unique subset of port_ids")
    return tuple(wan_ports)


def device_port_interfaces(root, name, ports):
    path = Path(root) / "configs/profile.yml"
    try:
        mapping = yaml.safe_load(path.read_text(encoding="utf-8"))[name]["port_interfaces"]
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        raise ValueError(f"Cannot load device interface mapping: {path}") from error
    if (not isinstance(mapping, dict)
            or any(type(port) is not int for port in mapping)
            or set(mapping) != set(ports)):
        raise ValueError(f"{path}: port_interfaces must map every configured port_id exactly")
    if any(not isinstance(interface, str) or not re.fullmatch(
            r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}", interface,
    ) for interface in mapping.values()):
        raise ValueError(f"{path}: port_interfaces contains an invalid Linux interface name")
    if len(set(mapping.values())) != len(mapping):
        raise ValueError(f"{path}: each port must map to a distinct Linux interface")
    return dict(mapping)


def device_features(root, name):
    path = Path(root) / "configs/profile.yml"
    features = yaml.safe_load(path.read_text(encoding="utf-8"))[name]["features"]
    expected = {"FEATURE_RDKB_WAN_MANAGER", "FEATURE_RDKB_AUTO_PORT_SWITCH"}
    if (not isinstance(features, dict) or set(features) != expected
            or any(type(value) is not bool for value in features.values())):
        raise ValueError(f"{path}: features must declare both HAL feature flags as booleans")
    return features


def adapt_port_profile(profile, ports):
    """Resolve JSON PortIds from the device profile.

    $port_ids expands a row over all configured ports; expanded groups receive
    sequential Case_IDs in profile order. $port_id selects the first configured
    port for tests of another invalid input. $unsupported_port_id selects the
    first HAL port (1..18) missing from the profile; the row is dropped when
    the profile lists every port. Numeric overrides keep their IDs, excluding
    unsupported valid-range ports but retaining invalid port IDs.
    """
    profile = deepcopy(profile)
    unsupported = device_unsupported_port_id(ports)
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
                elif port == "$port_id":
                    case["parameters"]["PortId"] = ports[0]
                    cases.append(case)
                elif port == "$unsupported_port_id":
                    if unsupported is not None:
                        case["parameters"]["PortId"] = unsupported
                        cases.append(case)
                elif port not in range(1, 19) or port in ports:
                    cases.append(case)
            if expanded:
                for number, case in enumerate(cases, 1):
                    if isinstance(case, dict):
                        case["Case_ID"] = number
            group["cases"] = cases
    return profile


def create_component(controller_root):
    root = Path(controller_root)
    dut_root = root
    name = "ethsw"
    env_prefix = f"{name.upper()}_VL"
    ports = device_port_ids(root, name)

    def executable(filename):
        for directory in (dut_root / "build-run", dut_root / "install-run/bin"):
            candidate = directory / filename
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
        return dut_root / "build-run" / filename

    profile = root / f"configs/{name}_hal.json"
    return Component(
        name=name, profile=profile,
        cli=os.environ.get(f"{env_prefix}_DUT_CLI") or str(executable(f"{name}_cli")),
        server=Path(os.environ.get(f"{env_prefix}_SERVER") or executable(f"{name}_vl")).expanduser(),
        socket_path=os.environ.get(f"{env_prefix}_SOCKET_PATH") or f"/tmp/{name}_vl-run.sock",
        log=root / f"logs/{name}/backend.log",
        command_builder=execution.build_command, readiness=execution.responsive,
        startup=execution.startup, preflight=execution.preflight,
        options={"selector": f"--{name}-api", "magic": 0x45535731, "port_ids": ports,
                 "unsupported_port_id": device_unsupported_port_id(ports),
                 "protected_port_ids": device_protected_port_ids(root, name, ports),
                 "eth_wan_port_ids": device_eth_wan_port_ids(root, name, ports),
                 "port_interfaces": device_port_interfaces(root, name, ports),
                 "features": device_features(root, name)},
        profile_adapter=lambda profile: adapt_port_profile(profile, ports),
    )
