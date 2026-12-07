"""IMDS token renewal must keep interruption monitoring alive for long jobs."""

import json
import urllib.error
from unittest.mock import Mock

import pytest

from worker import spot_interrupt


def _http_error(code):
    return urllib.error.HTTPError("http://169.254.169.254", code, "IMDS", {}, None)


def test_refreshes_token_before_expiry(monkeypatch, tmp_path):
    clock = [0.0]
    tokens = iter(["first", "second"])
    seen = []

    def get_action(token):
        seen.append(token)
        if len(seen) == 3:
            return '{"action":"terminate","time":"2026-12-02T00:00:00Z"}'
        raise _http_error(404)

    def sleep(_):
        clock[0] += 10775.0
        assert clock[0] <= 21550.0, "monitor never detected the interruption"

    fetch = Mock(side_effect=lambda: next(tokens))
    monkeypatch.setattr(spot_interrupt, "_fetch_imds_v2_token", fetch)
    monkeypatch.setattr(spot_interrupt, "_get_spot_instance_action", get_action)
    monkeypatch.setattr(spot_interrupt, "_get_metadata", Mock(side_effect=_http_error(404)))
    monkeypatch.setattr(spot_interrupt.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(spot_interrupt.time, "sleep", sleep)

    flag = tmp_path / "flag"
    assert spot_interrupt.monitor_spot_interruption(str(flag))
    assert seen == ["first", "first", "second"]
    assert fetch.call_count == 2
    assert json.loads(flag.read_text())["action"] == "terminate"


def test_retries_with_fresh_token_after_401(monkeypatch, tmp_path):
    tokens = iter(["rejected", "fresh"])
    seen = []

    def get_action(token):
        seen.append(token)
        if token == "rejected":
            raise _http_error(401)
        return '{"action":"terminate","time":"2026-12-02T00:00:00Z"}'

    monkeypatch.setattr(spot_interrupt, "_fetch_imds_v2_token", lambda: next(tokens))
    monkeypatch.setattr(spot_interrupt, "_get_spot_instance_action", get_action)
    polls = [0]

    def sleep(_):
        polls[0] += 1
        assert polls[0] <= 1, "monitor did not refresh the rejected token"

    monkeypatch.setattr(spot_interrupt.time, "sleep", sleep)

    flag = tmp_path / "flag"
    assert spot_interrupt.monitor_spot_interruption(str(flag))
    assert seen == ["rejected", "fresh"]
    assert json.loads(flag.read_text())["action"] == "terminate"


def test_rebalance_does_not_stop_polling_for_interruption(monkeypatch, tmp_path):
    flag = tmp_path / "flags" / "notice"
    monkeypatch.setattr(spot_interrupt, "_fetch_imds_v2_token", lambda: "token")
    monkeypatch.setattr(
        spot_interrupt, "_get_spot_instance_action",
        Mock(side_effect=[_http_error(404), '{"action":"stop"}']),
    )
    monkeypatch.setattr(
        spot_interrupt, "_get_metadata",
        Mock(return_value='{"noticeTime":"2026-12-05T12:00:00Z"}'),
    )

    def check_rebalance(_):
        assert not flag.exists()
        recommendation = flag.with_suffix(".rebalance")
        assert json.loads(recommendation.read_text())["kind"] == "rebalance"

    monkeypatch.setattr(spot_interrupt.time, "sleep", check_rebalance)
    assert spot_interrupt.monitor_spot_interruption(str(flag))
    assert json.loads(flag.read_text())["action"] == "stop"


@pytest.mark.parametrize("failure,diagnostic", [
    (TimeoutError("timeout"), "IMDS connection error"),
    (urllib.error.URLError("unreachable"), "IMDS connection error"),
    (_http_error(403), "IMDS HTTP error: 403"),
    ("invalid json", "IMDS interruption response is malformed"),
    ("[]", "IMDS interruption response is malformed"),
])
def test_imds_failure_is_observable_and_later_notice_survives(
    monkeypatch, tmp_path, failure, diagnostic,
):
    flag = tmp_path / "notice"
    monkeypatch.setattr(spot_interrupt, "_fetch_imds_v2_token", lambda: "token")
    monkeypatch.setattr(spot_interrupt, "_get_spot_instance_action", Mock(
        side_effect=[failure, '{"action":"terminate"}'],
    ))
    sleep = Mock(side_effect=lambda _: not flag.exists() or pytest.fail("false notice"))
    monkeypatch.setattr(spot_interrupt.time, "sleep", sleep)
    logger = Mock()
    assert spot_interrupt.monitor_spot_interruption(str(flag), logger=logger)
    assert diagnostic in logger.call_args_list[0].args[0]
    assert json.loads(flag.read_text())["action"] == "terminate"


def test_optional_imds_timeout_does_not_prevent_later_interruption(monkeypatch, tmp_path):
    monkeypatch.setattr(spot_interrupt, "_fetch_imds_v2_token", lambda: "token")
    monkeypatch.setattr(spot_interrupt, "_get_spot_instance_action", Mock(
        side_effect=[_http_error(404), '{"action":"hibernate"}'],
    ))
    optional = Mock(side_effect=TimeoutError("optional endpoint"))
    monkeypatch.setattr(spot_interrupt, "_get_metadata", optional)
    monkeypatch.setattr(spot_interrupt.time, "sleep", Mock())
    flag = tmp_path / "notice"
    assert spot_interrupt.monitor_spot_interruption(str(flag), logger=Mock())
    optional.assert_called_once()
    assert json.loads(flag.read_text())["action"] == "hibernate"


def test_imds_monitor_propagates_unexpected_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(spot_interrupt, "_fetch_imds_v2_token", lambda: "token")
    monkeypatch.setattr(spot_interrupt, "_get_spot_instance_action", Mock(
        side_effect=TypeError("unexpected programming error"),
    ))
    with pytest.raises(TypeError, match="unexpected programming error"):
        spot_interrupt.monitor_spot_interruption(str(tmp_path / "notice"))
