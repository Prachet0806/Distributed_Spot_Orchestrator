provider "aws" {
  region = var.target_region
}

resource "random_id" "bucket_suffix" {
  byte_length = 4
}

resource "aws_s3_bucket" "checkpoints" {
  #checkov:skip=CKV_AWS_144:ADR-020 accepts home-region loss and recovery uses home-region control-plane state.
  #checkov:skip=CKV2_AWS_62:Manifest verification and lifecycle checks are driven by the orchestrator and no subscriber consumes S3 notifications.
  bucket = "spot-arbitrage-checkpoints-${random_id.bucket_suffix.hex}"
}

resource "aws_s3_bucket_versioning" "checkpoints" {
  bucket = aws_s3_bucket.checkpoints.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "checkpoints" {
  bucket = aws_s3_bucket.checkpoints.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.checkpoint_key.arn
    }
    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "checkpoints" {
  bucket = aws_s3_bucket.checkpoints.id
  rule {
    id     = "abort-incomplete-multipart"
    status = "Enabled"
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
  # This bucket is a control-plane artifact store; lineage-aware application GC
  # owns checkpoint retention. Lifecycle only reclaims old noncurrent versions
  # after 90 days as a cost backstop (well beyond ADR-013's 24h recovery age).
  rule {
    id     = "expire-old-noncurrent-versions"
    status = "Enabled"
    noncurrent_version_expiration {
      noncurrent_days = 90
    }
    expiration {
      expired_object_delete_marker = true
    }
  }
}

resource "aws_s3_bucket_policy" "checkpoints_tls_only" {
  bucket = aws_s3_bucket.checkpoints.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "DenyInsecureTransport"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource  = [aws_s3_bucket.checkpoints.arn, "${aws_s3_bucket.checkpoints.arn}/*"]
      Condition = { Bool = { "aws:SecureTransport" = "false" } }
    }]
  })
}

resource "aws_s3_bucket_public_access_block" "checkpoints" {
  bucket                  = aws_s3_bucket.checkpoints.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_instance" "spot_worker" {
  count         = var.create_demo_worker ? 1 : 0
  ami           = var.ami_id
  instance_type = var.instance_type # Locked for Phase 1 CPU compatibility
  key_name      = var.ssh_key_name

  vpc_security_group_ids = [aws_security_group.spot_worker_sg[0].id]
  iam_instance_profile   = aws_iam_instance_profile.worker_profile.name

  # Spot Request
  instance_market_options {
    market_type = "spot"
    spot_options {
      max_price          = var.max_spot_price
      spot_instance_type = "one-time"
    }
  }

  # The Bootstrap Script
  user_data = replace(replace(file("${path.module}/userdata.sh"), "__CONTROL_PLANE_REGION__", var.target_region), "\r\n", "\n")

  metadata_options {
    http_tokens   = "required"
    http_endpoint = "enabled"
  }

  tags = {
    Name        = "Spot-Worker-${var.target_region}"
    Role        = "Worker"
    ManagedBy   = "spot-arbitrage-terraform"
    Environment = var.environment
  }
}

output "checkpoint_bucket_name" {
  value = aws_s3_bucket.checkpoints.id
}
