# Applied once, by hand, with your own (SSO) credentials. Everything else
# goes through GitHub Actions using the roles created here.

data "aws_caller_identity" "current" {}

locals {
  # Deterministic, so scripts and CI can derive it from the account ID
  # instead of storing it anywhere.
  state_bucket = "${var.project}-tfstate-${data.aws_caller_identity.current.account_id}"
}

# --- 1. Cost guardrail first ---------------------------------------------------

module "budget" {
  source       = "../modules/budget"
  name         = "${var.project}-monthly"
  limit_usd    = var.budget_limit_usd
  alert_emails = [var.budget_alert_email]
}

# --- 2. Remote state -----------------------------------------------------------
# S3 native locking (use_lockfile) instead of a DynamoDB table: ADR 0007.

resource "aws_s3_bucket" "state" {
  bucket = local.state_bucket
  # Refuse `terraform destroy` while it still holds state.
  force_destroy = false

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    id     = "expire-old-state-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 90
    }
  }
}

data "aws_iam_policy_document" "state_tls_only" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.state.arn,
      "${aws_s3_bucket.state.arn}/*",
    ]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "state" {
  bucket     = aws_s3_bucket.state.id
  policy     = data.aws_iam_policy_document.state_tls_only.json
  depends_on = [aws_s3_bucket_public_access_block.state]
}

# --- 3. GitHub Actions identity -------------------------------------------------

module "github_oidc" {
  source               = "../modules/github-oidc"
  name_prefix          = var.project
  subject_prefix       = var.github_oidc_subject_prefix
  state_bucket_arn     = aws_s3_bucket.state.arn
  create_oidc_provider = var.create_oidc_provider
}

# --- 4. Model weights and the vLLM image, kept in AWS ----------------------------
# Incident #14: every vLLM cold start downloaded ~15 GB of weights from
# Hugging Face, and every new GPU node pulled the ~10 GB vLLM image from
# Docker Hub, all through the NAT gateway ($0.045/GB) and often across zones
# ($0.01/GB each way). Phases 1-4 paid ~$20 for that against ~$7 of compute.
# Both now live here, outside the demo environment so they survive its
# teardowns, and reach the cluster through the free S3 gateway endpoint.
# They are filled once by .github/workflows/mirror.yml (ADR 0015).

locals {
  # Deterministic like the state bucket: the vLLM init container derives it
  # from the account ID it runs as.
  models_bucket = "${var.project}-models-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket" "models" {
  bucket = local.models_bucket
  # ~15 GB of public weights, re-creatable from Hugging Face by the mirror
  # workflow; nothing here is irreplaceable.
  force_destroy = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "models" {
  bucket = aws_s3_bucket.models.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_public_access_block" "models" {
  bucket                  = aws_s3_bucket.models.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "models" {
  bucket = aws_s3_bucket.models.id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

data "aws_iam_policy_document" "models_tls_only" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.models.arn,
      "${aws_s3_bucket.models.arn}/*",
    ]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "models" {
  bucket     = aws_s3_bucket.models.id
  policy     = data.aws_iam_policy_document.models_tls_only.json
  depends_on = [aws_s3_bucket_public_access_block.models]
}

# The images the vLLM pod runs, copied from their public registries: vLLM
# itself (Docker Hub) and the AWS CLI its init container uses (ECR Public).
# ECR serves image layers from S3, so GPU nodes pull them through the same
# free endpoint.
module "ecr_mirror" {
  source           = "../modules/ecr"
  for_each         = toset(["vllm-openai", "aws-cli"])
  name             = "${var.project}/mirror/${each.key}"
  keep_last_images = 3
}
