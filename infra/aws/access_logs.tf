resource "aws_s3_bucket" "checkpoint_access_logs" {
  #checkov:skip=CKV_AWS_18:This is the dedicated access log destination; logging it to itself would generate recursive logs.
  #checkov:skip=CKV_AWS_144:ADR-020 accepts home-region loss, including the pilot's checkpoint access logs.
  #checkov:skip=CKV_AWS_145:S3 server access log destinations require SSE-S3 for reliable readable delivery.
  #checkov:skip=CKV2_AWS_62:Access logs are kept for investigation and have no event subscriber.
  bucket = "${aws_s3_bucket.checkpoints.bucket}-access-logs"
}

resource "aws_s3_bucket_public_access_block" "checkpoint_access_logs" {
  bucket                  = aws_s3_bucket.checkpoint_access_logs.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "checkpoint_access_logs" {
  bucket = aws_s3_bucket.checkpoint_access_logs.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_versioning" "checkpoint_access_logs" {
  bucket = aws_s3_bucket.checkpoint_access_logs.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "checkpoint_access_logs" {
  bucket = aws_s3_bucket.checkpoint_access_logs.id
  rule {
    id     = "expire-access-logs"
    status = "Enabled"
    filter {}
    expiration {
      days = 90
    }
    noncurrent_version_expiration {
      noncurrent_days = 7
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
  rule {
    id     = "remove-expired-delete-markers"
    status = "Enabled"
    filter {}
    expiration {
      expired_object_delete_marker = true
    }
  }
  depends_on = [aws_s3_bucket_versioning.checkpoint_access_logs]
}

resource "aws_s3_bucket_policy" "checkpoint_access_logs" {
  bucket = aws_s3_bucket.checkpoint_access_logs.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "AllowCheckpointLogDelivery"
        Effect    = "Allow"
        Principal = { Service = "logging.s3.amazonaws.com" }
        Action    = "s3:PutObject"
        Resource  = "${aws_s3_bucket.checkpoint_access_logs.arn}/checkpoints/*"
        Condition = {
          ArnLike      = { "aws:SourceArn" = aws_s3_bucket.checkpoints.arn }
          StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.spot_notices.account_id }
        }
      },
      {
        Sid       = "DenyInsecureTransport"
        Effect    = "Deny"
        Principal = "*"
        Action    = "s3:*"
        Resource  = [aws_s3_bucket.checkpoint_access_logs.arn, "${aws_s3_bucket.checkpoint_access_logs.arn}/*"]
        Condition = { Bool = { "aws:SecureTransport" = "false" } }
      }
    ]
  })
}

resource "aws_s3_bucket_logging" "checkpoints" {
  bucket        = aws_s3_bucket.checkpoints.id
  target_bucket = aws_s3_bucket.checkpoint_access_logs.id
  target_prefix = "checkpoints/"
  depends_on = [
    aws_s3_bucket_policy.checkpoint_access_logs,
    aws_s3_bucket_server_side_encryption_configuration.checkpoint_access_logs,
  ]
}
