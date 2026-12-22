# The static-key CIDR egress rules moved into awscc_ec2_security_group_egress.cidr; these blocks
# carry existing state over so no rule is destroyed and created again. A block whose source
# instance does not exist (sparql vs none) is ignored.

moved {
  from = awscc_ec2_security_group_egress.neptune_none
  to   = awscc_ec2_security_group_egress.cidr["neptune/none"]
}

moved {
  from = awscc_ec2_security_group_egress.aoss_none
  to   = awscc_ec2_security_group_egress.cidr["aoss/none"]
}

moved {
  from = awscc_ec2_security_group_egress.ecs_https
  to   = awscc_ec2_security_group_egress.cidr["ecs/443"]
}

moved {
  from = awscc_ec2_security_group_egress.authorizer_all
  to   = awscc_ec2_security_group_egress.cidr["authorizer/all"]
}

moved {
  from = awscc_ec2_security_group_egress.lambda["443"]
  to   = awscc_ec2_security_group_egress.cidr["lambda/443"]
}

moved {
  from = awscc_ec2_security_group_egress.lambda["5432"]
  to   = awscc_ec2_security_group_egress.cidr["lambda/5432"]
}

moved {
  from = awscc_ec2_security_group_egress.lambda["3306"]
  to   = awscc_ec2_security_group_egress.cidr["lambda/3306"]
}

moved {
  from = awscc_ec2_security_group_egress.lambda["1433"]
  to   = awscc_ec2_security_group_egress.cidr["lambda/1433"]
}

moved {
  from = awscc_ec2_security_group_egress.lambda["5439"]
  to   = awscc_ec2_security_group_egress.cidr["lambda/5439"]
}

moved {
  from = awscc_ec2_security_group_egress.lambda["1521"]
  to   = awscc_ec2_security_group_egress.cidr["lambda/1521"]
}

moved {
  from = awscc_ec2_security_group_egress.sparql_source_egress["sparql"]
  to   = awscc_ec2_security_group_egress.cidr["sparql_source_egress/sparql"]
}

moved {
  from = awscc_ec2_security_group_egress.sparql_source_egress["none"]
  to   = awscc_ec2_security_group_egress.cidr["sparql_source_egress/none"]
}
