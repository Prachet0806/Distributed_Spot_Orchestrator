"""Child process for real coordinator termination tests; providers are emulated."""

import json
import os
import time

import boto3

from orchestrator.main import _admit_plan_to_store
from storage.dynamo_registry import DynamoRegistry
from storage.operation_store import OperationStore
from storage.plan_store import PlanStore
from tests.test_execution_kernel import _coordinator, _plan


def main():
    resource = boto3.resource(
        "dynamodb", region_name="us-east-1", endpoint_url=os.environ["CRASH_ENDPOINT"]
    )
    registry = DynamoRegistry("jobs", dynamodb_resource=resource)
    registry.create(
        "job-1", state="RUNNING", region="us-east-1", public_ip="10.0.0.9", pid=4242
    )
    plans = PlanStore(dynamodb_resource=resource)
    operations = OperationStore(dynamodb_resource=resource)
    plan = _plan(source_identity=registry.get("job-1"))
    _admit_plan_to_store(plans, plan)
    coordinator, _ = _coordinator(
        registry,
        plan_store=plans,
        operation_store=operations,
        activation_handler=lambda state: True,
    )
    start, complete = coordinator._start_operation, coordinator._complete_operation
    restore = coordinator.checkpoint_manager.restore_handler

    def identified_restore(**kwargs):
        result = restore(**kwargs)
        result.process_start = "fixture-process-start"
        return result

    coordinator.checkpoint_manager.restore_handler = identified_restore

    def pause(operation):
        print(
            json.dumps({"plan_id": plan.plan_id, "operation_id": operation}), flush=True
        )
        while True:
            time.sleep(0.1)

    def begin(step):
        operation = start(step)
        if step == os.environ["CRASH_STEP"] and os.environ["CRASH_EDGE"] == "before":
            pause(operation)
        return operation

    def finish(operation, result):
        if (
            next(
                record.step_name
                for record in coordinator._execution_state.operations
                if record.operation_id == operation
            )
            == os.environ["CRASH_STEP"]
            and os.environ["CRASH_EDGE"] == "after"
        ):
            pause(operation)
        return complete(operation, result)

    coordinator._start_operation, coordinator._complete_operation = begin, finish
    outcome = coordinator.execute_plan(plan)
    raise RuntimeError(f"did not reach requested crash point: {outcome}")


if __name__ == "__main__":
    main()
