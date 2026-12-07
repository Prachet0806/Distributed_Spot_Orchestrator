import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from worker.atomic_io import write_json
from worker.constants import (
    IMDS_ACTION_URL,
    IMDS_TOKEN_TTL,
    IMDS_TOKEN_URL,
    SPOT_INTERRUPT_POLL_INTERVAL,
)

IMDS_REBALANCE_URL = IMDS_ACTION_URL.replace(
    "spot/instance-action", "events/recommendations/rebalance"
)


def _fetch_imds_v2_token(timeout=1.0, ttl_seconds=IMDS_TOKEN_TTL):
    request = urllib.request.Request(IMDS_TOKEN_URL, method="PUT")
    request.add_header("X-aws-ec2-metadata-token-ttl-seconds", str(ttl_seconds))
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def _get_spot_instance_action(token=None, timeout=1.0):
    return _get_metadata(IMDS_ACTION_URL, token, timeout)


def _get_metadata(url, token, timeout):
    request = urllib.request.Request(url, method="GET")
    if token:
        request.add_header("X-aws-ec2-metadata-token", token)
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def _write_interrupt_flag(flag_path, action=None):
    os.makedirs(os.path.dirname(flag_path), exist_ok=True)
    payload = {
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "source": "imds",
    }
    if action:
        payload["action"] = action["action"]
        payload["effective_at"] = action.get("time")
    write_json(flag_path, payload)


def monitor_spot_interruption(
    flag_path, poll_interval=SPOT_INTERRUPT_POLL_INTERVAL, stop_event=None, logger=print
):
    """
    Poll the IMDS spot interruption notice endpoint and create a flag file
    when a termination is scheduled.
    """
    token = None
    token_expires_at = 0.0
    refresh_margin = min(60.0, IMDS_TOKEN_TTL / 10)
    rebalance_seen = False
    while True:
        if stop_event is not None and stop_event.is_set():
            return False

        action = recommendation = None
        try:
            if token is None or time.monotonic() >= token_expires_at - refresh_margin:
                token = _fetch_imds_v2_token()
                token_expires_at = time.monotonic() + IMDS_TOKEN_TTL

            try:
                action = _get_spot_instance_action(token=token)
            except urllib.error.HTTPError as exc:
                if exc.code != 404:
                    raise
                action = None
            if action is None and not rebalance_seen:
                try:
                    recommendation = _get_metadata(IMDS_REBALANCE_URL, token, 1.0)
                except urllib.error.HTTPError as exc:
                    if exc.code != 404:
                        raise
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                token = None
                token_expires_at = 0.0
                logger("IMDS token rejected; refreshing on next poll.")
            else:
                logger(f"IMDS HTTP error: {exc.code}")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            logger(f"IMDS connection error: {exc}")
            token = None
            token_expires_at = 0.0
        except UnicodeDecodeError:
            logger("IMDS response is not valid UTF-8.")
        else:
            if action is not None:
                notice = _parse_notice(action)
                if not notice or notice.get("action") not in ("terminate", "stop", "hibernate"):
                    logger("IMDS interruption response is malformed.")
                else:
                    _write_interrupt_flag(flag_path, notice)
                    logger("Spot interruption notice detected; flag written.")
                    return True
            elif recommendation is not None:
                notice = _parse_notice(recommendation)
                detected_at = notice.get("noticeTime") if notice else None
                if not isinstance(detected_at, str) or not detected_at:
                    logger("IMDS rebalance response is malformed.")
                else:
                    os.makedirs(os.path.dirname(flag_path), exist_ok=True)
                    write_json(flag_path + ".rebalance", {
                        "kind": "rebalance", "detected_at": detected_at, "source": "imds",
                    })
                    rebalance_seen = True

        if stop_event is not None:
            if stop_event.wait(poll_interval):
                return False
        else:
            time.sleep(poll_interval)


def _parse_notice(raw):
    try:
        notice = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return notice if isinstance(notice, dict) else None


def main():
    from worker.constants import SPOT_INTERRUPT_FLAG

    monitor_spot_interruption(SPOT_INTERRUPT_FLAG)


if __name__ == "__main__":
    main()
