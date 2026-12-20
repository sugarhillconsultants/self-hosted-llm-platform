# The demo environment: built for timed sessions, torn down after each.
# Approximate running cost: EKS control plane $0.10/h + one NAT gateway
# ~$0.045/h + 2 x t3.large ~$0.166/h, about $0.31/hour or $7.50/day if left on
# (t3.medium until Phase 6's monitoring stack: ADR 0016).
# A GPU node adds roughly $0.30-0.90/h (g6.xlarge, Spot vs On-Demand) only
# while vLLM is running; Karpenter removes it when nothing needs it.
# Data through the NAT gateway is $0.045/GB on top, and was the largest cost
# of the GPU phases until the weights and image moved to S3 and ECR behind the
# free S3 endpoint below (incident #14, ADR 0015).

data "aws_availability_zones" "available" {
  state = "available"
  # Local Zones and Wavelength zones don't support EKS node groups.
  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

# Zones that actually offer the GPU instance type. Each zone x instance type x
# capacity type is a separate pool, so more zones means more chances of a GPU
# when one pool is empty (incident #10: two zones, no capacity for 18 minutes).
data "aws_ec2_instance_type_offerings" "gpu" {
  location_type = "availability-zone"
  filter {
    name   = "instance-type"
    values = [var.gpu_zone_instance_type]
  }
}

data "aws_caller_identity" "current" {}

locals {
  name = "${var.project}-demo"
  gpu_zones = sort(setintersection(
    data.aws_availability_zones.available.names,
    data.aws_ec2_instance_type_offerings.gpu.locations,
  ))
  azs = slice(local.gpu_zones, 0, min(var.az_count, length(local.gpu_zones)))
}

# --- Network -------------------------------------------------------------------

module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "6.8.0"

  name = local.name
  cidr = "10.40.0.0/16"
  azs  = local.azs

  # One /19 private and one /24 public subnet per zone (up to 4 zones).
  private_subnets = [for i in range(length(local.azs)) : cidrsubnet("10.40.0.0/16", 3, i)]
  public_subnets  = [for i in range(length(local.azs)) : cidrsubnet("10.40.128.0/17", 7, i)]

  # One NAT gateway, not one per AZ: an AZ outage takes out egress for the
  # other AZ's nodes. Accepted for a demo; it halves the NAT cost.
  enable_nat_gateway = true
  single_nat_gateway = true

  public_subnet_tags = {
    "kubernetes.io/role/elb" = 1
  }
  private_subnet_tags = {
    "kubernetes.io/role/internal-elb" = 1
    # Karpenter launches GPU nodes into subnets carrying this tag.
    "karpenter.sh/discovery" = local.name
  }
}

# --- Cluster -------------------------------------------------------------------

# If the SSO AdministratorAccess role exists, give it cluster admin too, so
# you can use kubectl from your Mac when CI created the cluster (and vice versa).
data "aws_iam_roles" "sso_admin" {
  name_regex  = "^AWSReservedSSO_AdministratorAccess_.*"
  path_prefix = "/aws-reserved/sso.amazonaws.com/"
}

data "aws_iam_session_context" "current" {
  arn = data.aws_caller_identity.current.arn
}

module "cluster_admins" {
  source = "../../modules/cluster-admins"
  # The ARNs IAM itself returns, path included. Never rebuild an ARN from a
  # name: incident #5 was a rebuilt ARN naming a role that doesn't exist.
  candidate_role_arns = tolist(data.aws_iam_roles.sso_admin.arns)
  applying_role_arn   = data.aws_iam_session_context.current.issuer_arn
}

module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "21.30.2"

  name               = local.name
  kubernetes_version = var.kubernetes_version

  vpc_id     = module.vpc.vpc_id
  subnet_ids = module.vpc.private_subnets

  endpoint_public_access       = true
  endpoint_public_access_cidrs = var.api_allowed_cidrs

  # Access entries (not the aws-auth ConfigMap). Creator gets admin.
  authentication_mode                      = "API"
  enable_cluster_creator_admin_permissions = true
  access_entries = {
    for i, arn in module.cluster_admins.extra_admin_role_arns : "sso-admin-${i}" => {
      principal_arn = arn
      policy_associations = {
        admin = {
          policy_arn   = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
          access_scope = { type = "cluster" }
        }
      }
    }
  }

  # No customer-managed KMS key: EKS already envelope-encrypts Kubernetes
  # secrets with an AWS-owned key, and a module-created key would cost $1/month
  # and linger for 7+ days in "pending deletion" after every teardown.
  create_kms_key    = false
  encryption_config = null

  enabled_log_types                      = ["audit", "authenticator"]
  cloudwatch_log_group_retention_in_days = 7

  addons = {
    vpc-cni = {
      before_compute = true
      # Enforce Kubernetes NetworkPolicies (the CNI's network policy agent). Off by default;
      # without it a NetworkPolicy is declared but does nothing. Needed by k8s/redis and by
      # secure-agentic-workflows' lab, which isolates its FHIR store this way (its ADR 0021).
      configuration_values = jsonencode({ enableNetworkPolicy = "true" })
    }
    eks-pod-identity-agent = {
      before_compute = true
    }
    kube-proxy = {}
    coredns    = {}
  }

  # Karpenter attaches GPU nodes to the security group carrying this tag.
  node_security_group_tags = {
    "karpenter.sh/discovery" = local.name
  }

  eks_managed_node_groups = {
    system = {
      ami_type       = "AL2023_x86_64_STANDARD"
      instance_types = [var.system_node_instance_type]
      min_size       = 1
      max_size       = 3
      desired_size   = 2

      labels = {
        "node-role" = "system"
      }
    }
  }
}

# --- GPU nodes: Karpenter --------------------------------------------------------
# AWS side only: the controller's IAM role (via EKS Pod Identity), the node IAM
# role and its access entry, and the SQS queue + EventBridge rules that warn of
# Spot interruptions. The controller itself, the GPU NodePool and the NVIDIA
# device plugin are installed by scripts/k8s-platform.sh, not Terraform
# (ADR 0011). GPU nodes are launched on demand and are not in this state.

module "karpenter" {
  source  = "terraform-aws-modules/eks/aws//modules/karpenter"
  version = "21.30.2"

  cluster_name = module.eks.cluster_name

  # Fixed names, so k8s/karpenter/*.yaml and the scripts can refer to them.
  iam_role_name                 = "${local.name}-karpenter-controller"
  iam_role_use_name_prefix      = false
  node_iam_role_name            = "${local.name}-karpenter-node"
  node_iam_role_use_name_prefix = false
  queue_name                    = "${local.name}-karpenter"

  # The controller policy names the cluster, node role and queue ~17 times;
  # with this project's long names it exceeds the 6,144-character limit for
  # managed policies (incident #7). Inline role policies allow 10,240.
  enable_inline_policy = true

  # Pod Identity for kube-system/karpenter (the eks-pod-identity-agent
  # add-on is already installed).
  create_pod_identity_association = true
  namespace                       = "kube-system"
  service_account                 = "karpenter"

  # Lets you open a shell on a GPU node through SSM for debugging; no SSH keys.
  node_iam_role_additional_policies = {
    ssm = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
  }
}

# --- Images --------------------------------------------------------------------

module "ecr_gateway" {
  source = "../../modules/ecr"
  name   = "${var.project}/gateway"
}

# --- Model weights and images without the NAT gateway (incident #14) -------------

# S3 traffic from the private subnets goes straight to S3 instead of through
# the NAT gateway. A gateway endpoint is free, and S3 traffic within the region
# carries no cross-zone charge. That covers the model weights (the models
# bucket) and image layers from ECR, which ECR serves from S3.
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = module.vpc.vpc_id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = concat(module.vpc.private_route_table_ids, module.vpc.public_route_table_ids)

  tags = {
    Name = "${local.name}-s3"
  }
}

locals {
  # Created by bootstrap (it outlives this environment); the name is derived
  # from the account the same way there.
  models_bucket_arn = "arn:aws:s3:::${var.project}-models-${data.aws_caller_identity.current.account_id}"
}

# vLLM's init container reads the weights with this role, through EKS Pod
# Identity (the agent add-on is installed above for Karpenter). Read-only,
# and only under hf/.
data "aws_iam_policy_document" "vllm_assume" {
  statement {
    actions = ["sts:AssumeRole", "sts:TagSession"]
    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "vllm" {
  name               = "${local.name}-vllm"
  assume_role_policy = data.aws_iam_policy_document.vllm_assume.json
}

data "aws_iam_policy_document" "vllm_models" {
  statement {
    sid       = "ListModelWeights"
    actions   = ["s3:ListBucket"]
    resources = [local.models_bucket_arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["hf/*"]
    }
  }
  statement {
    sid       = "ReadModelWeights"
    actions   = ["s3:GetObject"]
    resources = ["${local.models_bucket_arn}/hf/*"]
  }
}

resource "aws_iam_role_policy" "vllm_models" {
  name   = "read-model-weights"
  role   = aws_iam_role.vllm.id
  policy = data.aws_iam_policy_document.vllm_models.json
}

resource "aws_eks_pod_identity_association" "vllm" {
  cluster_name    = module.eks.cluster_name
  namespace       = "llm"
  service_account = "vllm"
  role_arn        = aws_iam_role.vllm.arn
}
