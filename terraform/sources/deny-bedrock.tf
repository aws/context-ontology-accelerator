# deny_bedrock: the DenyBedrock aspect (infra/lib/aspects/deny-bedrock.ts) adds two Deny statements
# to every role of the stack: all of Bedrock and AgentCore except the open embedding models, and
# everything but InvokeModel on those. The statements are the same for every role, so here they are
# one managed policy attached to each role, where the CDK appends them to each role's
# DefaultPolicy (and moves the sources API role's into an overflow managed policy, as that inline
# policy would pass the size limit).

locals {
  # embeddingArns: OPEN_EMBEDDING_MODEL_IDS through modelArns (an inference profile also covers its
  # foundation model).
  open_embedding_arns = [
    "arn:aws:bedrock:*:${local.account_id}:inference-profile/us.cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/cohere.embed-v4:0",
    "arn:aws:bedrock:*::foundation-model/amazon.titan-embed-text-v2:0",
  ]

  stack_roles = merge(
    local.vpc_function_roles,
    {
      lf_admin                      = aws_iam_role.lf_admin.name
      federated_catalog             = aws_iam_role.federated_catalog.name
      db_enrichment_task            = aws_iam_role.db_enrichment_task.name
      db_enrichment_execution       = aws_iam_role.db_enrichment_execution.name
      preprocessing_task            = aws_iam_role.preprocessing_task.name
      preprocessing_execution       = aws_iam_role.preprocessing_execution.name
      kg_build_task                 = aws_iam_role.kg_build_task.name
      kg_build_execution            = aws_iam_role.kg_build_execution.name
      batch_inference               = aws_iam_role.batch_inference.name
      db_scan_state_machine         = aws_iam_role.db_scan_state_machine.name
      doc_ingestion_state_machine   = aws_iam_role.doc_ingestion_state_machine.name
      doc_deletion_state_machine    = aws_iam_role.doc_deletion_state_machine.name
      doc_run_cleanup_state_machine = aws_iam_role.doc_run_cleanup_state_machine.name
      rescan_scheduler              = aws_iam_role.rescan_scheduler.name
    },
  )
}

resource "aws_iam_policy" "deny_bedrock" {
  count       = var.deny_bedrock ? 1 : 0
  name_prefix = "${local.stack_name}-DenyBedrock-"
  description = "DenyBedrock aspect: no Bedrock but the open embedding models"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Sid = "DenyBedrockButEmbeddings", Effect = "Deny", Action = ["bedrock:*", "bedrock-agentcore:*"], NotResource = local.open_embedding_arns },
      { Sid = "DenyEmbeddingsButInvokeModel", Effect = "Deny", NotAction = "bedrock:InvokeModel", Resource = local.open_embedding_arns },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "deny_bedrock" {
  for_each   = var.deny_bedrock ? local.stack_roles : {}
  role       = each.value
  policy_arn = aws_iam_policy.deny_bedrock[0].arn
}
