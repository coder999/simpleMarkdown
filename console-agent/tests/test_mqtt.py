"""The signed MQTT envelope must be the one serverconfig's relay accepts.

The relay (fleet-forward.py) lives in the serverconfig checkout; like the
contract tests, this reads the live file rather than a vendored copy, and
skips without one (set FLEET_FORWARD to point elsewhere)."""
import hashlib
import hmac
import importlib.util
import json
import os
import pathlib

import pytest

from app import main

FORWARD = pathlib.Path(os.environ.get("FLEET_FORWARD", os.path.expanduser(
    "~/projects/serverconfig/scripts/fleet-forward.py")))


def test_envelope_signs_host_kind_time_and_body():
    env = json.loads(main.fleet_envelope("pulse", b'{"cpu":1}', "tok", "ha", ts_ms=1234))
    want = hmac.new(b"tok", b'v1\nha\npulse\n1234\n{"cpu":1}', hashlib.sha256).hexdigest()
    assert env == {"v": 1, "host": "ha", "kind": "pulse", "ts": 1234, "body": '{"cpu":1}', "sig": want}


@pytest.mark.skipif(not FORWARD.is_file(), reason=f"no relay at {FORWARD}; set FLEET_FORWARD")
def test_the_relay_accepts_it_and_refuses_another_token():
    spec = importlib.util.spec_from_file_location("fleet_forward", FORWARD)
    fwd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fwd)
    msg = main.fleet_envelope("snapshot", b'{"host":"ha"}', "ha-token", "ha", ts_ms=10_000)
    got, why = fwd.verify("fleet/ha/snapshot", msg, {"ha": "ha-token"}, {}, 10_500)
    assert got == ("ha", "snapshot", b'{"host":"ha"}') and why is None
    assert fwd.verify("fleet/ha/snapshot", msg, {"ha": "other"}, {}, 10_500)[0] is None
