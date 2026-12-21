variable "resource_prefix" {
  description = "Name prefix of every resource (CDK context `resource_prefix`)."
  type        = string
}

variable "env" {
  description = "Environment name, the second part of every resource name (CDK context `env`)."
  type        = string
}

variable "aws_region" {
  description = "Region the stack deploys to."
  type        = string
}

variable "project_tag" {
  description = "Value of the `Project` tag on every resource (CDK context `project_tag`)."
  type        = string
  default     = "semantic-context"
}

variable "graph_base_uri" {
  description = "GRAPH_BASE_URI of the function and the container (CDK context `graph_base_uri`, BrandEnvAspect in infra/lib/utils/brand-env.ts)."
  type        = string
  # DEFAULT_GRAPH_BASE_URI in libs/ts-shared/src/constants.ts.
  default = "http://coa.amazon.com"
}

variable "event_source_prefix" {
  description = "EventBridge source prefix (CDK context `event_source_prefix`): the reload rule matches `<prefix>.ontology`, and it is EVENT_SOURCE_PREFIX of the function and the container. Empty means resource_prefix, as in resolveContext."
  type        = string
  default     = ""
}

variable "lambda_reserved_concurrency" {
  description = "Reserved concurrency of the reload function (CDK context `lambda_reserved_concurrency`). 0 omits the reservation."
  type        = number
  # DEFAULT_LAMBDA_RESERVED_CONCURRENCY in infra/lib/constants.ts.
  default = 5

  # resolveLambdaReservedConcurrency in infra/lib/context.ts.
  validation {
    condition     = floor(var.lambda_reserved_concurrency) == var.lambda_reserved_concurrency && var.lambda_reserved_concurrency >= 0
    error_message = "lambda_reserved_concurrency must be a non-negative integer, got: ${var.lambda_reserved_concurrency}"
  }
}

# The pre-built image mode of vkg-stack.ts: the CDK takes it only when vkg_image_uri,
# ecr_repository_arn and ecr_repository_name are all set; otherwise it builds packages/vkg as a
# DockerImageAsset, which this root does not model (Terraform builds no images).

variable "vkg_image_uri" {
  description = "Pre-built VKG image URI (CDK context `vkg_image_uri`). Only the part after its last `:` is used, as the tag in ecr_repository_name; a URI without `@sha256:` is treated as a tag that can be pushed again."
  type        = string

  validation {
    condition     = trimspace(var.vkg_image_uri) != ""
    error_message = "vkg_image_uri must be set: this root models only the pre-built image mode."
  }
}

variable "ecr_repository_arn" {
  description = "ARN of the ECR repository holding the VKG image (CDK context `ecr_repository_arn`). The image URI's account and region come from it."
  type        = string

  validation {
    condition     = can(regex("^arn:aws[a-z-]*:ecr:[a-z0-9-]+:[0-9]{12}:repository/.+$", var.ecr_repository_arn))
    error_message = "ecr_repository_arn '${var.ecr_repository_arn}' is not an ECR repository ARN (arn:<partition>:ecr:<region>:<account>:repository/<name>)."
  }
}

variable "ecr_repository_name" {
  description = "Name of the ECR repository holding the VKG image (CDK context `ecr_repository_name`)."
  type        = string

  validation {
    condition     = trimspace(var.ecr_repository_name) != ""
    error_message = "ecr_repository_name must be set: this root models only the pre-built image mode."
  }
}

# VkgStackProps; infra/bin/app.ts passes none of these, so the CDK uses the defaults.

variable "vkg_cpu" {
  description = "Fargate CPU units of the task definition (VkgStackProps.cpu)."
  type        = number
  default     = 1024
}

variable "vkg_memory_mib" {
  description = "Fargate memory in MiB of the task definition (VkgStackProps.memoryLimitMiB). Also sizes the default Ontop heap."
  type        = number
  default     = 2048
}

variable "vkg_container_port" {
  description = "Port the Ontop SPARQL endpoint listens on (VkgStackProps.containerPort). The network root's VPC ingress rule on the ECS group uses 8080."
  type        = number
  default     = 8080
}

variable "ontop_java_args" {
  description = "Ontop JVM args (VkgStackProps.ontopJavaArgs). Blank derives -Xmx/-Xms from vkg_memory_mib; -Dserver.address=127.0.0.1 is always appended."
  type        = string
  default     = ""
}
