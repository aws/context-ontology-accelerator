# The CDK dev deployment: default resource_prefix, env=dev (infra/cdk.json), us-east-1.
resource_prefix = "coa"
env             = "dev"
aws_region      = "us-east-1"

# The vkg root needs a prebuilt image (CDK context of the same names); there is no CDK default.
# vkg_image_uri       = "<account>.dkr.ecr.us-east-1.amazonaws.com/<repo>:<tag>"
# ecr_repository_arn  = "arn:aws:ecr:us-east-1:<account>:repository/<repo>"
# ecr_repository_name = "<repo>"

# The sources root needs three prebuilt amd64 images in the ecr_repository_* repository above
# (CDK context of the same names); there is no CDK default.
# sources_db_enrichment_image_uri = "<account>.dkr.ecr.us-east-1.amazonaws.com/<repo>:<tag>"
# sources_kg_build_image_uri      = "<account>.dkr.ecr.us-east-1.amazonaws.com/<repo>:<tag>"
# sources_preprocessing_image_uri = "<account>.dkr.ecr.us-east-1.amazonaws.com/<repo>:<tag>"

# The serve and mcp roots need a prebuilt Context Manager image (CDK context of the same name);
# there is no CDK default.
# context_manager_image_uri = "<account>.dkr.ecr.us-east-1.amazonaws.com/<repo>:<tag>"

# The ontology root needs a prebuilt amd64 image in the ecr_repository_* repository above (CDK
# context of the same name); there is no CDK default.
# ontology_engine_image_uri = "<account>.dkr.ecr.us-east-1.amazonaws.com/<repo>:<tag>"

# Private deployment mode (#1769; external-docs/content/deploying-private.md). The network, api, web,
# serve and mcp roots read these; the Terraform network root always creates its own VPC (option B).
# deployment_mode = "private"
# ingress_cidrs   = ["10.0.0.0/8"]                     # network root
# ui_domain       = "coa.corp.example.com"             # web root
# ui_cert_arn     = "arn:aws:acm:<region>:<account>:certificate/<id>"  # in aws_region
# private_zone_id = "Z0123456789ABCDEFGHIJ"            # web root, optional
# private_waf     = true                               # web root
