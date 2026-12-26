# Variables for Spot Arbitrage Cluster (workers + state).
# NOTE: checkpoint_bucket_name/dynamodb_table_name/kms_key_arn/environment
# predate the V2 TF layout; the *_V2 names below are the ones main.tf and
# iam.tf actually consume. Prefer passing -var-file with your env.

variable "checkpoint_bucket_name" {
  description = "Name of the S3 bucket for checkpoint storage"
  type        = string
  default     = ""

  validation {
    condition     = var.checkpoint_bucket_name == "" || can(regex("^[a-z0-9][a-z0-9-]*[a-z0-9]$", var.checkpoint_bucket_name))
    error_message = "Bucket name must be lowercase alphanumeric with hyphens."
  }
}

variable "dynamodb_table_name" {
  description = "Name of the DynamoDB table for job registry"
  type        = string
  default     = "spot_arbitrage_registry"

  validation {
    condition     = length(var.dynamodb_table_name) > 0
    error_message = "DynamoDB table name cannot be empty."
  }
}

variable "kms_key_arn" {
  description = "ARN of KMS key for checkpoint encryption (optional, empty string for default)"
  type        = string
  default     = ""
}

variable "environment" {
  description = "Environment name (e.g., dev, staging, prod)"
  type        = string
  default     = "prod"

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "Environment must be dev, staging, or prod."
  }
}

# --- consumed by main.tf / iam.tf ---
variable "target_region" {
  description = "AWS region for worker instances"
  type        = string
  default     = "us-east-1"
}

variable "allowed_worker_regions" {
  description = "Regions in which the orchestrator may launch and terminate managed workers; empty means target_region only"
  type        = list(string)
  default     = []
}
