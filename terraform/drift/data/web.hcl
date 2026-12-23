# Placeholders for the drift check's mock apply (scripts/terraform/drift): the root branches on the
# identity-provider type and decodes the federated provider names as a JSON list.
override_data {
  target = data.aws_ssm_parameter.auth["idp-type"]
  values = { insecure_value = "COGNITO", value = "COGNITO" }
}
override_data {
  target = data.aws_ssm_parameter.auth["federated-provider-names"]
  values = { insecure_value = "[]", value = "[]" }
}
# The root splits the issuer URL into its origin; the host is a token, so the origin normalizes to
# https://<external> as the generated root's does.
override_data {
  target = data.aws_ssm_parameter.cdk["issuer"]
  values = { insecure_value = "https://dft0000000000b3/us-east-1_dft0000000000b1", value = "https://dft0000000000b3/us-east-1_dft0000000000b1" }
}
# The root splits the API URL into its origin.
override_data {
  target = data.aws_ssm_parameter.api["url"]
  values = { insecure_value = "https://dft0000000000b2.execute-api.us-east-1.amazonaws.com/dev/", value = "https://dft0000000000b2.execute-api.us-east-1.amazonaws.com/dev/" }
}
