terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.7"
    }
  }

  # Partial configuration: bucket, key and region are passed at init (see ../README.md).
  backend "s3" {}
}

provider "aws" {
  region = var.aws_region

  # The stack-wide tags CDK applies to every resource (SCLStack; the web stack adds no Component tag).
  default_tags {
    tags = local.common_tags
  }
}

# The edge-waf stack's WebACL parameter lives in us-east-1 (cfAutoWebAclParam in infra/bin/app.ts),
# whatever region this stack deploys to.
provider "aws" {
  alias  = "us_east_1"
  region = "us-east-1"
}
