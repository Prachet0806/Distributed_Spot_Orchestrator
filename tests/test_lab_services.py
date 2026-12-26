"""The dispatch qualification starts a fresh mock service every round."""

import socket

from scripts.lab_services import LabServices


def _port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def test_a_second_service_in_the_same_process_starts_empty():
    first = LabServices(_port())
    first.registry.create("job-1", state="RUNNING", region="us-east-1")
    first.close()
    second = LabServices(_port())
    try:
        assert second.resource.Table(second.tables["jobs"]).scan()["Items"] == []
    finally:
        second.close()
