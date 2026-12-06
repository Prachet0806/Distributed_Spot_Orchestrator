data "aws_partition" "current" {}

locals {
  account_principal = "arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.spot_notices.account_id}:root"
  kms_account_delegation = {
    Sid       = "EnableAccountIAMPolicies"
    Effect    = "Allow"
    Principal = { AWS = local.account_principal }
    Action    = "kms:*"
    Resource  = "*"
  }
}

# Checkpoint encryption key (ADR-016: S3 + SSE-KMS, single-region hub key).
resource "aws_kms_key" "checkpoint_key" {
  description             = "Spot arbitrage checkpoint encryption (home region hub)"
  deletion_window_in_days = 30
  enable_key_rotation     = true
  policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [local.kms_account_delegation]
  })

  tags = {
    Name        = "spot-arbitrage-checkpoints"
    Environment = var.environment
  }
}

resource "aws_kms_alias" "checkpoint_key" {
  name          = "alias/spot-arbitrage-checkpoints-${var.environment}"
  target_key_id = aws_kms_key.checkpoint_key.key_id
}

resource "aws_kms_key" "control_plane_key" {
  description             = "Spot arbitrage DynamoDB control-plane encryption"
  deletion_window_in_days = 30
  enable_key_rotation     = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      local.kms_account_delegation,
      {
        Sid       = "AllowDynamoDBOnBehalfOfAccount"
        Effect    = "Allow"
        Principal = { AWS = "*" }
        Action    = ["kms:Encrypt", "kms:Decrypt", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:DescribeKey", "kms:CreateGrant"]
        Resource  = "*"
        Condition = {
          StringEquals = {
            "kms:CallerAccount" = data.aws_caller_identity.spot_notices.account_id
            "kms:ViaService"    = "dynamodb.${var.target_region}.${data.aws_partition.current.dns_suffix}"
          }
        }
      }
    ]
  })

  tags = {
    Name        = "spot-arbitrage-control-plane"
    Environment = var.environment
  }
}

resource "aws_kms_alias" "control_plane_key" {
  name          = "alias/spot-arbitrage-control-plane-${var.environment}"
  target_key_id = aws_kms_key.control_plane_key.key_id
}
