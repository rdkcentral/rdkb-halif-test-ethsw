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

"""VL backend support, testcase helpers, and isolated RAFT execution."""
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import re
import shlex
import socket
import struct
import time
import subprocess
import sys
import tempfile
from time import perf_counter
import uuid
from .configuration import get_settings
from .reporting import RUN_ENV, assert_equal, emit, private_write, redact

logger = logging.getLogger(__name__)


# VL wire protocol (mirrors cli/vl_generic.h).
# Header: three network-order uint32 words (magic, type, size).
FRAME_HEADER_FORMAT = "!III"
FRAME_HEADER_SIZE = struct.calcsize(FRAME_HEADER_FORMAT)
VL_MSG_ACK = 2
VL_MSG_REQUEST = 3
VL_MSG_RESPONSE = 4
VL_REQ_HAL = 1
VL_MAX_PAYLOAD = 8192
VL_STATUS_OK = 0
# Request payload: type byte + command text + NUL; response: status byte + text + NUL.
LIST_APIS_PAYLOAD = bytes([VL_REQ_HAL]) + b"--list-apis\0"
MIN_RESPONSE_SIZE = 2
PROBE_TIMEOUT_SECONDS = 0.5

# RAFT bridge execution limits.
MIN_COMMAND_TIMEOUT_SECONDS = 1
MAX_COMMAND_TIMEOUT_SECONDS = 300
BRIDGE_STARTUP_GRACE_SECONDS = 90
MAX_EXIT_CODE = 255
PRIVATE_FILE_UMASK = 0o077
PRIVATE_DIR_MODE = 0o700

# SSH auto-recovery. When the bridge cannot even open a shell on the DUT
# (e.g. the DUT's dropbear crashes during authentication), the command is
# retried after an optional recovery command is sent over a NON-SSH console
# (a serial console named ETHSW_SSH_RECOVERY_CONSOLE in the rack config).
# All values can be overridden through the environment.
SSH_RETRY_ATTEMPTS = max(1, int(os.environ.get("ETHSW_SSH_RETRY_ATTEMPTS", "3")))
SSH_RETRY_DELAY_SECONDS = max(0.0, float(os.environ.get("ETHSW_SSH_RETRY_DELAY", "5")))
SSH_RECOVERY_CONSOLE = os.environ.get("ETHSW_SSH_RECOVERY_CONSOLE", "recovery").strip()
# Restart the DUT SSH daemon (dropbear on RDK-B images). Kill leftover
# per-connection instances, then restart the systemd socket unit (socket
# activated images), else the init script, else relaunch on the port.
SSH_RESTART_COMMAND = ("(killall dropbear; sleep 1; systemctl restart dropbear.socket "
                       "|| /etc/init.d/dropbear restart || dropbear -p 10022) 2>&1")
# Full override of the generated recovery command (see recovery_command()).
SSH_RECOVERY_COMMAND = os.environ.get("ETHSW_SSH_RECOVERY_COMMAND", "").strip()
SSH_RECOVERY_TIMEOUT_SECONDS = 30
SSH_RECOVERY_SETTLE_SECONDS = max(0.0, float(os.environ.get("ETHSW_SSH_RECOVERY_SETTLE", "3")))
BRIDGE_ERRORS = {"transport", "timeout", "incomplete_capture", "malformed_capture",
                 "raft_failure", "recovery_unavailable"}

# An explicit recovery hook takes precedence over the bundled DUT server.
# Recovery never kills a process or replaces a live listening endpoint.
VL_RECOVERY_COMMAND_ENV = "ETHSW_VL_RECOVERY_COMMAND"
VL_RECOVERY_PROBES = 3
VL_RECOVERY_DELAY_SECONDS = 1


def vl_connect_failed(result):
    """The CLI failed before sending any request, not during send/receive."""
    return (result.get("returncode") == 1
            and isinstance(result.get("output"), str)
            and re.fullmatch(r"Connect to VL: [^\r\n]+",
                             result["output"].strip()) is not None)


def vl_ready(result):
    """Require the configured CLI's protocol-level API discovery response."""
    output = result["output"]
    return (result["returncode"] == 0
            and re.findall(r"(?m)^status:[ \t]*(-?\d+)[ \t]*\r?$", output) == ["0"]
            and re.search(r"(?m)^api: \S+", output) is not None)


def vl_exchange_failed(result):
    """A sent request lost its reply; never replay it or invent HAL status."""
    return (result.get("returncode") != 0
            and isinstance(result.get("output"), str)
            and re.fullmatch(r"VL exchange: [^\r\n]+",
                             result["output"].strip()) is not None)


def backend_recovery_command(component):
    """Start the bundled DUT server, removing only an unbound stale socket."""
    server = str(Path(component.cli).with_name(f"{component.name}_vl"))
    # An explicitly configured server path also applies to remote recovery.
    server = os.environ.get(f"{component.name.upper()}_VL_SERVER") or server
    path = shlex.quote(component.socket_path)
    launch = shlex.join([server, f"--socket={component.socket_path}"])
    return (
        f"test -x {shlex.quote(server)} && command -v nohup >/dev/null && "
        "test -r /proc/net/unix || exit 1; "
        f"awk -v endpoint={path} "
        "'NR > 1 && $8 == endpoint { found=1 } END { exit !found }' "
        "/proc/net/unix; "
        # Exit 1 from awk means absent; other failures must not allow removal.
        'rc=$?; if test "$rc" != 1; then exit 1; fi; '
        f"if test -e {path} || test -L {path}; then "
        f"test ! -L {path} && test -S {path} && rm -- {path} || exit 1; fi; "
        f"(ulimit -c 0; nohup {launch} </dev/null >/dev/null 2>&1 &)"
    )


def recovery_command(component):
    """Shell command sent over the recovery console when the DUT SSH link is lost.

    ETHSW_SSH_RECOVERY_COMMAND replaces the whole command. Otherwise every
    profile.yml protected_port_ids port (the LAN port carrying the controller
    SSH session) is re-enabled through the HAL CLI first, because an
    admin-downed link port is the usual reason SSH stops answering; the SSH
    daemon is restarted afterwards. The CLI needs the DUT VL backend socket.
    """
    if SSH_RECOVERY_COMMAND:
        return SSH_RECOVERY_COMMAND
    steps = [
        command(component.name, "CcspHalEthSwSetPortAdminStatus",
                parameters={"PortId": port, "AdminStatus": 0}) + " 2>&1"
        for port in component.options.get("protected_port_ids", ())
    ]
    steps.append(SSH_RESTART_COMMAND)
    return "; ".join(steps)


def ssh_unavailable(payload):
    """True when the bridge failed before a remote shell was ever ready.

    That is the signature of a dead/crashing SSH daemon (or an unreachable
    DUT); failures after the command was sent are never retried because the
    remote command may already have changed DUT state.
    """
    if not isinstance(payload, dict) or payload.get("passed") is True:
        return False
    transport = payload.get("transport")
    transport = transport if isinstance(transport, dict) else {}
    return (payload.get("error") in (None, "transport", "raft_failure")
            and transport.get("shell_ready") is not True
            and transport.get("command_sent") is not True)


# VL command construction and backend readiness

def responsive(component):
    # Probe protocol identity, not merely an accepting socket.
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            deadline = time.monotonic() + PROBE_TIMEOUT_SECONDS
            conn.settimeout(PROBE_TIMEOUT_SECONDS)
            conn.connect(component.socket_path)
            payload = LIST_APIS_PAYLOAD
            def exact(size):
                result = b""
                while len(result) < size:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise OSError("Probe deadline expired")
                    conn.settimeout(remaining)
                    chunk = conn.recv(size - len(result))
                    if not chunk:
                        raise OSError("Incomplete probe")
                    result += chunk
                return result
            magic = component.options["magic"]
            conn.sendall(struct.pack(FRAME_HEADER_FORMAT, magic, VL_MSG_REQUEST, len(payload)))
            if struct.unpack(FRAME_HEADER_FORMAT, exact(FRAME_HEADER_SIZE)) != (magic, VL_MSG_ACK, 0):
                return False
            conn.sendall(payload)
            reply_magic, kind, size = struct.unpack(FRAME_HEADER_FORMAT, exact(FRAME_HEADER_SIZE))
            if (reply_magic != magic or kind != VL_MSG_RESPONSE
                    or not MIN_RESPONSE_SIZE <= size <= VL_MAX_PAYLOAD):
                return False
            conn.sendall(struct.pack(FRAME_HEADER_FORMAT, magic, VL_MSG_ACK, 0))
            data = exact(size)
            return data[0] == VL_STATUS_OK and data[-1] == 0 and b"status: 0\n" in data and b"api: " in data
    except (OSError, ValueError):
        return False


def startup(component):
    return [str(component.server), f"--socket={component.socket_path}"]

def build_command(component, api, parameters_json=None, *, output_pointer=None, parameters=None):
    """Build one shared-CLI request with explicit component routing settings."""
    if parameters is not None:
        if not isinstance(parameters, dict):
            raise ValueError("parameters must be a field-name mapping")
        if parameters and parameters_json is not None:
            raise ValueError("Cannot mix JSON and named CLI parameters")
        for name, value in parameters.items():
            if (not isinstance(name, str)
                    or re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", name) is None
                    or name in {"json", "socket", "magic", "component", "api-option", "api", "help", "output-pointer", "list-apis"}
                    or name.endswith("-api")
                    or "--" + name == component.options["selector"]):
                raise ValueError("Invalid or reserved CLI field name")
            if (not isinstance(value, (str, int, float)) or isinstance(value, bool)
                    or chr(0) in str(value)):
                raise ValueError("CLI field values must be strings or numbers without NUL")
    settings = component
    args = [
        settings.cli,
        f"--component={settings.name}",
        f"--socket={settings.socket_path}",
        "--api=" + api,
    ]
    if parameters_json is not None:
        args.append(f"--json={parameters_json}")
    for name, value in (parameters or {}).items():
        args.append(f"--{name}={value}")
    if output_pointer is not None:
        args.append(f"--output-pointer={output_pointer}")
    # Quote each argv item for the target POSIX shell, preserving JSON quotes
    # and keeping spaces/metacharacters inside the original argument.
    return shlex.join(args)


def preflight(component):
    if os.path.lexists(component.socket_path):
        raise RuntimeError(f"{component.name} socket exists but is not responsive; inspect manually")


# Testcase execution and state restoration

# Used by: L1, L2, and future levels.
def command(component, api, parameters_json=None, *, output_pointer=None, parameters=None):
    """Delegate request encoding to the configured component adapter."""
    settings = get_settings().components[component]
    return settings.command_builder(settings, api, parameters_json,
        output_pointer=output_pointer, parameters=parameters)

# Used by: L1, L2, and future levels.
def run(component, raft_env, api, parameters_json=None, *, output_pointer=None, parameters=None,
        restore_parameters=None):
    """Execute the constructed CLI command using the configured RAFT transport.

    Return {"output": text, "returncode": int}; nonzero CLI exits remain data
    so negative tests can inspect them. Transport/capture failures raise.
    VL connect failures permit one safe retry after verified recovery.
    Lost replies trigger backend recovery without replaying the failed API.
    """
    payload = parameters_json
    if parameters_json is not None:
        try:
            payload = json.loads(parameters_json)
        except (ValueError, TypeError):
            pass  # Malformed JSON may be an intentional test input.
    inputs = {"api": api}
    if parameters_json is not None:
        inputs["payload"] = payload
    if parameters is not None and parameters != {}:
        inputs["parameters"] = parameters
    if output_pointer is not None:
        inputs["output_pointer"] = output_pointer
    emit("INPUT", inputs)
    try:
        cmd = command(component, api, parameters_json, output_pointer=output_pointer,
                      parameters=parameters)
    except Exception as exc:
        emit("COMMAND", str(exc), "error")
        raise
    emit("COMMAND", cmd)
    logger.info("CLI Command: %s", cmd)
    started = perf_counter()
    try:
        restore = (None if restore_parameters is None else
                   command(component, api, parameters=restore_parameters))
        result = raft_env.run_vl_command(cmd, restore=restore)
    except Exception as exc:
        emit("RAFT", str(exc), "error", perf_counter() - started)
        raise
    code = result["returncode"]
    emit("RAFT", f"capture=complete | cli_exit={code} (observed)",
         "complete", perf_counter() - started)
    emit("RESPONSE", result["output"])
    logger.info("CLI Response:\n%s", result["output"])
    if vl_exchange_failed(result):
        message = (
            f"VL connection lost while executing {api}; no HAL response was received. "
            "Backend recovery was attempted; this API was not replayed."
        )
        emit("BACKEND", message, "error")
        raise RuntimeError(message)
    if code != 0 and "Connect to VL:" in result["output"]:
        endpoint = get_settings().components[component]
        message = (
            f"DUT VL backend unavailable for {component}: CLI {endpoint.cli}, "
            f"socket {endpoint.socket_path}. The API did not reach the HAL. "
            "Check the server on the DUT and use the same socket path in "
            "ETHSW_VL_SOCKET_PATH; automatic reconnection did not restore it. "
            "Automatic DUT server recovery failed; verify the deployed server "
            f"beside the CLI or override it with {VL_RECOVERY_COMMAND_ENV}."
        )
        emit("BACKEND", message, "error")
        raise RuntimeError(message)
    return result

# Used by: L1, L2, and future levels.
def field(response, name):
    """Read exactly one integer field from CLI text, e.g. status: 0."""
    values = re.findall(rf"(?m)^{re.escape(name)}:[ \t]*(-?\d+)[ \t]*\r?$", response)
    if len(values) != 1:
        emit("PARSE", f"Expected exactly one integer {name} field", "error")
    assert len(values) == 1, f"Expected exactly one integer {name} field"
    return int(values[0])


# Used by: tests that must snapshot/restore text state (URL, filename, ...).
def text_field(response, name):
    """Read exactly one single-line text field from CLI text, e.g. url: https://host/x."""
    values = re.findall(rf"(?m)^{re.escape(name)}:[ \t]*(.*?)[ \t]*\r?$", response)
    if len(values) != 1:
        emit("PARSE", f"Expected exactly one text {name} field", "error")
    assert len(values) == 1, f"Expected exactly one text {name} field"
    return values[0]


@contextmanager
def restore_fields(component, raft_env, *, get_api, set_api, fields,
                   restore_as_json=False, text_fields=None):
    """Save GET fields and restore them after the testcase block.

    fields maps SET parameter names to integer GET response field names.
    text_fields (optional) does the same for text-valued fields; pass
    fields={} when only text fields are restored. Snapshot and cleanup
    require API status zero; test-result assertions stay in the caller. No
    CLI-exit or value-readback checks are performed. If both the test and
    cleanup fail, exception chaining retains both tracebacks.
    """
    text_fields = text_fields or {}
    mappings = (fields, text_fields)
    if (any(not isinstance(mapping, dict) for mapping in mappings)
            or not (fields or text_fields)
            or set(fields) & set(text_fields)
            or any(not isinstance(key, str) or not key
                   or not isinstance(value, str) or not value
                   for mapping in mappings for key, value in mapping.items())):
        raise ValueError("fields must map SET parameter names to GET field names")
    snapshot = run(component, raft_env, get_api)
    if field(snapshot["output"], "status") != 0:
        raise RuntimeError(f"Snapshot failed: {get_api}")
    original = {
        parameter: field(snapshot["output"], response_field)
        for parameter, response_field in fields.items()
    }
    original.update({
        parameter: text_field(snapshot["output"], response_field)
        for parameter, response_field in text_fields.items()
    })
    test_error = None
    try:
        yield
    except Exception as error:
        test_error = error
        raise
    finally:
        try:
            if restore_as_json:
                restored = run(
                    component, raft_env, set_api,
                    parameters_json=json.dumps(original, separators=(",", ":")),
                )
            else:
                restored = run(component, raft_env, set_api, parameters=original)
            if field(restored["output"], "status") != 0:
                raise RuntimeError(f"Restoration failed: {set_api}")
        except Exception as cleanup_error:
            if test_error is not None:
                raise cleanup_error from test_error
            raise


@contextmanager
def _raft_logs(settings, component):
    """Keep private, redacted bridge/native logs outside console capture."""
    root = settings.root / "logs"
    run = os.environ.get(RUN_ENV)
    parent = Path(run) if run else root
    if not parent.resolve().is_relative_to(root.resolve()):
        raise RuntimeError("RAFT logs must remain under the controller logs folder")
    parent = parent / "raft"
    parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    directory = Path(tempfile.mkdtemp(prefix=component + "-", dir=parent))
    try:
        yield directory
    finally:
        # Native RAFT handlers can include console/session details too.
        for path in directory.rglob("*"):
            if path.is_file() and not path.is_symlink():
                private_write(path, redact(path.read_text(encoding="utf-8", errors="replace")))


# RAFT environment (the bridge itself remains in raft_bridge.py)

class RaftEnvironment:
    """Execute each command in a fresh RAFT console session on the DUT.

    The fixture passes the rack config selected by RAFT_CONFIG. With an SSH
    console in that config, raft_bridge.py sends the command over SSH; this
    class itself only starts the local RAFT bridge subprocess.
    """

    # Fixtures create fresh environments; remember missing consoles across them.
    _missing_recovery_consoles = set()

    def __init__(self, config, component):
        if component not in get_settings().components:
            raise ValueError("Unknown component")
        self.component = component
        self.settings = get_settings()
        self.config = Path(config).expanduser().resolve()
        if not self.config.is_file():
            raise FileNotFoundError(f"RAFT config not found: {self.config}")

    def _backend_probe_command(self):
        component = self.settings.components[self.component]
        return shlex.join([
            component.cli, f"--component={component.name}",
            f"--socket={component.socket_path}", "--list-apis",
        ])

    def _recover_vl(self):
        """Reconnect to this endpoint, restarting an unavailable DUT backend.

        Probes are read-only and bypass run_vl_command to prevent recursion.
        A hook runs through the existing RAFT transport, never on the host.
        Unknown/capture failures propagate without replaying the API command.
        """
        probe = self._backend_probe_command()
        hook = (os.environ.get(VL_RECOVERY_COMMAND_ENV, "").strip()
                or backend_recovery_command(self.settings.components[self.component]))
        emit("RECOVERY", f"Checking VL endpoint for {self.component}")
        for attempt in range(VL_RECOVERY_PROBES):
            if attempt:
                time.sleep(VL_RECOVERY_DELAY_SECONDS)
            result = self.run_command_result(probe)
            if vl_ready(result):
                emit("RECOVERY", "VL connection restored and readiness verified", "complete")
                return True
            # Do not manage a responding but incompatible/misconfigured server.
            if not vl_connect_failed(result):
                break
            if attempt == 0 and hook:
                emit("RECOVERY", "Running DUT VL backend recovery")
                recovered = self.run_command_result(hook)
                if recovered["returncode"] != 0:
                    emit("RECOVERY", "DUT VL recovery command failed", "error")
                    return False
        emit("RECOVERY", "VL backend remains unavailable; API not replayed", "error")
        return False

    def run_vl_command(self, command, *, restore=None):
        """Retry once only after a complete, pre-request VL connect failure.

        For guarded SETs a successful saved restoration is required before
        run_command_with_restore returns. A lost/ambiguous result never reaches
        this retry gate. Every retry of a guarded SET arms a fresh watchdog.
        """
        def execute():
            if restore is None:
                return self.run_command_result(command)
            return self.run_command_with_restore(command, restore)

        result = execute()
        if vl_connect_failed(result) and self._recover_vl():
            emit("RECOVERY", "Retrying unsent VL request once")
            result = execute()
        if vl_exchange_failed(result):
            emit("RECOVERY", "VL reply lost; recovering backend without replaying API", "error")
            self._recover_vl()
        return result

    def ensure_backend_ready(self):
        """Probe/recover the configured DUT endpoint, never the controller."""
        component = self.settings.components[self.component]
        probe = self._backend_probe_command()
        emit("BACKEND", f"DUT readiness probe: {probe}")
        result = self.run_vl_command(probe)
        output = result["output"]
        if not vl_ready(result):
            message = (
                f"DUT VL backend readiness failed for {component.name}: "
                f"CLI {component.cli}, socket {component.socket_path}, "
                f"cli_exit={result['returncode']}. No API testcase was sent. "
                "Check the DUT server process, its linked HAL libraries and socket; "
                f"optional DUT recovery uses {VL_RECOVERY_COMMAND_ENV}. "
                f"Probe response: {output.strip() or '<empty>'}"
            )
            emit("BACKEND", message, "error")
            raise RuntimeError(message)
        emit("BACKEND", "DUT VL backend ready", "complete")

    def _invoke_bridge(self, command, timeout, console=None):
        """Run raft_bridge.py once and return (process_returncode, payload).

        payload is the parsed result.json (a dict) or None when the bridge
        left no readable result. console optionally names a rack-config
        console (e.g. a serial "recovery" console) instead of the default
        SSH console. Never raises for remote failures; only for local
        timeout/process problems.
        """
        def diagnostics(stdout="", stderr=""):
            def text(value):
                return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")
            captured = text(stdout) + "\n" + text(stderr)
            if captured.strip():
                identity = os.environ.get("PYTEST_CURRENT_TEST", "capability discovery")
                private_write(log_dir / "bridge.log", redact(
                    f"--- RAFT diagnostics: {self.component} | {identity} ---\n" + captured))
        with tempfile.TemporaryDirectory(prefix="raft-command-") as directory, \
                _raft_logs(self.settings, self.component) as log_dir:
            # Controller-local bridge results, NOT the API request payload.
            # Inline request JSON stays inside RAFT_BRIDGE_COMMAND.
            path = Path(directory) / "result.json"
            # Transfer the command through the environment, not a local shell.
            env = os.environ.copy()
            env.update(RAFT_BRIDGE_RUNTIME=str(self.settings.raft_root),
                       RAFT_BRIDGE_COMMAND=command, RAFT_BRIDGE_TIMEOUT=str(timeout),
                       RAFT_BRIDGE_RESULT=str(path),
                       RAFT_BRIDGE_LOG_DIR=str(log_dir))
            env.pop("RAFT_BRIDGE_CONSOLE", None)
            if console:
                env["RAFT_BRIDGE_CONSOLE"] = console
            try:
                result = subprocess.run(
                    [sys.executable, str(Path(__file__).with_name("raft_bridge.py")),
                     "--config", str(self.config)], cwd=self.settings.root, env=env,
                    capture_output=True, text=True,
                    timeout=timeout + BRIDGE_STARTUP_GRACE_SECONDS, umask=PRIVATE_FILE_UMASK)
            except subprocess.TimeoutExpired as exc:
                diagnostics(exc.stdout, exc.stderr)
                raise RuntimeError("RAFT bridge timeout") from None
            except OSError:
                diagnostics(stderr="Could not start RAFT bridge")
                raise RuntimeError("RAFT bridge transport/process failure") from None
            diagnostics(result.stdout, result.stderr)
            if not path.is_file():
                return result.returncode, None
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError):
                return result.returncode, "malformed"
            return result.returncode, payload if isinstance(payload, dict) else "malformed"

    def _recover_ssh(self, attempt):
        """Try to restart the DUT SSH daemon over the recovery console.

        Retry is allowed only after a captured, successful recovery command.
        Missing consoles are cached until the rack config changes.
        """
        key = (str(self.config), self.config.stat().st_mtime_ns, SSH_RECOVERY_CONSOLE)
        if key in self._missing_recovery_consoles:
            emit("RECOVERY", "SSH recovery console is unavailable for this rack config", "error")
            return False
        recovery = recovery_command(self.settings.components[self.component])
        if not SSH_RECOVERY_CONSOLE or not recovery:
            emit("RECOVERY", "No independent SSH recovery console/command configured", "error")
            return False
        emit("RECOVERY", f"SSH unavailable (attempt {attempt}); re-enabling protected ports "
             f"and restarting DUT SSH daemon via console '{SSH_RECOVERY_CONSOLE}'")
        try:
            bridge_code, payload = self._invoke_bridge(
                recovery, SSH_RECOVERY_TIMEOUT_SECONDS, console=SSH_RECOVERY_CONSOLE)
        except RuntimeError as exc:
            emit("RECOVERY", f"Recovery command failed: {exc}", "error")
            return False
        if (bridge_code == 0 and isinstance(payload, dict)
                and payload.get("passed") is True and payload.get("completed") is True
                and type(payload.get("returncode")) is int and payload["returncode"] == 0):
            emit("RECOVERY", f"Recovery command completed (exit={payload.get('returncode')})",
                 "complete")
            return True
        error = payload.get("error") if isinstance(payload, dict) else None
        if error == "recovery_unavailable":
            self._missing_recovery_consoles.add(key)
            emit("RECOVERY", f"Console '{SSH_RECOVERY_CONSOLE}' is not configured in the rack "
                 "config; add a serial console with that name to enable auto-recovery", "error")
        else:
            emit("RECOVERY", f"Recovery failed or exited nonzero: {error or 'remote command'}", "error")
        return False

    # PUBLIC_INTERFACE
    def run_command_result(self, command, timeout=30):
        """Return output and remote returncode after verified command completion.

        command is the shell-safe string built by execution.command(), including
        any adapter-encoded payload. Pass it through unchanged: do not parse,
        reserialize, or manually escape the request JSON at the transport layer.

        A nonzero remote exit code is data, not a bridge failure. Transport,
        timeout, incomplete capture and malformed-result errors always raise.

        If the DUT shell could not be opened at all (SSH daemon down/crashing),
        the command is retried up to SSH_RETRY_ATTEMPTS times, but only after
        successful recovery through an independent console. Missing or failed
        recovery stops retries. Commands already sent are never re-sent.
        """
        if not isinstance(command, str) or not command.strip() or chr(0) in command:
            raise ValueError("command must be nonempty and contain no NUL")
        if (type(timeout) is not int
                or not MIN_COMMAND_TIMEOUT_SECONDS <= timeout <= MAX_COMMAND_TIMEOUT_SECONDS):
            raise ValueError(
                f"timeout must be an integer between {MIN_COMMAND_TIMEOUT_SECONDS} "
                f"and {MAX_COMMAND_TIMEOUT_SECONDS}")
        for attempt in range(1, SSH_RETRY_ATTEMPTS + 1):
            returncode, payload = self._invoke_bridge(command, timeout)
            if payload is None:
                raise RuntimeError("RAFT bridge incomplete capture: missing result")
            if payload == "malformed":
                raise RuntimeError("RAFT bridge malformed result")
            transport = payload.get("transport", {})
            if isinstance(transport, dict):
                observed = {key: transport[key] for key in ("shell_ready", "command_sent",
                            "capture_completed", "session_close_completed")
                            if type(transport.get(key)) is bool}
                if observed:
                    emit("TRANSPORT", observed, "complete" if all(observed.values()) else "error")
            if returncode == 0 and payload.get("passed") is True:
                break
            # Never expose command output, rack details or credentials here.
            error = payload.get("error")
            if not isinstance(error, str) or error not in BRIDGE_ERRORS:
                error = "transport"
            if not ssh_unavailable(payload) or attempt == SSH_RETRY_ATTEMPTS:
                if ssh_unavailable(payload):
                    emit("TRANSPORT", f"DUT SSH shell unavailable after {attempt} attempt(s); "
                         "check the DUT SSH daemon (dropbear) on the serial console", "error")
                raise RuntimeError(f"RAFT bridge failure: {error}")
            if not self._recover_ssh(attempt):
                raise RuntimeError(
                    "DUT SSH shell unavailable and independent recovery unavailable or failed; "
                    "request was not sent. Configure a working recovery console or repair "
                    "the DUT SSH service before continuing.")
            delay = SSH_RETRY_DELAY_SECONDS * attempt + SSH_RECOVERY_SETTLE_SECONDS
            emit("RECOVERY", f"Retrying command in {delay:.0f}s (attempt {attempt + 1}/{SSH_RETRY_ATTEMPTS})")
            time.sleep(delay)
        code = payload.get("returncode")
        if (payload.get("completed") is not True or type(code) is not int
                or not 0 <= code <= MAX_EXIT_CODE
                or not isinstance(payload.get("output"), str)):
            raise RuntimeError("RAFT bridge malformed or incomplete result")
        return {"output": payload["output"], "returncode": code}

    def run_command_with_restore(self, command, restore, timeout=30):
        """Run a disruptive SET once; restore on the DUT even if SSH drops.

        A detached watchdog is armed before the SET. Output and exit status
        survive loss of the interactive shell. Polls only fetch files: they
        never repeat the mutation or restart dropbear. Three seconds is the
        restore delay, not a guarantee of physical link/SSH negotiation time.
        A missing result or failed restoration remains a testcase failure.
        """
        for value in (command, restore):
            if not isinstance(value, str) or not value.strip() or "\0" in value:
                raise ValueError("Commands must be nonempty and contain no NUL")
        if type(timeout) is not int or not 1 <= timeout <= MAX_COMMAND_TIMEOUT_SECONDS:
            raise ValueError("Invalid guarded command timeout")
        directory = "/tmp/ethsw-restore-" + uuid.uuid4().hex
        quoted = shlex.quote(directory)
        # Check prerequisites before allowing any disruptive operation.
        self.run_command_result(
            f"command -v nohup >/dev/null && umask 077 && mkdir {quoted}")
        worker = (
            f"cd {quoted} || exit 1; "
            f"(sleep 3; sh -c {shlex.quote(restore)} >restore.out 2>&1; "
            "echo $? >restore.rc) & watchdog=$!; "
            f"sh -c {shlex.quote(command)} >output 2>&1; echo $? >rc; "
            'wait "$watchdog"; touch done'
        )
        launch = f"nohup sh -c {shlex.quote(worker)} </dev/null >/dev/null 2>&1 &"
        emit("RECOVERY", "Arming DUT-local port restoration in 3s before disruptive SET")
        deadline = time.monotonic() + timeout
        try:
            self.run_command_result(launch, timeout=5)
        except RuntimeError:
            # The launch may have succeeded before SSH was lost. Never replay.
            emit("RECOVERY", "Launch acknowledgement lost; fetching saved result only")
        marker = "ETHSW_SAVED_" + uuid.uuid4().hex
        fetch = (
            f"cd {quoted} && "
            f"if test -f done; then cat output; printf '\\n{marker}\\n'; "
            f"cat rc restore.rc restore.out; else exit 75; fi"
        )
        while time.monotonic() < deadline:
            try:
                process_code, payload = self._invoke_bridge(fetch, 5)
            except RuntimeError:
                payload, process_code = None, 1
            if (process_code == 0 and isinstance(payload, dict)
                    and payload.get("passed") is True
                    and payload.get("completed") is True):
                code, output = payload.get("returncode"), payload.get("output")
                if code == 0 and isinstance(output, str):
                    original, separator, metadata = output.partition(f"\n{marker}\n")
                    parts = metadata.split("\n", 2)
                    if (not separator or len(parts) != 3
                            or not all(re.fullmatch(r"\d+", item) for item in parts[:2])
                            or not 0 <= int(parts[0]) <= MAX_EXIT_CODE):
                        raise RuntimeError("Malformed saved disruptive command result")
                    if int(parts[1]) != 0 or field(parts[2], "status") != 0:
                        raise RuntimeError("DUT-local port restoration failed")
                    emit("RECOVERY", "DUT-local restoration complete; connection available", "complete")
                    try:
                        self.run_command_result(f"rm -rf {quoted}", timeout=5)
                    except RuntimeError:
                        emit("RECOVERY", "Could not remove saved DUT result directory", "error")
                    return {"output": original, "returncode": int(parts[0])}
                if code != 75:
                    raise RuntimeError("Could not retrieve saved disruptive command result")
            time.sleep(1)
        raise RuntimeError(
            f"Timed out retrieving disruptive SET result; DUT watchdog was armed. "
            f"Inspect {directory} via recovery console; command was not replayed")

    # PUBLIC_INTERFACE
    def run_command(self, command, timeout=30):
        """Return output only on remote exit zero, preserving the original API."""
        result = self.run_command_result(command, timeout)
        if result["returncode"] != 0:
            raise RuntimeError(
                f"RAFT remote command failed with exit code {result['returncode']}"
            )
        return result["output"]
