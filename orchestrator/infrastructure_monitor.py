"""Read authoritative EC2 state using the persisted job region."""


class InfrastructureMonitor:
    def __init__(self, registry, ec2_factory):
        self.registry, self.ec2_factory = registry, ec2_factory
        self.error = None

    def get_instance_state(self, instance_id):
        jobs = [
            job
            for state in ("RUNNING", "MIGRATING")
            for job in self.registry.list_by_state(state)
            if job.get("instance_id") == instance_id
        ]
        if len(jobs) != 1 or not jobs[0].get("region"):
            raise ValueError("instance has no unique region-bound owner")
        try:
            response = self.ec2_factory(jobs[0]["region"]).describe_instances(
                InstanceIds=[instance_id]
            )
            rows = [
                item
                for group in response["Reservations"]
                for item in group["Instances"]
            ]
            if len(rows) != 1:
                raise ValueError("instance observation is ambiguous")
            self.error = None
            return rows[0]["State"]["Name"].upper()
        except Exception as exc:
            self.error = str(exc)
            raise  # unavailable provider evidence is never interpreted as terminated
