# If not stated otherwise in this file or this component's LICENSE file the
# following copyright and licenses apply:
#
# Copyright 2023 RDK Management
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

"""Regression coverage for secrets in saved diagnostics."""
import pytest

from framework.reporting import append_console, redact, sanitized

pytestmark = [pytest.mark.component("ethsw"), pytest.mark.L1]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Authorization: Bearer example-credential",
         "Authorization: [REDACTED]"),
        ("authorization=basic\texample-credential; status=ok",
         "authorization=[REDACTED]; status=ok"),
        ("password: 'first second' status=ok",
         "password: [REDACTED] status=ok"),
        ('password: "first second" status=ok',
         "password: [REDACTED] status=ok"),
        (r'''secret='first \'second\' third', status=ok''',
         "secret=[REDACTED], status=ok"),
        (r'''token="first \"second\" third"; status=ok''',
         "token=[REDACTED]; status=ok"),
        ("passwd='first, second; third' status=ok",
         "passwd=[REDACTED] status=ok"),
        ('Authorization: "Bearer example credential" status=ok',
         "Authorization: [REDACTED] status=ok"),
        ("password=example-credential, status=ok",
         "password=[REDACTED], status=ok"),
        ("token=example-credential; status=ok",
         "token=[REDACTED]; status=ok"),
        ("password: 'first second'\nAuthorization: Bearer example-credential",
         "password: [REDACTED]\nAuthorization: [REDACTED]"),
        ("status=ok\x00\nnext=ready\t", "status=ok\nnext=ready\t"),
        (123, "123"),
    ],
)
def test_redact_complete_values(text, expected):
    assert redact(text) == expected


def test_saved_console_and_nested_diagnostics(tmp_path):
    message = "Authorization: Bearer example-credential\npassword: 'first second'"
    expected = "Authorization: [REDACTED]\npassword: [REDACTED]"

    append_console(tmp_path, "RAFT diagnostics", message)

    assert (tmp_path / "console.log").read_text() == (
        "\n--- RAFT diagnostics ---\n" + expected + "\n"
    )
    assert sanitized({"logs": [message]}) == {"logs": [expected]}
