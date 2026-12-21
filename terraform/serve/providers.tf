terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    # The two security-group ingress rules, as in the network root (see main.tf).
    awscc = {
      source  = "hashicorp/awscc"
      version = "~> 1.0"
    }
  }

  # Partial configuration: bucket, key and region are passed at init (see ../README.md).
  backend "s3" {}
}

provider "aws" {
  region = var.aws_region

  # The stack-wide tags CDK applies to every resource (SCLStack + addComponentTag).
  default_tags {
    tags = local.common_tags
  }
}

provider "awscc" {
  region      = var.aws_region
  max_retries = 30
}
