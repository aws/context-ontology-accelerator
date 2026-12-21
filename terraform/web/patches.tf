# The stack's AwsCustomResources that patch resources of other stacks once the site URL is known,
# replaced by terraform_data running the same API call through the AWS CLI (the resources belong to
# the auth and api roots, so this root cannot own them). Each reruns when its call changes, as the
# Cognito and putGatewayResponse custom resources' onUpdate does (api_cors also reruns on a new api
# deployment, see below), and does nothing on destroy, as they have no onDelete. Needs the AWS
# CLI on the apply host with the same credentials. The custom resources' provider function and its
# policies are dropped.

# UpdateCognitoCallbacks (isCognitoMode only): updateUserPoolClient is a full replacement, so the
# parameters mirror the auth stack's addClient(); the ones it leaves out (token validities among
# them) are reset to the API defaults, as in the CDK.
locals {
  cognito_client_update = {
    UserPoolId                      = local.user_pool_id
    ClientId                        = local.client_id
    CallbackURLs                    = concat(["${local.site_url}/authenticate/"], var.env == "dev" ? ["http://localhost:5173/authenticate/"] : [])
    LogoutURLs                      = ["${local.site_url}/"]
    ExplicitAuthFlows               = concat(["ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"], var.env == "dev" ? ["ALLOW_USER_PASSWORD_AUTH"] : [])
    AllowedOAuthFlows               = ["code"]
    AllowedOAuthScopes              = ["email", "openid", "profile"]
    SupportedIdentityProviders      = concat(["COGNITO"], local.federated_provider_names)
    AllowedOAuthFlowsUserPoolClient = true
    PreventUserExistenceErrors      = "ENABLED"
  }
}

resource "terraform_data" "cognito_callbacks" {
  count = local.cognito ? 1 : 0

  triggers_replace = local.cognito_client_update

  provisioner "local-exec" {
    command = "aws cognito-idp update-user-pool-client --region \"$REGION\" --cli-input-json \"$INPUT\" > /dev/null"
    environment = {
      REGION = var.aws_region
      INPUT  = jsonencode(local.cognito_client_update)
    }
  }
}

# UpdateApiCors4XX, UpdateApiCors5XX and RedeployApi: the DEFAULT_4XX and DEFAULT_5XX gateway
# responses get the site's origin, then the stage is redeployed so they take effect. Run in that
# order here; the CDK's three resources have no dependency between them.
locals {
  # put-gateway-response replaces a response's parameters whole, so the patch carries the security
  # headers the api root gives them too (API_SECURITY_HEADERS in infra/lib/constants.ts).
  cors_response_parameters = {
    "gatewayresponse.header.Access-Control-Allow-Origin"   = "'${local.site_url}'"
    "gatewayresponse.header.Access-Control-Expose-Headers" = "'x-amzn-ErrorType'"
    "gatewayresponse.header.Strict-Transport-Security"     = "'max-age=63072000; includeSubDomains; preload'"
    "gatewayresponse.header.X-Content-Type-Options"        = "'nosniff'"
    "gatewayresponse.header.X-Frame-Options"               = "'DENY'"
    "gatewayresponse.header.Referrer-Policy"               = "'strict-origin-when-cross-origin'"
    "gatewayresponse.header.Cache-Control"                 = "'no-store'"
  }
  cors_calls = {
    PUT_4XX = jsonencode({ restApiId = local.rest_api_id, responseType = "DEFAULT_4XX", responseParameters = local.cors_response_parameters })
    PUT_5XX = jsonencode({ restApiId = local.rest_api_id, responseType = "DEFAULT_5XX", responseParameters = local.cors_response_parameters })
    DEPLOY  = jsonencode({ restApiId = local.rest_api_id, stageName = local.stage_name, description = "Auto-redeploy after CORS origin update" })
  }
}

resource "terraform_data" "api_cors" {
  # Private mode: the UI and the API share the ALB origin, which the api root already allows.
  count = local.private_mode ? 0 : 1

  # A definition change resets the two responses to the definition's own (a new api deployment),
  # which drops this patch, so it also reruns when the api deployment id changes. In the CDK the two put calls
  # rerun only when their parameters change; RedeployApi runs on every deploy (Date.now() physical id).
  triggers_replace = merge(local.cors_calls, { api_deployment = data.aws_ssm_parameter.api["deployment-id"].insecure_value })

  provisioner "local-exec" {
    command     = "aws apigateway put-gateway-response --region \"$REGION\" --cli-input-json \"$PUT_4XX\" > /dev/null && aws apigateway put-gateway-response --region \"$REGION\" --cli-input-json \"$PUT_5XX\" > /dev/null && aws apigateway create-deployment --region \"$REGION\" --cli-input-json \"$DEPLOY\" > /dev/null"
    environment = merge(local.cors_calls, { REGION = var.aws_region })
  }
}

moved {
  from = terraform_data.api_cors
  to   = terraform_data.api_cors[0]
}
