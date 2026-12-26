output "iam_role_arn" {
  description = "ARN of the IAM role attached to the instance"
  value       = aws_iam_role.spot_worker_role.arn
}

output "checkpoint_kms_key_arn" {
  description = "KMS key ARN for checkpoint SSE-KMS (set CHECKPOINT_KMS_KEY_ARN in the controller)"
  value       = aws_kms_key.checkpoint_key.arn
}

output "dynamodb_registry_table" {
  description = "Job registry table name (PK job_id + StateIndex GSI)"
  value       = aws_dynamodb_table.job_registry.name
}
