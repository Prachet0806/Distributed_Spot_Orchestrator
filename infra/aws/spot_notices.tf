data "aws_caller_identity" "spot_notices" {}

resource "aws_sqs_queue" "spot_notice_dlq" {
  for_each                  = toset(local.worker_regions)
  region                    = each.key
  name                      = "spot-arbitrage-notices-${var.environment}-dlq"
  sqs_managed_sse_enabled   = true
  message_retention_seconds = 1209600
}

resource "aws_sqs_queue" "spot_notices" {
  for_each                   = toset(local.worker_regions)
  region                     = each.key
  name                       = "spot-arbitrage-notices-${var.environment}"
  sqs_managed_sse_enabled    = true
  visibility_timeout_seconds = 30
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.spot_notice_dlq[each.key].arn
    maxReceiveCount     = 5
  })
}

resource "aws_cloudwatch_event_rule" "spot_notices" {
  for_each = toset(local.worker_regions)
  region   = each.key
  name     = "spot-arbitrage-notices-${var.environment}"
  event_pattern = jsonencode({
    source      = ["aws.ec2"]
    detail-type = ["EC2 Spot Instance Interruption Warning", "EC2 Instance Rebalance Recommendation"]
  })
}

resource "aws_sqs_queue_policy" "spot_notices" {
  for_each  = aws_sqs_queue.spot_notices
  region    = each.key
  queue_url = each.value.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = each.value.arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.spot_notices[each.key].arn } }
    }]
  })
}

resource "aws_sqs_queue_policy" "spot_notice_dlq" {
  for_each  = aws_sqs_queue.spot_notice_dlq
  region    = each.key
  queue_url = each.value.url
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "events.amazonaws.com" }
      Action    = "sqs:SendMessage"
      Resource  = each.value.arn
      Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.spot_notices[each.key].arn } }
    }]
  })
}

resource "aws_cloudwatch_event_target" "spot_notices" {
  for_each = aws_cloudwatch_event_rule.spot_notices
  region   = each.key
  rule     = each.value.name
  arn      = aws_sqs_queue.spot_notices[each.key].arn
  retry_policy {
    maximum_event_age_in_seconds = 60
    maximum_retry_attempts       = 3
  }
  dead_letter_config {
    arn = aws_sqs_queue.spot_notice_dlq[each.key].arn
  }
  depends_on = [aws_sqs_queue_policy.spot_notices, aws_sqs_queue_policy.spot_notice_dlq]
}

resource "aws_iam_role_policy" "spot_notice_consumer" {
  name = "spot-notice-consumer"
  role = aws_iam_role.orchestrator_role.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["sqs:ReceiveMessage", "sqs:DeleteMessage"]
      Resource = [for queue in aws_sqs_queue.spot_notices : queue.arn]
    }]
  })
}

output "spot_event_queue_urls" {
  value = { for region, queue in aws_sqs_queue.spot_notices : region => queue.url }
}

output "spot_event_account_id" {
  value = data.aws_caller_identity.spot_notices.account_id
}
