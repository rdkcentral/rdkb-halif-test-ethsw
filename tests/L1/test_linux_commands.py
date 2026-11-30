import re
 
import pytest
import yaml
 
 
pytestmark = [
    pytest.mark.raft,
    pytest.mark.component("ethsw"),
    pytest.mark.L1,
]
 
 
@pytest.mark.parametrize(
    "command,pattern",
    [
        pytest.param("uname -s", r"Linux", id="linux-kernel"),
        pytest.param("id -u", r"0", id="root-login"),
        pytest.param(
            "cat /proc/meminfo",
            r"(?s).*MemTotal:\s+[1-9][0-9]*\s+kB.*",
            id="memory-info",
        ),
        pytest.param(
            "cat /proc/uptime",
            r"[0-9]+(?:\.[0-9]+)?\s+[0-9]+(?:\.[0-9]+)?",
            id="uptime",
        ),
        pytest.param(
            "printf '%s\\n' RAFT_SSH_OK",
            r"RAFT_SSH_OK",
            id="command-output",
        ),
    ],
)
def test_linux_command(raft_env, command, pattern):
    """Require successful remote completion and meaningful command output."""
    result = raft_env.run_command_result(command, timeout=15)
    print(f"\nDUT command: {command}")
    print(f"DUT response:\n{result['output'] or '(no output)'}")
    print(f"Remote exit code: {result['returncode']}")
    assert result["returncode"] == 0, (
        f"{command!r} failed with remote exit {result['returncode']}"
    )
    assert re.fullmatch(pattern, result["output"].strip()), (
        f"Unexpected output for {command!r}: {result['output']!r}"
    )
 
 
def test_dut_hostname(raft_env):
    """Verify this is the expected DUT, not an accidentally selected host."""
    rack_config = yaml.safe_load(raft_env.config.read_text(encoding="utf-8"))
    device_path = rack_config["globalConfig"]["includes"]["deviceConfig"]
    # Match the controller's project-root working directory for relative includes.
    from pathlib import Path
 
    device_path = Path(device_path).expanduser()
    if not device_path.is_absolute():
        device_path = raft_env.settings.root / device_path
    device_config = yaml.safe_load(device_path.read_text(encoding="utf-8"))
    prompt = device_config["deviceConfig"]["cpe1"]["prompt"]
    expected = re.search(r"@([^:\s]+):", prompt)
    assert expected is not None, "Device prompt must contain the expected hostname"
    result = raft_env.run_command_result("uname -n", timeout=15)
    print("\nDUT command: uname -n")
    print(f"DUT response:\n{result['output'] or '(no output)'}")
    print(f"Remote exit code: {result['returncode']}")
    assert result["returncode"] == 0, "Could not read the DUT hostname"
    assert result["output"].strip() == expected.group(1), (
        "Connected hostname does not match configs/device.yml"
    )
 
 
def test_remote_exit_status(raft_env):
    """A remote failure must remain a nonzero result, not a false pass."""
    result = raft_env.run_command_result("exit 7", timeout=15)
    print("\nDUT command: exit 7")
    print(f"DUT response:\n{result['output'] or '(no output)'}")
    print(f"Remote exit code: {result['returncode']}")
    assert result["returncode"] == 7, "Remote shell exit status was not preserved"
    assert result["output"].strip() == ""