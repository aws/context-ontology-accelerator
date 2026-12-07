// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as logs from "aws-cdk-lib/aws-logs";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as servicediscovery from "aws-cdk-lib/aws-servicediscovery";
import * as ssm from "aws-cdk-lib/aws-ssm";
import * as cr from "aws-cdk-lib/custom-resources";
import { DockerImageAsset, Platform } from "aws-cdk-lib/aws-ecr-assets";
import { randomUUID } from "crypto";
import { Construct } from "constructs";
import type { IAlarmActionStrategy } from "cdk-monitoring-constructs/lib/common/alarm/action";

import { SCLStack } from "../../constructs/scl-stack";
import { SclMonitoring } from "../../constructs";
import {
  resolveContext,
  resolveLambdaReservedConcurrency,
} from "../../context";
import { grantGuardDutyAgentPull } from "../../utils/guardduty-agent";
import { NetworkStack } from "../foundation/network-stack";

export interface VkgStackProps extends cdk.StackProps {
  /** Network stack providing VPC, subnets, and security groups. */
  readonly network: NetworkStack;

  /**
   * S3 bucket containing published ontology artifacts (Turtle + R2RML).
   * Owned by StorageStack and shared with OntologyStack (writer) +
   * ServeStack (reader).
   */
  readonly ontologyBucket: s3.IBucket;

  /** Shared Cloud Map private DNS namespace for service discovery. */
  readonly serviceNamespace: servicediscovery.IPrivateDnsNamespace;

  /** Fargate CPU units (default: 1024 = 1 vCPU). */
  readonly cpu?: number;

  /** Fargate memory in MiB (default: 2048 = 2 GB). */
  readonly memoryLimitMiB?: number;

  /** Container port for the Ontop SPARQL endpoint (default: 8080). */
  readonly containerPort?: number;

  /**
   * JVM args for the Ontop launcher, passed via ONTOP_JAVA_ARGS (NOT JAVA_OPTS,
   * which the launcher ignores). Default "-Xmx1536m -Xms512m"; a blank value
   * counts as unset. The stack appends -Dserver.address=127.0.0.1; see "VKG
   * Task Sizing" in external-docs/content/deploying.md.
   */
  readonly ontopJavaArgs?: string;

  /** Alarm action strategy for monitoring alarms. */
  readonly alarmAction?: IAlarmActionStrategy;
}

/**
 * VKG infrastructure stack — cluster, task definition, and reload automation.
 *
 * Per-namespace VKG services are provisioned dynamically by the reload Lambda
 * when an ontology is published (EventBridge event). No static "default" service
 * is deployed — VKG instances only exist when a namespace has a published ontology.
 *
 * This stack provides:
 * - ECS cluster for per-namespace VKG Fargate tasks
 * - Task definition template (image, roles, logging)
 * - Reload Lambda (EventBridge → provision or restart per-namespace service)
 * - Deploy-time rollout (custom resource → async sweep when the image changes)
 * - SSM parameters (cluster ARN, image URI, endpoint pattern)
 */
export class VkgStack extends SCLStack {
  /** The ECS cluster hosting per-namespace VKG services. */
  public readonly cluster: ecs.Cluster;

  /** The container port Ontop listens on. */
  public readonly containerPort: number;

  /** S3 bucket holding ontology artifacts. */
  public readonly ontologyBucket: s3.IBucket;

  constructor(scope: Construct, id: string, props: VkgStackProps) {
    super(scope, id, props);
    this.addComponentTag("vkg");

    const { prefix, envName, ssmPrefix, eventSourcePrefix } = resolveContext(
      this.node,
    );
    const resourcePrefix = `${prefix}-${envName}`;
    const vkgLogGroupArns = [
      `arn:aws:logs:${this.region}:${this.account}:log-group:/ecs/${resourcePrefix}-vkg-*`,
      `arn:aws:logs:${this.region}:${this.account}:log-group:/ecs/${resourcePrefix}-vkg-*:*`,
    ];
    const vpc = props.network.vpc;
    const ecsSecurityGroup = props.network.ecsSecurityGroup;

    const cpu = props.cpu ?? 1024;
    const memoryLimitMiB = props.memoryLimitMiB ?? 2048;
    // Ontop heap. The launcher reads ONTOP_JAVA_ARGS (NOT JAVA_OPTS), see
    // packages/vkg/entrypoint.sh. When not overridden, derive from task memory
    // (max heap ~= 75%, initial ~= 25%) so raising memoryLimitMiB alone scales the heap,
    // leaving headroom for the JVM, H2, and the Python facade. The same value goes to the
    // reload Lambda so per-namespace reloads match the CDK-provisioned service.
    //
    // Ontop's Spring Boot endpoint is bound to loopback whatever the heap args:
    // only translate-server calls it (localhost:8081), so it stays unreachable
    // from outside the task even if the port mappings or security group change.
    const ontopBaseArgs =
      props.ontopJavaArgs?.trim() ||
      `-Xmx${Math.max(512, Math.floor((memoryLimitMiB * 3) / 4))}m ` +
        `-Xms${Math.max(256, Math.floor(memoryLimitMiB / 4))}m`;
    const ontopJavaArgs = `${ontopBaseArgs} -Dserver.address=127.0.0.1`;
    this.containerPort = props.containerPort ?? 8080;
    const namespace = props.serviceNamespace;
    const cloudMapNamespaceName = namespace.namespaceName;

    this.ontologyBucket = props.ontologyBucket;

    // ECS Cluster (no default namespace — we create Cloud Map separately)
    this.cluster = new ecs.Cluster(this, "VkgCluster", {
      clusterName: this.prefixed("vkg-cluster"),
      vpc,
    });

    // Task Definition
    const taskDef = new ecs.FargateTaskDefinition(this, "VkgTaskDef", {
      family: this.prefixed("vkg-service"),
      cpu,
      memoryLimitMiB,
      runtimePlatform: {
        cpuArchitecture: ecs.CpuArchitecture.ARM64,
        operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
      },
    });
    // Per-namespace VKG task definitions reuse this execution role.
    grantGuardDutyAgentPull(taskDef);

    // Support pre-built image from CI (Kaniko) or local Docker build (fromAsset)
    const vkgImageUri = this.node.tryGetContext("vkg_image_uri") as
      | string
      | undefined;
    const ecrRepositoryArn = this.node.tryGetContext("ecr_repository_arn") as
      | string
      | undefined;
    const ecrRepositoryName = this.node.tryGetContext("ecr_repository_name") as
      | string
      | undefined;

    let containerImage: ecs.ContainerImage;
    // The ECR repository the image lives in; the reload Lambda reads the
    // digest a tag currently points at from it (ecr:DescribeImages).
    let imageRepositoryArn: string;
    // A CI-supplied tag may be pushed again for a new build (e.g. `-latest`),
    // so the URI alone does not say whether the image changed. An asset image
    // is tagged with its content hash, so its URI changes exactly when it does.
    let imageTagMayBeReused: boolean;
    if (vkgImageUri && ecrRepositoryArn && ecrRepositoryName) {
      const ecrRepo = cdk.aws_ecr.Repository.fromRepositoryAttributes(
        this,
        "VkgEcrRepo",
        { repositoryArn: ecrRepositoryArn, repositoryName: ecrRepositoryName },
      );
      containerImage = ecs.ContainerImage.fromEcrRepository(
        ecrRepo,
        vkgImageUri.split(":").pop() || "latest",
      );
      imageRepositoryArn = ecrRepositoryArn;
      imageTagMayBeReused = !vkgImageUri.includes("@sha256:");
    } else {
      // Same asset (and so the same content-hash image URI) that
      // ContainerImage.fromAsset builds; created explicitly so its repository
      // is known for the reload Lambda's least-privilege ECR read.
      const imageAsset = new DockerImageAsset(this, "VkgImageAsset", {
        directory: "../packages/vkg",
        platform: Platform.LINUX_ARM64,
      });
      containerImage = ecs.ContainerImage.fromDockerImageAsset(imageAsset);
      imageRepositoryArn = imageAsset.repository.repositoryArn;
      imageTagMayBeReused = false;
    }

    taskDef.addContainer("OntopContainer", {
      containerName: this.prefixed("ontop"),
      image: containerImage,
      environment: {
        ONTOLOGY_BUCKET: this.ontologyBucket.bucketName,
        ONTOLOGY_PREFIX: "ontologies/",
        ENDPOINT_PORT: String(this.containerPort),
        ONTOP_JAVA_ARGS: ontopJavaArgs,
      },
      portMappings: [
        {
          containerPort: this.containerPort,
          protocol: ecs.Protocol.TCP,
        },
      ],
      logging: ecs.LogDrivers.awsLogs({
        streamPrefix: "vkg",
      }),
      healthCheck: {
        command: [
          "CMD-SHELL",
          `curl -sf http://localhost:${this.containerPort}/health || exit 1`,
        ],
        interval: cdk.Duration.seconds(30),
        timeout: cdk.Duration.seconds(10),
        retries: 5,
        startPeriod: cdk.Duration.seconds(180),
      },
    });

    // Per-namespace isolation. Each namespace's VKG task runs under its own task
    // role, created by the reload Lambda, whose S3 read is scoped to
    // ontologies/<namespace>/latest/*. The template task role above is never used
    // to run a task — the reload Lambda registers every revision with the
    // per-namespace role — so it is left with no ontology access at all.
    //
    // A single tag-conditioned role cannot isolate namespaces here: ECS task-role
    // sessions cannot carry per-task principal tags, so aws:PrincipalTag/namespace
    // conditions have nothing to match. The reload Lambda therefore creates one
    // role per namespace. This permissions boundary caps every such role to
    // read-only access on the ontology bucket, so even a bug in a per-namespace
    // inline policy — or a compromised reload Lambda — can never grant write
    // access or reach another bucket. The reload Lambda's iam:CreateRole grant
    // below requires exactly this boundary (iam:PermissionsBoundary condition).
    const vkgTaskRoleBoundary = new iam.ManagedPolicy(
      this,
      "VkgTaskRoleBoundary",
      {
        managedPolicyName: this.prefixed("vkg-task-boundary"),
        description:
          "Permissions boundary for per-namespace VKG task roles: read-only on the ontology bucket, nothing else.",
        statements: [
          new iam.PolicyStatement({
            sid: "OntologyObjectRead",
            actions: ["s3:GetObject"],
            resources: [this.ontologyBucket.arnForObjects("ontologies/*")],
          }),
          new iam.PolicyStatement({
            sid: "OntologyBucketList",
            actions: ["s3:ListBucket"],
            resources: [this.ontologyBucket.bucketArn],
            conditions: { StringLike: { "s3:prefix": ["ontologies/*"] } },
          }),
        ],
      },
    );
    // Strict name prefix the reload Lambda (create) and the deletion pipeline
    // (delete) are scoped to. Keep it in step with _vkg_task_role_name() in
    // lambda/vkg-reload/index.py and cleanup.py in the control-plane package.
    const perNamespaceTaskRoleArn = `arn:aws:iam::${this.account}:role/${resourcePrefix}-vkg-task-*`;

    // CreateLogGroup: awslogs-create-group recreates a deleted group.
    taskDef.executionRole!.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: [
          "logs:CreateLogGroup",
          "logs:CreateLogStream",
          "logs:PutLogEvents",
        ],
        resources: vkgLogGroupArns,
      }),
    );
    // Revisions registered before log groups carried the deployment prefix log
    // to `/ecs/vkg-<ns>`. Remove once no VKG service runs such a revision.
    taskDef.executionRole!.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: [
          "logs:CreateLogGroup",
          "logs:CreateLogStream",
          "logs:PutLogEvents",
        ],
        resources: [
          `arn:aws:logs:${this.region}:${this.account}:log-group:/ecs/vkg-*`,
          `arn:aws:logs:${this.region}:${this.account}:log-group:/ecs/vkg-*:*`,
        ],
      }),
    );

    // Ingress on the container port is granted to the serve runtime's security
    // group by ServeStack (VkgIngress), the only VKG client.

    // SSM: VKG container image URI (source of truth for reload Lambda)
    const ontopContainer = taskDef.findContainer(this.prefixed("ontop"))!;
    const vkgImageParam = new ssm.StringParameter(
      this,
      "SsmVkgContainerImage",
      {
        parameterName: `${ssmPrefix}/vkg/container-image`,
        stringValue: ontopContainer.imageName,
        description: "Latest VKG container image URI (updated by CDK deploy)",
      },
    );

    // Ontology Reload (EventBridge → Lambda → ECS forceNewDeployment)
    // Reserved concurrency bounds this function's blast radius (it drives ECS
    // service updates). It is NOT serial: up to that many invocations (5 by
    // default) run at once, so a deploy's and a delete's events for the same
    // namespace can overlap; the handler decides from the files in latest/ and
    // re-reads them after every action. The sweep's per-namespace invocations
    // share the same limit; Lambda queues and retries the throttled ones.
    // Configurable via `lambda_reserved_concurrency`; `0`/undefined omits the
    // reservation so the stack deploys on reduced-quota accounts (see
    // resolveLambdaReservedConcurrency).
    const reservedConcurrency = resolveLambdaReservedConcurrency(this.node);
    const reloadFnName = this.prefixed("vkg-reload");
    const reloadFn = new lambda.Function(this, "VkgReloadFn", {
      functionName: reloadFnName,
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromAsset("lambda/vkg-reload"),
      environment: {
        CLUSTER_ARN: this.cluster.clusterArn,
        RESOURCE_PREFIX: resourcePrefix,
        CLOUD_MAP_NAMESPACE_ID: namespace.namespaceId,
        VKG_EXECUTION_ROLE_ARN: taskDef.executionRole!.roleArn,
        VKG_TASK_ROLE_BOUNDARY_ARN: vkgTaskRoleBoundary.managedPolicyArn,
        ONTOLOGY_BUCKET: this.ontologyBucket.bucketName,
        PRIVATE_SUBNET_IDS: vpc
          .selectSubnets({ subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS })
          .subnetIds.join(","),
        ECS_SECURITY_GROUP_ID: ecsSecurityGroup.securityGroupId,
        VKG_IMAGE_PARAM_NAME: vkgImageParam.parameterName,
        VKG_TASK_CPU: String(cpu),
        VKG_TASK_MEMORY: String(memoryLimitMiB),
        VKG_ONTOP_JAVA_ARGS: ontopJavaArgs,
      },
      // A sweep run lists the services and invokes this function once per
      // namespace, which grows with the namespace count, and one namespace's
      // run may act on latest/ up to four times; 2 minutes leaves room for both.
      timeout: cdk.Duration.minutes(2),
      reservedConcurrentExecutions: reservedConcurrency,
      logRetention: logs.RetentionDays.ONE_MONTH,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [ecsSecurityGroup],
    });

    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "ecs:UpdateService",
          "ecs:DescribeServices",
          "ecs:CreateService",
        ],
        resources: [
          `arn:aws:ecs:${this.region}:${this.account}:service/${this.cluster.clusterName}/*`,
        ],
      }),
    );
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        // The scheduled sweep enumerates per-namespace VKG services.
        // ecs:ListServices has no resource type in the IAM authorization model,
        // so it must use Resource:"*"; scope it to this cluster via the
        // ecs:cluster condition key instead (same shape as PutMetricData below).
        actions: ["ecs:ListServices"],
        resources: ["*"],
        conditions: {
          ArnEquals: { "ecs:cluster": this.cluster.clusterArn },
        },
      }),
    );
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        // The sweep compares the digest of each service's running tasks with
        // the digest the image tag points at, so a reused tag still rolls out.
        // ecs:ListTasks has no resource type either; scoped by ecs:cluster.
        actions: ["ecs:ListTasks"],
        resources: ["*"],
        conditions: {
          ArnEquals: { "ecs:cluster": this.cluster.clusterArn },
        },
      }),
    );
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ecs:DescribeTasks"],
        resources: [
          `arn:aws:ecs:${this.region}:${this.account}:task/${this.cluster.clusterName}/*`,
        ],
      }),
    );
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["ecr:DescribeImages"],
        resources: [imageRepositoryArn],
      }),
    );
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        // The sweep invokes this function once per namespace. The ARN is built
        // from the literal name: reloadFn.functionArn here (or grantInvoke on
        // itself) would make the function's role policy depend on the function,
        // which already depends on that policy: a circular dependency.
        actions: ["lambda:InvokeFunction"],
        resources: [
          `arn:aws:lambda:${this.region}:${this.account}:function:${reloadFnName}`,
        ],
      }),
    );
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        // Deregister/List have no resource type. The handler deregisters only
        // revisions of a namespace's own family that a newer one replaced.
        actions: [
          "ecs:RegisterTaskDefinition",
          "ecs:DescribeTaskDefinition",
          "ecs:ListTaskDefinitions",
          "ecs:DeregisterTaskDefinition",
        ],
        resources: ["*"],
      }),
    );
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["iam:PassRole"],
        resources: [taskDef.executionRole!.roleArn, perNamespaceTaskRoleArn],
        conditions: {
          StringEquals: { "iam:PassedToService": "ecs-tasks.amazonaws.com" },
        },
      }),
    );
    // Create each namespace's own task role. The iam:PermissionsBoundary
    // condition means the Lambda can only ever create a role that carries the
    // read-only ontology boundary above, so a created role can never exceed it.
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "CreateVkgTaskRole",
        actions: ["iam:CreateRole"],
        resources: [perNamespaceTaskRoleArn],
        conditions: {
          StringEquals: {
            "iam:PermissionsBoundary": vkgTaskRoleBoundary.managedPolicyArn,
          },
        },
      }),
    );
    // CreateRole with tags is also authorized as iam:TagRole, whose request
    // has no iam:PermissionsBoundary key, so TagRole cannot share the
    // statement above: there every CreateRole was denied. The Lambda may set
    // only the two tags it writes, on the per-namespace roles; nothing grants
    // access by these tags.
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "TagVkgTaskRole",
        actions: ["iam:TagRole"],
        resources: [perNamespaceTaskRoleArn],
        conditions: {
          "ForAllValues:StringEquals": {
            "aws:TagKeys": ["component", "namespace"],
          },
        },
      }),
    );
    // Attach the namespace-scoped inline policy (ontologies/<ns>/latest/*) to a
    // per-namespace task role, and read it back when it already exists. Deleting
    // the role on teardown is the deletion pipeline's job, not this Lambda's.
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        sid: "ManageVkgTaskRolePolicy",
        actions: ["iam:PutRolePolicy", "iam:GetRole"],
        resources: [perNamespaceTaskRoleArn],
      }),
    );
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "servicediscovery:CreateService",
          "servicediscovery:ListServices",
        ],
        resources: ["*"],
      }),
    );
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "application-autoscaling:RegisterScalableTarget",
          "application-autoscaling:PutScalingPolicy",
        ],
        resources: [
          `arn:aws:application-autoscaling:${this.region}:${this.account}:scalable-target/*`,
        ],
      }),
    );
    // A reload checks for existing scaling first; neither action has a resource type.
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "application-autoscaling:DescribeScalableTargets",
          "application-autoscaling:DescribeScalingPolicies",
        ],
        resources: ["*"],
      }),
    );
    // Application Auto Scaling creates its ECS service-linked role on the first
    // RegisterScalableTarget in an account, with the caller's permissions; without
    // this, scaling fails in a fresh account. Not an AWS::IAM::ServiceLinkedRole
    // in CDK: that fails to deploy where the role already exists.
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["iam:CreateServiceLinkedRole"],
        resources: [
          `arn:aws:iam::${this.account}:role/aws-service-role/ecs.application-autoscaling.amazonaws.com/AWSServiceRoleForApplicationAutoScaling_ECSService`,
        ],
        conditions: {
          StringEquals: {
            "iam:AWSServiceName": "ecs.application-autoscaling.amazonaws.com",
          },
        },
      }),
    );
    // Target tracking creates its alarms (TargetTracking-<resource id>-AlarmHigh/
    // Low-<uuid>) with the caller's permissions first; without these it falls
    // back to the service-linked role after an AccessDenied. Scoped to this
    // cluster's per-namespace services.
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: [
          "cloudwatch:PutMetricAlarm",
          "cloudwatch:DescribeAlarms",
          "cloudwatch:DeleteAlarms",
        ],
        resources: [
          `arn:aws:cloudwatch:${this.region}:${this.account}:alarm:TargetTracking-service/${this.cluster.clusterName}/${resourcePrefix}-vkg-*`,
        ],
      }),
    );
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["logs:CreateLogGroup", "logs:PutRetentionPolicy"],
        resources: vkgLogGroupArns,
      }),
    );
    // Retention on the unprefixed legacy group. Remove with the execution role's
    // legacy grant.
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["logs:PutRetentionPolicy"],
        resources: [
          `arn:aws:logs:${this.region}:${this.account}:log-group:/ecs/vkg-*`,
        ],
      }),
    );
    vkgImageParam.grantRead(reloadFn);
    // The handler lists ontologies/{ns}/latest/ to decide between reloading and
    // scaling to zero, and in a sweep whether the running tasks predate those
    // files (ListObjectsV2 is authorized as s3:ListBucket), scoped to those
    // prefixes only.
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["s3:ListBucket"],
        resources: [this.ontologyBucket.bucketArn],
        conditions: {
          StringLike: { "s3:prefix": ["ontologies/*/latest/*"] },
        },
      }),
    );
    // PutMetricData has no resource-level scoping; restrict by metric namespace.
    reloadFn.addToRolePolicy(
      new iam.PolicyStatement({
        actions: ["cloudwatch:PutMetricData"],
        resources: ["*"],
        conditions: {
          StringEquals: { "cloudwatch:namespace": "COA/VKG" },
        },
      }),
    );

    // Matches only this deployment's own event source. The default bus is shared
    // by every deployment in the account and Region, so a rule that also matched
    // the static `coa` source would provision this deployment's VKG services for
    // namespaces accepted in a `coa`-prefixed one, and nothing here deletes them.
    const scopedSource = `${eventSourcePrefix}.ontology`;
    new events.Rule(this, "OntologyPublishedRule", {
      ruleName: this.prefixed("ontology-reload"),
      eventPattern: {
        source: [scopedSource],
        // ``ontology.deployed`` is what ontology-engine emits when a version is
        // deployed (or the domain ontology is deleted, with version null).
        // ``ontology.published`` is the pre-versioning event; keep it for one
        // release so an older ontology-engine task still triggers a reload.
        detailType: ["ontology.deployed", "ontology.published"],
      },
      targets: [
        new targets.LambdaFunction(reloadFn, {
          maxEventAge: cdk.Duration.minutes(5),
          retryAttempts: 2,
        }),
      ],
    });

    // Scheduled sweep: weekly, reconcile every per-namespace VKG service to the latest SSM
    // image. OntologyPublishedRule only refreshes a namespace when one of its versions is
    // deployed, so a namespace that is never redeployed keeps its provision-time image.
    // Like an event, the sweep first matches serving to the files in latest/ (scale to zero
    // without them, back to one with them), which also repairs a lost event. A no-op for a
    // running service whose tasks already have the current digest and were created after its
    // files in latest/ were written, and whose revision runs as the namespace's own task
    // role. A task created before them missed a lost or late event and is restarted, since
    // VKG reads latest/ only at task start. The handler deploys with
    // a circuit breaker and rollback, so a bad image self-heals. The {sweep:true} invocation
    // only lists the services and asynchronously invokes the function once per namespace
    // ({sweep_namespace}), so each namespace has its own timeout and retries instead of the
    // whole sweep sharing one run.
    new events.Rule(this, "VkgReloadSweepRule", {
      ruleName: this.prefixed("vkg-reload-sweep"),
      schedule: events.Schedule.rate(cdk.Duration.days(7)),
      targets: [
        new targets.LambdaFunction(reloadFn, {
          event: events.RuleTargetInput.fromObject({ sweep: true }),
        }),
      ],
    });

    // Deploy-time rollout: run the same sweep once after a deploy that may have changed the
    // VKG image. The image URI is in the payload, so CloudFormation calls this when it
    // changes; a per-synth deploy id forces a run for CI tags that can be pushed again.
    // The invoke is asynchronous (InvocationType Event), so a slow or failing rollout never
    // blocks or rolls back the deploy; an ECS API error raises the ReloadFailed alarm
    // below. The handler reads the image from SSM, so the parameter must be written before
    // the invoke (explicit dependency).
    const imageRolloutCall: cr.AwsSdkCall = {
      service: "Lambda",
      action: "invoke",
      parameters: {
        FunctionName: reloadFn.functionName,
        InvocationType: "Event",
        Payload: this.toJsonString({
          sweep: true,
          trigger: "deploy",
          image: ontopContainer.imageName,
          // Bump when the sweep must reach existing namespaces on an upgrade
          // whose image is unchanged: 1 = add missing auto-scaling, 2 = move
          // each service onto its own task role.
          reconcile: 2,
          ...(imageTagMayBeReused ? { deployId: randomUUID() } : {}),
        }),
      },
      outputPaths: ["StatusCode"],
      physicalResourceId: cr.PhysicalResourceId.of(
        this.prefixed("vkg-image-rollout"),
      ),
    };
    const imageRollout = new cr.AwsCustomResource(this, "VkgImageRollout", {
      functionName: this.prefixed("vkg-image-rollout"),
      installLatestAwsSdk: false,
      logGroup: new logs.LogGroup(this, "VkgImageRolloutLogs", {
        logGroupName: `/aws/lambda/${this.prefixed("vkg-image-rollout")}`,
        retention: logs.RetentionDays.ONE_MONTH,
        removalPolicy: cdk.RemovalPolicy.DESTROY,
      }),
      onCreate: imageRolloutCall,
      onUpdate: imageRolloutCall,
      policy: cr.AwsCustomResourcePolicy.fromStatements([
        new iam.PolicyStatement({
          actions: ["lambda:InvokeFunction"],
          resources: [reloadFn.functionArn],
        }),
      ]),
    });
    imageRollout.node.addDependency(vkgImageParam);
    imageRollout.node.addDependency(reloadFn);
    // The sweep registers revisions that log through the execution role's grants.
    imageRollout.node.addDependency(taskDef.executionRole!);

    // OE monitoring (cdk-monitoring-constructs)
    new SclMonitoring(this, "Monitoring", {
      alarmNamePrefix: this.prefixed("vkg"),
      alarmAction: props.alarmAction,
    }).monitorClusterCpuMem(this.cluster.clusterName, "vkg");

    // Alarm on VKG reload failures. The reload Lambda emits
    // ReloadFailed both per-Namespace (for drill-down) and as an undimensioned
    // cluster-wide roll-up; the alarm evaluates the roll-up series. A metric
    // alarm CANNOT be backed by a SEARCH() expression (CloudFormation rejects it
    // with "SEARCH is not supported on Metric Alarms"), so we alarm on the
    // concrete undimensioned Sum, which receives data from every namespace.
    new cloudwatch.Alarm(this, "ReloadFailedAlarm", {
      alarmName: this.prefixed("vkg-reload-failed"),
      alarmDescription:
        "VKG ontology reload failed — the namespace may be serving stale or unavailable results",
      metric: new cloudwatch.Metric({
        namespace: "COA/VKG",
        metricName: "ReloadFailed",
        statistic: "Sum",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    // A namespace whose auto-scaling could not be configured stays at one task;
    // the reload itself succeeds, so this is separate from ReloadFailed.
    new cloudwatch.Alarm(this, "AutoScalingFailedAlarm", {
      alarmName: this.prefixed("vkg-autoscaling-failed"),
      alarmDescription:
        "VKG auto-scaling could not be configured for a namespace, so its service stays at one task. See autoscaling_failed in the vkg-reload logs.",
      metric: new cloudwatch.Metric({
        namespace: "COA/VKG",
        metricName: "AutoScalingFailed",
        statistic: "Sum",
        period: cdk.Duration.minutes(5),
      }),
      threshold: 1,
      comparisonOperator:
        cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });

    // SSM Parameters
    new ssm.StringParameter(this, "SsmVkgClusterArn", {
      parameterName: `${ssmPrefix}/vkg/cluster-arn`,
      stringValue: this.cluster.clusterArn,
      description: "VKG ECS cluster ARN",
    });

    new ssm.StringParameter(this, "SsmVkgEndpoint", {
      parameterName: `${ssmPrefix}/vkg/endpoint`,
      stringValue: `http://vkg.${cloudMapNamespaceName}:${this.containerPort}`,
      description:
        "VKG endpoint pattern (per-namespace services resolve as vkg-{ns}.domain:port)",
    });

    // CfnOutputs
    new cdk.CfnOutput(this, "VkgClusterArn", {
      value: this.cluster.clusterArn,
      description: "VKG ECS cluster ARN",
    });

    new cdk.CfnOutput(this, "VkgEndpointPattern", {
      value: `http://vkg.${cloudMapNamespaceName}:${this.containerPort}`,
      description: "VKG endpoint pattern (per-namespace: vkg-{ns}.domain:port)",
    });
  }
}
