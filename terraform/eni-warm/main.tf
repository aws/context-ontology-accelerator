# ENI-warm stack: the hand-maintained Terraform twin of
# infra/lib/stacks/foundation/eni-warm-stack.ts. One never-invoked VPC function per security-group
# set the platform's Lambdas use, so Lambda creates each Hyperplane ENI here, off the critical path.
# Apply it after network and before every root with a VPC Lambda (the addDependency loop in
# infra/bin/app.ts).

locals {
  # prefixed() in infra/lib/context.ts: "{prefix}-{env}-{name}".
  name_prefix = "${var.resource_prefix}-${var.env}"

  common_tags = {
    Project     = var.project_tag
    Environment = var.env
    Component   = "foundation"
  }

  sg = { for k, p in data.aws_ssm_parameter.security_group_id : k => p.insecure_value }

  # combos in eni-warm-stack.ts; the key is the construct id suffix, lower-cased into the name.
  combos = {
    Lambda       = [local.sg["lambda"]]
    LambdaOcsp   = [local.sg["lambda"], local.sg["discovery-ocsp"]]
    Ecs          = [local.sg["ecs"]]
    Authorizer   = [local.sg["authorizer"]]
    LambdaSparql = [local.sg["lambda"], local.sg["sparql-source-egress"]]
  }
}

data "aws_partition" "current" {}

# What this stack imports from the network stack (published by ../network).

data "aws_ssm_parameter" "private_subnet_ids" {
  name = "/${var.resource_prefix}/${var.env}/network/private-subnet-ids"
}

data "aws_ssm_parameter" "security_group_id" {
  for_each = toset(["lambda", "discovery-ocsp", "ecs", "authorizer", "sparql-source-egress"])
  name     = "/${var.resource_prefix}/${var.env}/network/${each.key}-security-group-id"
}

# Code.fromInline: CloudFormation writes ZipFile to index.py for a Python runtime.
data "archive_file" "handler" {
  type        = "zip"
  output_path = "${path.module}/build/eni-warm.zip"

  source {
    content  = "def handler(event, context):\n    raise RuntimeError(\"eni-warm: holds a VPC network interface for this security-group set; not meant to be invoked\")\n"
    filename = "index.py"
  }
}

# The default service role lambda.Function creates. CloudFormation generates its name; Terraform
# generates the suffix after a prefix naming the stack and construct.
resource "aws_iam_role" "eni_warm" {
  for_each = local.combos

  name_prefix = substr("${local.name_prefix}-eni-warm-EniWarm${each.key}", 0, 38)
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

# ManagedPolicyArns of the role: basic execution, plus VPC access because the function is in the VPC.
resource "aws_iam_role_policy_attachment" "eni_warm" {
  for_each = {
    for pair in setproduct(keys(local.combos), ["AWSLambdaBasicExecutionRole", "AWSLambdaVPCAccessExecutionRole"]) :
    "${pair[0]}/${pair[1]}" => { combo = pair[0], policy = pair[1] }
  }

  role       = aws_iam_role.eni_warm[each.value.combo].name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/${each.value.policy}"
}

resource "aws_lambda_function" "eni_warm" {
  for_each = local.combos

  function_name    = "${local.name_prefix}-eni-warm-${lower(each.key)}"
  description      = "Never invoked: holds a Hyperplane ENI for this SG combination"
  role             = aws_iam_role.eni_warm[each.key].arn
  runtime          = "python3.12"
  handler          = "index.handler"
  filename         = data.archive_file.handler.output_path
  source_code_hash = data.archive_file.handler.output_base64sha256

  # vpcSubnets PRIVATE_WITH_EGRESS: the network stack's private subnets.
  vpc_config {
    subnet_ids         = split(",", data.aws_ssm_parameter.private_subnet_ids.insecure_value)
    security_group_ids = each.value
  }

  # BrandEnvAspect in infra/lib/utils/brand-env.ts adds these to every function.
  environment {
    variables = {
      GRAPH_BASE_URI      = var.graph_base_uri
      EVENT_SOURCE_PREFIX = var.event_source_prefix != "" ? var.event_source_prefix : var.resource_prefix
    }
  }

  # CloudFormation creates the role with its managed policies first; Lambda needs the VPC access
  # policy to create the ENI.
  depends_on = [aws_iam_role_policy_attachment.eni_warm]
}
