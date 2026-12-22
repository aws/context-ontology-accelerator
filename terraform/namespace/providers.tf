terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    # The DataZone resources (see main.tf).
    awscc = {
      source  = "hashicorp/awscc"
      version = "~> 1.0"
    }
    # The wait for the new domain execution role (see main.tf).
    time = {
      source  = "hashicorp/time"
      version = "~> 0.13"
    }
  }

  # Partial configuration: bucket, key and region are passed at init (see ../README.md).
  backend "s3" {}
}

provider "aws" {
  region = var.aws_region

  # The stack-wide tags CDK applies to every resource (SCLStack + addComponentTag).
  # awscc resources take no default tags, so they set local.awscc_tags explicitly.
  default_tags {
    tags = local.common_tags
  }
}

provider "awscc" {
  region      = var.aws_region
  max_retries = 30
}
