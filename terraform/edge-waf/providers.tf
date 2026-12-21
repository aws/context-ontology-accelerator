terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  # Partial configuration: bucket, key and region are passed at init (see ../README.md).
  backend "s3" {}
}

provider "aws" {
  # A CLOUDFRONT-scope WebACL can only be created in us-east-1, so infra/bin/app.ts pins this
  # stack there (env.region) whatever region the rest of the deployment uses.
  region = "us-east-1"

  # The stack-wide tags CDK applies to every resource (SCLStack + addComponentTag).
  default_tags {
    tags = local.common_tags
  }
}
