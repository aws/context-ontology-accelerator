# Placeholders for the drift check's mock apply (scripts/terraform/drift). The generated root reads two
# private subnets, each shaped subnet-<token>; both forms normalize to subnet-<external>.
override_data {
  target = data.aws_ssm_parameter.network["private-subnet-ids"]
  values = { insecure_value = "subnet-dft0000000000a1,subnet-dft0000000000a2", value = "subnet-dft0000000000a1,subnet-dft0000000000a2" }
}
