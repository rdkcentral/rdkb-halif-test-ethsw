# EthSW: Execution Flow

## 1. Purpose

This document describes how the applications in this repository work together to run RDK-B Ethernet Switch HAL interface tests.

- **ethsw**: Ethernet Switch HAL APIs
- Test levels: **L1**, **L2**
- Test profile: `config/profile.yml`

## 2. Applications and responsibilities

| Application or layer | Location | Responsibility |
|---|---|---|
| CMake build | `CMakeLists.txt` | Builds `vl_cli`, `ethsw_vl`, and links with, `libethsw_hal.so` |
| Test runner | `run_tests.py`, `framework/app_runner.py` | Parses runner options, starts same-host backends, launches pytest, and creates reports |
| Pytest framework | `tests/`, `framework/core.py` | Loads test profiles and filters level, API, validity, and case ID selections |
| Test execution bridge | `framework/execution.py` | Builds CLI commands and executes them through RAFT |
| RAFT bridge process | `framework/raft_bridge.py` | Uses python_raft to open a rack console session and run one command |
| Virtual-lab CLI | `build-run/vl_cli` | Encodes an Ethernet Switch HAL API request and communicates with `ethsw_vl` |
| Virtual-lab server | `build-run/ethsw_vl` | Accepts Unix-socket requests and dispatches them to the Ethernet Switch HAL adapter |
| HAL adapter | `dispatcher/src/ethswhal_apis.c` | Converts text/JSON requests into typed C HAL calls and formats responses |

## 3. Test command details

The normal entry point is:

```bash
.venv/bin/python run_tests.py --level L1 --config <rack.yaml>
```

Supported selection categories include:

- `--level`
- `--api`
- `--valid`
- `--invalid`
- `--case-id`
- `--config <rack-config.yaml>`
`--case-id` requires one level, an exact `--api`, and either `--valid` or `--invalid`. The profile can be overridden with the forwarded pytest option `--profile` or `--ethsw-profile`.

## 4. Test execution flow

The runner starts `ethsw_vl` when it is not already responsive. A HAL test then passes its API request through pytest and RAFT before reaching the C server and HAL library.

```mermaid
sequenceDiagram
    participant Test as Python HAL test case
    participant RAFT as python_raft
    participant CLI as vl_cli
    participant Server as platform_vl
    participant HAL as platform HAL library

    Test->>RAFT: HAL API request
    RAFT->>CLI: Execute vl_cli
    CLI->>Server: Send HAL API request
    Server->>HAL: Call platform HAL function
    HAL-->>Server: HAL status and output values
    Server-->>CLI: Return response
    CLI-->>RAFT: Return response
    RAFT-->>Test: Return response
```

In simple terms, the flow works as follows:

- The Python HAL test case passes the API name and input values to `python_raft`.
- `python_raft` executes `vl_cli`.
- `vl_cli` sends the request to `ethsw_vl`.
- `ethsw_vl` calls the platform HAL library.
- The HAL library returns status and output values through `ethsw_vl`, `vl_cli`, and `python_raft`.
- The Python HAL test case verifies the returned result.

## 5. Profile-driven and static testcase flow

Tests can get their cases from a JSON profile or declare them directly with
`pytest.mark.parametrize`. Both paths produce pytest cases that run the HAL API
and check the result; the difference is where the case data is defined.

### Valid case from a JSON profile

For example, `configs/ethsw_hal.json` defines valid aging-speed SET cases.
The following excerpt shows its first valid case:

```json
{
  "CcspHalEthSwSetAgingSpeed": {
    "columns": ["PortId", "AgingSpeed"],
    "valid": {
      "cases": [
        {
          "Case_ID": 1,
          "parameters": {
            "PortId": 1,
            "AgingSpeed": 1
          }
        }
      ],
      "expected_status": 0
    }
  }
}
```

The `@pytest.mark.profile` declaration on `test_07_ethsw_set_aging_speed` maps the
profile's `PortId` and `AgingSpeed` columns and `expected_status` to the test arguments:

```python
@pytest.mark.profile(
    section="CcspHalEthSwSetAgingSpeed",
    groups=("valid", "invalid"),
    inputs={"port_id": "PortId", "aging_speed": "AgingSpeed"},
    expected={"expected_status": "expected_status"},
)
```

During pytest collection, the profile hook selects the configured profile
(defaulting to `configs/ethsw_hal.json`), validates the section and case
shape, and turns each declared case into a parameterized pytest item. The item
retains the API, `valid` or `invalid` category, and `Case_ID` as selection metadata.

For this valid case, the test calls
`run("ethsw", raft_env, api_name, parameters={"PortId": 1, "AgingSpeed": 1})`.
The values travel as named CLI arguments; loading case data from JSON does not
automatically make the wire request a JSON payload. The adapter converts the
values and calls `CcspHalEthSwSetAgingSpeed`. The test checks HAL `status: 0`
and CLI exit code `0`. This L1 test does not read back or restore the aging
setting because the HAL exposes no aging GET API; it does not assume a physical
time unit for `AgingSpeed`. Profile cases can be narrowed with the runner's
API, category, and case-ID filters.

```mermaid
flowchart TD
    A[Read ethsw_hal.json] --> B[Find CcspHalEthSwSetAgingSpeed]
    B --> C[Get valid case ID 1]
    C --> D[Use PortId 1 and AgingSpeed 1]
    D --> E[Run the aging-speed SET test]
    E --> F[Check returned HAL status is 0]
    F --> G[Check CLI exit code is 0]
```

### Static parameterization

Static cases are written in the test module and converted into `pytest.param`
rows. For example, the valid EthWAN-enable SET rows in
`test_12_ethsw_set_eth_wan_enable` supply the enable flag and expected status
inline:

```python
@pytest.mark.parametrize(
    "case_type, flag, expected_status",
    _cases("CcspHalExtSw_setEthWanEnable", [
        ("valid", 1, 0),
        ("valid", 0, 0),
    ]),
)
```

The `_cases()` helper removes duplicate rows and attaches `hal_case` metadata,
numbering case IDs per API and category in row order. Its first row is
equivalent to:

```python
pytest.param(
    "valid", 1, 0,
    marks=pytest.mark.hal_case(
        api="CcspHalExtSw_setEthWanEnable",
        case_type="valid",
        case_id=1,
    ),
)
```

Pytest collects these declared rows directly; it does not read or expand a
profile for them. The same level, API, category, and case-ID
selection filters apply when the case has `hal_case` metadata. The selected
test snapshots the original enable flag using `CcspHalExtSw_getEthWanEnable`,
calls `CcspHalExtSw_setEthWanEnable` with `parameters={"Flag": flag}`, checks
the HAL status and CLI exit code, and restores the original flag through
`restore_fields()`.

## 6. Reports and logs

The runner creates a private timestamped report under `logs/<report-name>/`. It normally produces:

- `console.log`
- `summary.html`
- `report.xml`
- Backend diagnostics appended to `console.log` for runner-owned backends
- Private RAFT logs under the report's RAFT directory

Logs for reused external backends are not collected by the runner. RAFT and rack details are redacted in shared logs. The report directory permissions and private files are restricted.

## 7. Key source files

- `build.sh`
- `CMakeLists.txt`
- `run_tests.py`
- `framework/app_runner.py`
- `framework/core.py`
- `framework/execution.py`
- `framework/raft_bridge.py`
- `framework/configuration.py`
- `configs/settings.py`
- `configs/ethsw_hal.json`
- `cli/vl_cli.c`
- `dispatcher/src/vl_main.c`
- `dispatcher/src/vl_server.c`
- `dispatcher/src/vl_transport.c`
- `dispatcher/src/ethswhal_apis.c`
- `dispatcher/src/ethsw_hal.c`
- `tests/L1/test_ethsw_apis.py`
- `tests/L2/test_ethsw_l2.py`

