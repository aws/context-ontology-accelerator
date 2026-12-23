terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
    # Deploy-time timestamps of the seeded items (see seed.tf).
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
  default_tags {
    tags = local.common_tags
  }
}
