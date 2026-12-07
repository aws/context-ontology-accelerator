# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""VKG Reload Lambda: provisions, redeploys or scales to zero a per-namespace VKG service on ontology deploy.

On every reload, registers a new task definition revision with the latest container
image (from SSM, written by CDK deploy) before forcing a new deployment. This ensures
ontology reloads always pick up the latest VKG image, not a stale one from provision time.

What to do is decided by the VKG files in ``latest/``, not by the event's
``version``: events are async and retried, so a delete's and a deploy's can land in
either order. Without loadable files the service is scaled to zero (never
provisioned); with them it is reloaded, and scaled back to one if it was at zero.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time

import boto3
from botocore.exceptions import ClientError

ecs = boto3.client("ecs")
ecr = boto3.client("ecr")
sd = boto3.client("servicediscovery")
ssm = boto3.client("ssm")
iam = boto3.client("iam")
autoscaling = boto3.client("application-autoscaling")
cloudwatch = boto3.client("cloudwatch")
logs = boto3.client("logs")
s3 = boto3.client("s3")
lambda_client = boto3.client("lambda")

_NS_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")

# <registry>.dkr.ecr.<region>.amazonaws.com[.cn]/<repo>[:<tag>][@sha256:<digest>]
_ECR_IMAGE = re.compile(
    r"^(?P<registry>\d{12})\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com(?:\.cn)?/"
    r"(?P<repo>[a-z0-9][a-z0-9._/-]*?)(?::(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}))?"
    r"(?:@(?P<digest>sha256:[0-9a-f]{64}))?$"
)
_DIGEST_SUFFIX = re.compile(r"@(?P<digest>sha256:[0-9a-f]{64})$")

# Reload-outcome metrics. The vkg stack alarms on ReloadFailed and AutoScalingFailed.
_METRIC_NAMESPACE = "COA/VKG"

# The first RegisterScalableTarget in an account creates Application Auto Scaling's
# service-linked role. Until IAM propagates it, that call fails with this message.
_SLR_NOT_READY = "Unable to assume IAM role"
_SLR_RETRY_DELAYS = (5, 10, 20)
# True after one registration used up all its retries. The rest of the invocation
# then fails fast, so an invocation waits at most once. handler() resets it.
_slr_retries_spent = False

# Binds Ontop's endpoint to loopback; translate-server is its only caller.
_ONTOP_LOOPBACK_ARG = "-Dserver.address=127.0.0.1"

_LOG_RETENTION_DAYS = 30

# The single inline policy the reload Lambda writes on each per-namespace task
# role. One fixed name means put_role_policy overwrites the same policy on every
# reload, so a role never accumulates more than one inline policy. Teardown
# (control-plane cleanup.py) deletes whatever inline policies a role has by
# listing them, so it does not depend on this name.
_TASK_ROLE_INLINE_POLICY = "ontology-read"

# Revision cleanup stops when less than this much invocation time is left, so a
# backlog of stale revisions can't time the Lambda out; the next reload goes on.
_CLEANUP_MIN_REMAINING_MS = 10_000

# Circuit breaker + rollback: paired with the container's functional /health
# probe, a broken reload never goes healthy and rolls back to the last-good task.
_DEPLOY_CONFIG = {
    "minimumHealthyPercent": 100,
    "maximumPercent": 200,
    "deploymentCircuitBreaker": {"enable": True, "rollback": True},
}

# Where VKG reads a namespace's files: ``{bucket}/{_ONTOLOGY_PREFIX}{ns}/latest/``.
_ONTOLOGY_PREFIX = "ontologies/"
# The latest/ files packages/vkg/entrypoint.sh fetches, by exact key. It reads
# mappings.obda only with VKG_ALLOW_OBDA=true, a task-definition setting this
# Lambda does not see; it counts the file anyway and so errs toward a reload.
_VKG_ONTOLOGY = "ontology.ttl"
_VKG_MAPPINGS = ("mappings.r2rml", "mappings.obda")
_VKG_FILES = (_VKG_ONTOLOGY, *_VKG_MAPPINGS, "schema.sql")

# Actions _reconcile takes before giving up on a latest/ that keeps changing.
_MAX_RECONCILE_ROUNDS = 4


def _emit_metric(name, namespace):
    """Emit a reload-outcome metric. Never raises.

    Each metric is published twice: once dimensioned by Namespace (for
    per-namespace dashboards / drill-down) and once with no dimensions (a
    cluster-wide roll-up). The undimensioned series is what the vkg stack's
    ReloadFailedAlarm evaluates: CloudWatch metric alarms cannot be backed by a
    SEARCH() expression, so the alarm needs a single concrete series that
    actually receives data across all namespaces.
    """
    try:
        cloudwatch.put_metric_data(
            Namespace=_METRIC_NAMESPACE,
            MetricData=[
                {
                    "MetricName": name,
                    "Value": 1,
                    "Unit": "Count",
                    "Dimensions": [{"Name": "Namespace", "Value": namespace}],
                },
                {
                    "MetricName": name,
                    "Value": 1,
                    "Unit": "Count",
                },
            ],
        )
    except Exception as e:  # pragma: no cover - defensive
        print(json.dumps({"action": "metric_emit_failed", "metric": name, "error": str(e)}))


def handler(event, context):
    """Provision or redeploy per-namespace VKG service(s).

    Three entry modes:

    * **Per-namespace** (EventBridge ``ontology.deployed``, or the legacy ``ontology.published``):
      the event carries ``detail.namespace`` and only that namespace is reconciled with its
      ``latest/`` files (see ``_reconcile``). ``detail.version`` is only logged. An unexpected
      error is re-raised after emitting ``ReloadFailed``, so Lambda retries that namespace alone.
    * **Sweep** (``{"sweep": true}``, from the weekly rule and the deploy-time custom
      resource): lists every ``<prefix>-vkg-*`` service in the cluster and asynchronously
      invokes this function once per namespace (see ``_sweep``), so namespaces whose ontology
      is never redeployed still pick up base-image bumps and a lost or late event is corrected.
      A single bad namespace never fails the sweep.
    * **Sweep namespace** (``{"sweep_namespace": ns}``, sent by the sweep): one
      namespace is reconciled like an event, reloaded ones against the latest
      SSM image, except that a service is left alone when its running tasks
      already have that image's digest and were created after its ``latest/``
      files were written, and its revision runs as the namespace's own task role.
    """
    global _slr_retries_spent
    _slr_retries_spent = False
    cluster = os.environ["CLUSTER_ARN"]
    prefix = os.environ["RESOURCE_PREFIX"]

    if event.get("sweep") is True:
        return _sweep(cluster, prefix, str(event.get("trigger") or "schedule"))

    if "sweep_namespace" in event:
        ns, version = event["sweep_namespace"], f"sweep-{event.get('trigger') or 'schedule'}"
    else:
        ns = event.get("detail", {}).get("namespace", "unknown")
        version = event.get("detail", {}).get("version", "unknown")

    if not isinstance(ns, str) or ns == "unknown" or not _NS_PATTERN.match(ns):
        print(json.dumps({"action": "reload_skipped", "reason": "missing or invalid namespace"}))
        return {"status": "skipped", "reason": "missing or invalid namespace"}

    # The default event bus is shared by every deployment in the account and Region.
    # An event emitted from another deployment names that deployment's bucket, so a
    # namespace this one does not own is skipped instead of getting a service that
    # no teardown here would ever delete.
    event_bucket = event.get("detail", {}).get("s3Bucket")
    own_bucket = os.environ.get("ONTOLOGY_BUCKET", "")
    if event_bucket and own_bucket and event_bucket != own_bucket:
        print(json.dumps({"action": "reload_skipped", "reason": "event from another deployment", "namespace": ns}))
        return {"status": "skipped", "reason": "event from another deployment"}

    # A sweep leaves a service alone once its tasks run the current image digest
    # and have loaded latest/; an event restarts it anyway so the task loads the
    # newly deployed files.
    return _reconcile(ns, version, cluster, prefix, restart_if_current="sweep_namespace" not in event, context=context)


def _sweep(cluster, prefix, trigger="schedule"):
    """Fan out one async ``{"sweep_namespace": ns}`` invocation per ``<prefix>-vkg-*`` service.

    Reconciling every namespace inside this invocation outgrew the function timeout,
    and a timed-out sweep is retried from the first namespace, so the tail was
    never reached. Each namespace now runs (and is retried) in its own invocation,
    which leaves a service alone when its running tasks already have the digest
    the SSM image resolves to and have loaded its ``latest/`` (see ``_reload_one``).
    ``trigger`` goes with each invocation so its logs show which sweep ran it.
    The image is resolved first only to fail fast before dispatching anything.
    A namespace whose Invoke fails gets ``ReloadFailed`` and the sweep continues:
    raising would make Lambda retry the whole sweep and re-dispatch the rest.
    """
    print(json.dumps({"action": "sweep_start", "cluster": cluster, "trigger": trigger}))
    container_image = _resolve_container_image()
    if not container_image:
        print(json.dumps({"action": "sweep_failed", "reason": "cannot resolve container image"}))
        _emit_metric("ReloadFailed", "sweep")
        return {"status": "failed", "reason": "cannot resolve container image"}

    try:
        namespaces = _list_vkg_namespaces(cluster, prefix)
    except Exception as e:
        # A failed ListServices (throttling, IAM denial, bad cluster) must not
        # raise uncaught — surface it like every other reload failure so the
        # ReloadFailed alarm fires and the run ends cleanly.
        print(json.dumps({"action": "sweep_failed", "reason": "list_services_failed", "error": str(e)}))
        _emit_metric("ReloadFailed", "sweep")
        return {"status": "failed", "reason": f"list services failed: {e}"}

    function_name = os.environ["AWS_LAMBDA_FUNCTION_NAME"]
    results = []
    for ns in namespaces:
        try:
            lambda_client.invoke(
                FunctionName=function_name,
                InvocationType="Event",
                Payload=json.dumps({"sweep_namespace": ns, "trigger": trigger}),
            )
            results.append({"namespace": ns, "status": "dispatched"})
        except Exception as e:  # one bad namespace must not abort the sweep
            print(json.dumps({"action": "sweep_dispatch_failed", "namespace": ns, "error": str(e)}))
            _emit_metric("ReloadFailed", ns)
            results.append({"namespace": ns, "status": "failed", "error": str(e)})

    dispatched = sum(1 for r in results if r["status"] == "dispatched")
    print(
        json.dumps({"action": "sweep_dispatched", "trigger": trigger, "total": len(results), "dispatched": dispatched})
    )
    return {"status": "sweep_dispatched", "total": len(results), "dispatched": dispatched, "results": results}


def _list_vkg_namespaces(cluster, prefix):
    """Return the namespace id of every ``<prefix>-vkg-*`` service in the cluster."""
    marker = f"{prefix}-vkg-"
    namespaces = []
    paginator = ecs.get_paginator("list_services")
    for page in paginator.paginate(cluster=cluster):
        for arn in page.get("serviceArns", []):
            name = arn.split("/")[-1]
            if name.startswith(marker):
                namespaces.append(name[len(marker) :])
    return namespaces


def _reconcile(ns, version, cluster, prefix, restart_if_current=True, context=None):
    """Make a namespace's VKG serving match the VKG files in its ``latest/``.

    Servable files: reload (``_reload_one`` provisions a missing service and scales
    one at zero back up). None: scale to zero (``_scale_to_zero`` never provisions).
    A sweep passes ``restart_if_current=False``, so ``_reload_one`` leaves a service
    alone once its tasks run the current image digest and have loaded ``latest/``.
    ``version`` is only logged: retried events arrive out of order. A deploy or
    delete (and its own invocation) can land while this acts, so ``latest/`` is read
    again after every action until it matches the last one: whichever invocation
    writes last also reads last.

    Raises:
        RuntimeError: After emitting ``ReloadFailed`` when ``latest/`` still differs
            from the last action after ``_MAX_RECONCILE_ROUNDS`` actions; the async
            retry reads it again later.
    """
    servable = _latest_servable(ns)
    print(json.dumps({"action": "reconcile_start", "namespace": ns, "version": version, "servable": servable}))
    for _ in range(_MAX_RECONCILE_ROUNDS):
        if servable:
            result = _reload_one(ns, version, cluster, prefix, restart_if_current, context)
        else:
            result = _scale_to_zero(ns, version, cluster, prefix, context)
        now = _latest_servable(ns)
        if now == servable:
            return result
        print(json.dumps({"action": "latest_changed", "namespace": ns, "servable": now}))
        servable = now
    print(json.dumps({"action": "reconcile_failed", "namespace": ns, "reason": "latest/ kept changing"}))
    _emit_metric("ReloadFailed", ns)
    raise RuntimeError(f"latest/ kept changing for {ns} over {_MAX_RECONCILE_ROUNDS} rounds")


def _latest_servable(ns):
    """Whether ``latest/`` holds the files ``packages/vkg/entrypoint.sh`` needs to load.

    Mirrors the entrypoint's exact keys: ``ontology.ttl`` AND ``mappings.r2rml``
    (or ``mappings.obda``, see ``_VKG_MAPPINGS``). A non-empty prefix is not enough:
    ``clear_latest`` deletes only the VKG files and leaves ``examples.json``, and
    other ``*.ttl`` files such as the SHACL artifacts are not the ontology.

    Raises:
        Exception: Re-raised after emitting ``ReloadFailed`` when ``latest/`` cannot
            be listed, so the event is retried instead of acted on blind.
    """
    try:
        pages = s3.get_paginator("list_objects_v2").paginate(
            Bucket=os.environ["ONTOLOGY_BUCKET"], Prefix=f"{_ONTOLOGY_PREFIX}{ns}/latest/", Delimiter="/"
        )
        names = [obj["Key"].rsplit("/", 1)[-1] for page in pages for obj in page.get("Contents", [])]
    except Exception as e:
        print(
            json.dumps(
                {"action": "latest_list_failed", "namespace": ns, "error_type": type(e).__name__, "error": str(e)}
            )
        )
        _emit_metric("ReloadFailed", ns)
        raise
    return _VKG_ONTOLOGY in names and any(name in names for name in _VKG_MAPPINGS)


def _reload_one(ns, version, cluster, prefix, restart_if_current=True, context=None):
    """Reconcile a single namespace's VKG service to the latest image.

    Registers a fresh task-definition revision, which runs as the namespace's own task role
    (``_ensure_task_role``), when the service names a different image or another task role.
    For the same image URI and role it forces a new deployment when ``restart_if_current`` is true
    (an ``ontology.deployed`` event must restart the task to load the new files); otherwise
    (the sweep) it leaves the service alone only when every running task's digest equals the
    digest the URI resolves to now and every running task was created after the newest file
    VKG loads from ``latest/`` was written, restarting when a digest or a time is unknown.
    An ACTIVE service at zero (see ``_scale_to_zero``) is scaled back to one, MinCapacity
    first, and never left alone. If either auto scaling call fails, it still gets its task,
    and ``ReloadFailed`` is emitted as well: MinCapacity stays 0 when the scalable target
    was not registered. Provisions the service if it does not exist, and re-raises after
    emitting ``ReloadFailed`` on an unexpected error.
    An existing service without its scalable target or CPU policy gets them
    (``_ensure_auto_scaling``). A failure there emits ``AutoScalingFailed`` and
    does not fail the reload.
    """
    service_name = f"{prefix}-vkg-{ns}"
    log = {"action": "reload_start", "namespace": ns, "version": version, "cluster": cluster, "service": service_name}
    print(json.dumps(log))

    try:
        container_image = _resolve_container_image()
        if not container_image:
            print(json.dumps({"action": "reload_failed", "namespace": ns, "reason": "cannot resolve container image"}))
            _emit_metric("ReloadFailed", ns)
            return {"status": "failed", "reason": "cannot resolve container image"}

        current = _get_current_service_state(cluster, service_name)
        if current is None:
            # No ACTIVE service: provision it, registering its first revision once.
            raise _ServiceMissing(service_name)
        current_task_def, current_image, current_task_role, desired_count, deployed_task_defs = current

        # A service still on the shared task role (or any role that is not this
        # namespace's own) must be re-registered onto its per-namespace role, even
        # when the image has not changed, so it stops reading every namespace's
        # ontology prefix. An unknown (empty) role is treated as current: in
        # production the task definition always names a role, so this only spares
        # the reuse path when the role genuinely cannot be read.
        expected_task_role = _vkg_task_role_name(prefix, ns)
        role_is_current = (not current_task_role) or current_task_role.rpartition("/")[2] == expected_task_role

        scale_up = {}
        min_capacity_restored = None
        if desired_count == 0:
            # MinCapacity first, mirroring _scale_to_zero.
            min_capacity_restored = _configure_auto_scaling(cluster, service_name, ns)
            scale_up = {"desiredCount": 1}

        # Never skip a service at zero: tasks still stopping can report the current digest.
        # A service on another role is never skipped either, whatever its digest.
        if current_image == container_image and role_is_current and not restart_if_current and not scale_up:
            target_digest = _resolve_image_digest(container_image)
            running_digests, oldest_task = _running_image_digests(cluster, service_name)
            if target_digest and running_digests and running_digests == {target_digest}:
                # VKG reads latest/ only when a task starts: a task created before the
                # newest file there missed that deploy's reload (a lost or late event).
                written_at = _latest_written_at(ns)
                if written_at and oldest_task and oldest_task > written_at:
                    print(
                        json.dumps(
                            {
                                "action": "image_current_skipped",
                                "namespace": ns,
                                "image": container_image,
                                "digest": target_digest,
                            }
                        )
                    )
                    _ensure_auto_scaling(cluster, service_name, ns)
                    return {"status": "unchanged", "namespace": ns}
                print(
                    json.dumps(
                        {
                            "action": "latest_not_loaded",
                            "namespace": ns,
                            "latest_written": written_at.isoformat() if written_at else "(unknown)",
                            "oldest_task_created": oldest_task.isoformat() if oldest_task else "(unknown)",
                        }
                    )
                )
            else:
                # Same URI but a different (or unknown) digest: the tag now points at another
                # build, or we cannot tell. Restart so ECS re-resolves the tag.
                known = bool(target_digest and running_digests)
                print(
                    json.dumps(
                        {
                            "action": "image_digest_changed" if known else "image_digest_unknown",
                            "namespace": ns,
                            "image": container_image,
                            "target_digest": target_digest or "(unknown)",
                            "running_digests": sorted(running_digests) or ["(unknown)"],
                        }
                    )
                )
        new_task_def = current_task_def
        if current_image == container_image and role_is_current:
            if restart_if_current:
                print(json.dumps({"action": "image_unchanged", "namespace": ns, "image": container_image}))
            resp = ecs.update_service(
                cluster=cluster,
                service=service_name,
                forceNewDeployment=True,
                deploymentConfiguration=_DEPLOY_CONFIG,
                **scale_up,
            )
        else:
            print(
                json.dumps(
                    {
                        "action": "image_updated" if current_image != container_image else "task_role_migrated",
                        "namespace": ns,
                        "old_image": current_image or "(unknown)",
                        "new_image": container_image,
                        "task_role_stale": not role_is_current,
                    }
                )
            )
            new_task_def = _register_task_definition(ns, prefix, container_image)
            resp = ecs.update_service(
                cluster=cluster,
                service=service_name,
                taskDefinition=new_task_def,
                forceNewDeployment=True,
                deploymentConfiguration=_DEPLOY_CONFIG,
                **scale_up,
            )
        deployment_id = resp["service"].get("deployments", [{}])[0].get("id", "unknown")
        print(
            json.dumps(
                {
                    "action": "reload_triggered",
                    "namespace": ns,
                    "version": version,
                    "service": service_name,
                    "deployment_id": deployment_id,
                    "image": container_image,
                    "image_changed": current_image != container_image,
                    "scaled_up_from_zero": bool(scale_up),
                    **({"min_capacity_restored": min_capacity_restored} if scale_up else {}),
                }
            )
        )
        _emit_metric("ReloadTriggered", ns)
        if min_capacity_restored is False:
            # The task count is back, but MinCapacity may still be 0, so auto scaling can
            # lower it again, or the CPU policy may be missing; ReloadFailed is what the
            # stack alarms on.
            _emit_metric("ReloadFailed", ns)
        if not scale_up:  # a scale-up from zero has just registered scaling
            _ensure_auto_scaling(cluster, service_name, ns)
        # Every revision a deployment still uses may be the circuit breaker's rollback
        # target (the last completed one), so all of them stay ACTIVE.
        if current_task_def:
            deployed_task_defs += _deployment_task_defs(resp.get("service") or {})
            _deregister_older_revisions([new_task_def, current_task_def, *deployed_task_defs], context)
        return {"status": "reload_triggered", "namespace": ns, "deployment_id": deployment_id}
    except (_ServiceMissing, ecs.exceptions.ServiceNotFoundException, ecs.exceptions.ServiceNotActiveException):
        print(json.dumps({"action": "provision_start", "namespace": ns, "service": service_name}))
        return _provision_and_deploy(ns, service_name, cluster, prefix, version, container_image, context)
    except Exception as e:
        print(
            json.dumps(
                {
                    "action": "reload_failed",
                    "namespace": ns,
                    "service": service_name,
                    "error_type": type(e).__name__,
                    "error": str(e),
                }
            )
        )
        _emit_metric("ReloadFailed", ns)
        raise


def _scale_to_zero(ns, version, cluster, prefix, context=None):
    """Stop serving a namespace whose ``latest/`` has no loadable files (domain ontology deleted).

    A redeploy would boot a task that fails its ``/health`` check and rolls back,
    leaving the old task serving the deleted ontology. Lowers MinCapacity to 0
    first so auto scaling cannot undo the new desired count, then scales the
    service to zero. A missing, INACTIVE or DRAINING service is left alone (never
    provisioned from an empty ``latest/``), and so is one already at zero. After
    scaling down, the family's older revisions are deregistered as after a reload.

    Raises:
        Exception: Re-raised after emitting ``ReloadFailed`` on an unexpected error.
    """
    service_name = f"{prefix}-vkg-{ns}"
    log = {
        "action": "scale_to_zero_start",
        "namespace": ns,
        "version": version,
        "cluster": cluster,
        "service": service_name,
    }
    print(json.dumps(log))

    try:
        # A missing service comes back under ``failures``; a deleted one as INACTIVE/DRAINING.
        services = ecs.describe_services(cluster=cluster, services=[service_name]).get("services", [])
        active = [svc for svc in services if svc.get("status") == "ACTIVE"]
        if not active:
            reason = "nothing to serve"
        elif active[0].get("desiredCount") == 0:
            reason = "already scaled to zero"
        else:
            reason = None
        if reason:
            print(json.dumps({"action": "scale_to_zero_skipped", "namespace": ns, "reason": reason}))
            return {"status": "skipped", "namespace": ns, "reason": reason}
        _configure_auto_scaling(cluster, service_name, ns, min_capacity=0)
        ecs.update_service(cluster=cluster, service=service_name, desiredCount=0)
    except Exception as e:
        print(
            json.dumps(
                {
                    "action": "scale_to_zero_failed",
                    "namespace": ns,
                    "service": service_name,
                    "error_type": type(e).__name__,
                    "error": str(e),
                }
            )
        )
        _emit_metric("ReloadFailed", ns)
        raise

    print(json.dumps({"action": "scaled_to_zero", "namespace": ns, "service": service_name}))
    # The service's revision stays for the next scale-up, and so do those of its
    # unfinished deployments (a rollback target). Nothing is registered here, so a
    # concurrent reload's revision is newer than every kept one and stays too.
    if active[0].get("taskDefinition"):
        _deregister_older_revisions([active[0]["taskDefinition"], *_deployment_task_defs(active[0])], context)
    return {"status": "scaled_to_zero", "namespace": ns, "service": service_name}


class _ServiceMissing(Exception):
    """The namespace has no ACTIVE VKG service yet."""


def _deployment_task_defs(service):
    """The task definitions of the service's PRIMARY and ACTIVE deployments."""
    return [
        d["taskDefinition"]
        for d in service.get("deployments") or []
        if d.get("taskDefinition") and d.get("status", "ACTIVE") in ("PRIMARY", "ACTIVE")
    ]


def _get_current_service_state(cluster, service_name):
    """Return ``(task_def_arn, image, task_role_arn, desired_count, deployment_task_defs)`` of the ACTIVE service.

    Returns None when there is no ACTIVE service, so the caller provisions one. An
    INACTIVE or DRAINING service also reports a desired count of 0, but it was
    deleted, not scaled to zero. A failed task definition lookup returns empty
    values except the desired count, so the caller registers a revision and
    updates the service (scaling it up from zero if needed) without any cleanup.

    Raises:
        Exception: DescribeServices failed other than NotFound/NotActive. Guessing
            would force-deploy a zero-count service and leave it at zero.
    """
    try:
        services = ecs.describe_services(cluster=cluster, services=[service_name]).get("services", [])
    except (ecs.exceptions.ServiceNotFoundException, ecs.exceptions.ServiceNotActiveException):
        return None
    if not services or services[0].get("status", "ACTIVE") != "ACTIVE":
        return None
    desired_count = services[0].get("desiredCount")
    try:
        task_def_arn = services[0]["taskDefinition"]
        td_resp = ecs.describe_task_definition(taskDefinition=task_def_arn)
        task_def = td_resp["taskDefinition"]
        containers = task_def.get("containerDefinitions", [])
        image = containers[0].get("image", "") if containers else ""
        task_role_arn = task_def.get("taskRoleArn", "")
    except Exception as e:
        print(json.dumps({"action": "get_image_failed", "service": service_name, "error_type": type(e).__name__}))
        return "", "", "", desired_count, []
    return task_def_arn, image, task_role_arn, desired_count, _deployment_task_defs(services[0])


def _deregister_older_revisions(keep_arns, context=None):
    """Deregister the family's ACTIVE revisions that are not in ``keep_arns``. Never raises.

    The family is the one of ``keep_arns[0]``. Revisions newer than every kept
    one are left alone, so a concurrent reload's fresh revision is never pulled
    from under it. One failed deregistration doesn't stop the rest. The cleanup
    stops when ``context`` has less than ``_CLEANUP_MIN_REMAINING_MS`` left; the
    remaining revisions are logged and left for the next reload.
    """
    family, _, _ = keep_arns[0].rpartition("/")[2].rpartition(":")
    keep = set()
    for arn in keep_arns:
        fam, _, rev = arn.rpartition("/")[2].rpartition(":")
        if fam == family and rev.isdigit():
            keep.add(int(rev))
    if not family or not keep:
        return
    try:
        stale = []
        paginator = ecs.get_paginator("list_task_definitions")
        # familyPrefix is a prefix match: compare the exact family on each ARN.
        for page in paginator.paginate(familyPrefix=family, status="ACTIVE"):
            for arn in page.get("taskDefinitionArns", []):
                fam, _, rev = arn.rpartition("/")[2].rpartition(":")
                if fam == family and rev.isdigit() and int(rev) < max(keep) and int(rev) not in keep:
                    stale.append(arn)
    except Exception as e:
        print(json.dumps({"action": "task_defs_list_failed", "family": family, "error": str(e)}))
        return
    done = failed = 0
    for i, arn in enumerate(stale):
        if context is not None and context.get_remaining_time_in_millis() < _CLEANUP_MIN_REMAINING_MS:
            print(json.dumps({"action": "task_defs_deregister_deferred", "family": family, "left": len(stale) - i}))
            break
        try:
            ecs.deregister_task_definition(taskDefinition=arn)
            done += 1
        except Exception as e:
            failed += 1
            print(json.dumps({"action": "task_def_deregister_failed", "task_def_arn": arn, "error": str(e)}))
    if done or failed:
        print(json.dumps({"action": "task_defs_deregistered", "family": family, "count": done, "failed": failed}))


def _running_image_digests(cluster, service_name):
    """Return the image digests of the service's RUNNING tasks and when the oldest was created.

    An empty set means "unknown": no running task, a task that has not reported
    a digest yet, or an API error. The caller then restarts the service rather
    than skipping it. The creation time is None when any task's is unknown.
    """
    try:
        arns = ecs.list_tasks(cluster=cluster, serviceName=service_name, desiredStatus="RUNNING").get("taskArns", [])
        if not arns:
            return set(), None
        digests, created = set(), []
        for i in range(0, len(arns), 100):
            for task in ecs.describe_tasks(cluster=cluster, tasks=arns[i : i + 100]).get("tasks", []):
                containers = task.get("containers") or []
                digest = containers[0].get("imageDigest", "") if containers else ""
                if not digest:
                    return set(), None
                digests.add(digest)
                created.append(task.get("createdAt"))
        return digests, None if None in created else min(created, default=None)
    except Exception as e:
        print(json.dumps({"action": "running_digest_failed", "service": service_name, "error_type": type(e).__name__}))
        return set(), None


def _latest_written_at(ns):
    """Return when the newest file VKG loads from ``latest/`` was written, or None when unknown."""
    try:
        pages = s3.get_paginator("list_objects_v2").paginate(
            Bucket=os.environ["ONTOLOGY_BUCKET"], Prefix=f"{_ONTOLOGY_PREFIX}{ns}/latest/", Delimiter="/"
        )
        return max(
            (
                obj["LastModified"]
                for page in pages
                for obj in page.get("Contents", [])
                # The entrypoint loads these by exact key and no other object.
                if obj["Key"].rsplit("/", 1)[-1] in _VKG_FILES
            ),
            default=None,
        )
    except Exception as e:
        print(json.dumps({"action": "latest_written_lookup_failed", "namespace": ns, "error_type": type(e).__name__}))
        return None


def _resolve_image_digest(image):
    """Return the digest an image URI points at now, or "" when it cannot be resolved.

    A URI pinned with ``@sha256:`` is its own digest. A tagged ECR URI is looked
    up with ``ecr:DescribeImages``, so a tag that was moved to a new build
    resolves to the new digest. Anything else (a non-ECR registry, no tag, an
    API error) is unknown.
    """
    pinned = _DIGEST_SUFFIX.search(image or "")
    if pinned:
        return pinned.group("digest")
    match = _ECR_IMAGE.match(image or "")
    if not match or not match.group("tag"):
        print(json.dumps({"action": "image_digest_unresolvable", "image": image, "reason": "not a tagged ECR image"}))
        return ""
    region = match.group("region")
    try:
        client = ecr if region == os.environ.get("AWS_REGION", region) else boto3.client("ecr", region_name=region)
        resp = client.describe_images(
            registryId=match.group("registry"),
            repositoryName=match.group("repo"),
            imageIds=[{"imageTag": match.group("tag")}],
        )
        details = resp.get("imageDetails") or []
        return details[0].get("imageDigest", "") if details else ""
    except Exception as e:
        print(json.dumps({"action": "image_digest_lookup_failed", "image": image, "error_type": type(e).__name__}))
        return ""


def _resolve_container_image():
    """Read latest VKG image URI from SSM (written by CDK on every deploy)."""
    param_name = os.environ.get("VKG_IMAGE_PARAM_NAME", "")
    if not param_name:
        print(json.dumps({"action": "image_resolve_failed", "reason": "VKG_IMAGE_PARAM_NAME not set"}))
        return ""
    try:
        resp = ssm.get_parameter(Name=param_name)
        image = resp["Parameter"]["Value"]
        print(json.dumps({"action": "image_resolved", "image": image, "source": "ssm"}))
        return image
    except Exception as e:
        print(json.dumps({"action": "image_resolve_failed", "reason": str(e)}))
        return ""


def _vkg_task_role_name(prefix, ns):
    """Deterministic per-namespace VKG task role name.

    ``<prefix>-vkg-task-<ns>`` where ``ns`` is a 36-character UUID and
    ``-vkg-task-`` is 10 characters, so the fixed part is 46 characters. The name
    fits IAM's 64-character role-name limit only while ``prefix``
    (``<resource_prefix>-<env>``) is at most 18 characters. Nothing enforces that
    bound here: a longer prefix makes ``iam.create_role`` raise ``ValidationError``
    and every reload for that deployment fails. The deletion pipeline rebuilds the
    same name to delete the role (control-plane cleanup.py), so the two must agree.
    """
    return f"{prefix}-vkg-task-{ns}" if prefix else f"vkg-task-{ns}"


def _ensure_task_role(ns, prefix):
    """Create (idempotently) the namespace's VKG task role and return its ARN.

    The role trusts ``ecs-tasks.amazonaws.com`` and carries a single inline
    policy scoped to ``ontologies/<ns>/latest/*`` of the ontology bucket, so a
    task for namespace A can read only namespace A's artifacts. The permissions
    boundary (set from ``VKG_TASK_ROLE_BOUNDARY_ARN``, required by the Lambda's
    own iam:CreateRole grant) caps the role to read-only ontology access whatever
    the inline policy says. The inline policy is (re)written every call so an
    existing role left by an older revision is brought to the current document.
    """
    role_name = _vkg_task_role_name(prefix, ns)
    boundary_arn = os.environ.get("VKG_TASK_ROLE_BOUNDARY_ARN", "")
    bucket = os.environ.get("ONTOLOGY_BUCKET", "")
    assume_role_policy = json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "ecs-tasks.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                }
            ],
        }
    )
    try:
        resp = iam.create_role(
            RoleName=role_name,
            AssumeRolePolicyDocument=assume_role_policy,
            PermissionsBoundary=boundary_arn,
            Description=f"VKG task role for namespace {ns}; S3 read scoped to its ontology prefix.",
            Tags=[{"Key": "component", "Value": "vkg"}, {"Key": "namespace", "Value": ns}],
        )
        role_arn = resp["Role"]["Arn"]
        print(json.dumps({"action": "task_role_created", "namespace": ns, "role": role_name}))
    except iam.exceptions.EntityAlreadyExistsException:
        role_arn = iam.get_role(RoleName=role_name)["Role"]["Arn"]
        print(json.dumps({"action": "task_role_exists", "namespace": ns, "role": role_name}))

    # Scope reads to this namespace's current-version prefix only. The container
    # fetches exact keys under ontologies/<ns>/latest/ (packages/vkg/entrypoint.sh),
    # so ListBucket carries the same prefix condition rather than the whole bucket.
    object_prefix = f"ontologies/{ns}/latest/"
    inline_policy = json.dumps(
        {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Sid": "OntologyObjectRead",
                    "Effect": "Allow",
                    "Action": "s3:GetObject",
                    "Resource": f"arn:aws:s3:::{bucket}/{object_prefix}*",
                },
                {
                    "Sid": "OntologyBucketList",
                    "Effect": "Allow",
                    "Action": "s3:ListBucket",
                    "Resource": f"arn:aws:s3:::{bucket}",
                    "Condition": {"StringLike": {"s3:prefix": [f"{object_prefix}*"]}},
                },
            ],
        }
    )
    iam.put_role_policy(RoleName=role_name, PolicyName=_TASK_ROLE_INLINE_POLICY, PolicyDocument=inline_policy)
    return role_arn


def _register_task_definition(ns, prefix, container_image):
    """Register a new task def revision with the latest image for this namespace."""
    task_role_arn = _ensure_task_role(ns, prefix)
    execution_role_arn = os.environ.get("VKG_EXECUTION_ROLE_ARN", "")
    ontology_bucket = os.environ.get("ONTOLOGY_BUCKET", "")
    region = os.environ.get("AWS_REGION", "us-west-2")

    # Task sizing and heap are read from the environment (set on the reload Lambda by
    # VkgStack) so this path matches the CDK-provisioned service. Defaults below match the
    # CDK stack defaults.
    task_cpu = os.environ.get("VKG_TASK_CPU", "1024")
    task_memory = os.environ.get("VKG_TASK_MEMORY", "2048")
    # The Ontop launcher reads ONTOP_JAVA_ARGS (NOT JAVA_OPTS). When VKG_ONTOP_JAVA_ARGS is
    # not set, derive the heap from task memory (max heap ~= 75%, initial ~= 25%).
    ontop_java_args = os.environ.get("VKG_ONTOP_JAVA_ARGS", "").strip()
    if not ontop_java_args:
        try:
            mem_mib = int(task_memory)
        except (TypeError, ValueError):
            mem_mib = 2048
        xmx = max(512, mem_mib * 3 // 4)
        xms = max(256, mem_mib // 4)
        ontop_java_args = f"-Xmx{xmx}m -Xms{xms}m"
    # Bind Ontop to loopback whatever the env says (VkgStack already appends it):
    # only translate-server calls Ontop. Appended last, it supersedes any other
    # -Dserver.address, since Java keeps the last -D for a property.
    if ontop_java_args.split()[-1:] != [_ONTOP_LOOPBACK_ARG]:
        ontop_java_args = f"{ontop_java_args} {_ONTOP_LOOPBACK_ARG}"

    family = f"{prefix}-vkg-{ns}" if prefix else f"vkg-{ns}"
    log_group = f"/ecs/{family}"
    with contextlib.suppress(logs.exceptions.ResourceAlreadyExistsException):
        logs.create_log_group(logGroupName=log_group)
    logs.put_retention_policy(logGroupName=log_group, retentionInDays=_LOG_RETENTION_DAYS)
    # The unprefixed group of a revision registered before the prefix gets no new
    # writes once this revision runs; retention lets its history expire. Best-effort.
    legacy_group = f"/ecs/vkg-{ns}"
    try:
        logs.put_retention_policy(logGroupName=legacy_group, retentionInDays=_LOG_RETENTION_DAYS)
    except logs.exceptions.ResourceNotFoundException:
        pass
    except Exception as e:
        print(
            json.dumps(
                {"action": "legacy_log_retention_failed", "namespace": ns, "log_group": legacy_group, "error": str(e)}
            )
        )
    td_resp = ecs.register_task_definition(
        family=family,
        taskRoleArn=task_role_arn,
        executionRoleArn=execution_role_arn,
        networkMode="awsvpc",
        requiresCompatibilities=["FARGATE"],
        cpu=task_cpu,
        memory=task_memory,
        runtimePlatform={"cpuArchitecture": "ARM64", "operatingSystemFamily": "LINUX"},
        containerDefinitions=[
            {
                "name": "ontop",
                "image": container_image,
                "essential": True,
                "environment": [
                    {"name": "ONTOLOGY_BUCKET", "value": ontology_bucket},
                    {"name": "ONTOLOGY_PREFIX", "value": _ONTOLOGY_PREFIX},
                    {"name": "NAMESPACE", "value": ns},
                    {"name": "NAMESPACE_ID", "value": ns},
                    {"name": "ENDPOINT_PORT", "value": "8080"},
                    {"name": "ONTOP_JAVA_ARGS", "value": ontop_java_args},
                ],
                "portMappings": [{"containerPort": 8080, "protocol": "tcp"}],
                "healthCheck": {
                    "command": ["CMD-SHELL", "curl -sf http://localhost:8080/health || exit 1"],
                    "interval": 30,
                    "timeout": 10,
                    "retries": 5,
                    "startPeriod": 180,
                },
                "logConfiguration": {
                    "logDriver": "awslogs",
                    "options": {
                        "awslogs-group": log_group,
                        "awslogs-region": region,
                        "awslogs-stream-prefix": "vkg",
                        # Recreates the group if it was deleted: an unchanged image
                        # reuses this revision without calling create_log_group.
                        "awslogs-create-group": "true",
                    },
                },
            }
        ],
    )
    task_def_arn = td_resp["taskDefinition"]["taskDefinitionArn"]
    print(json.dumps({"action": "task_def_registered", "namespace": ns, "task_def_arn": task_def_arn}))
    return task_def_arn


def _provision_and_deploy(ns, service_name, cluster, prefix, version, container_image=None, context=None):
    """Create Cloud Map entry and launch ECS service for a new namespace."""
    cloud_map_ns_id = os.environ.get("CLOUD_MAP_NAMESPACE_ID", "")
    ontology_bucket = os.environ.get("ONTOLOGY_BUCKET", "")
    subnet_ids = [s for s in os.environ.get("PRIVATE_SUBNET_IDS", "").split(",") if s]
    sg_id = os.environ.get("ECS_SECURITY_GROUP_ID", "")

    if not all([cloud_map_ns_id, ontology_bucket, subnet_ids]):
        print(json.dumps({"action": "provision_skipped", "namespace": ns, "reason": "missing env vars"}))
        return {"status": "skipped", "reason": "provision env vars not configured"}

    if not container_image:
        container_image = _resolve_container_image()
    if not container_image:
        print(json.dumps({"action": "provision_failed", "namespace": ns, "reason": "cannot resolve container image"}))
        _emit_metric("ReloadFailed", ns)
        return {"status": "failed", "reason": "cannot resolve container image"}

    registry_arn = _ensure_cloud_map(ns, cloud_map_ns_id)
    try:
        task_def_arn = _register_task_definition(ns, prefix, container_image)
    except Exception as e:
        # The Cloud Map entry was just created (line above); without a task def
        # the service can never be created, leaving it orphaned. Log with the
        # dangling registry so an operator can reconcile, then fail the reload.
        print(
            json.dumps(
                {
                    "action": "register_task_definition_failed",
                    "namespace": ns,
                    "registry_arn": registry_arn,
                    "error": str(e),
                }
            )
        )
        _emit_metric("ReloadFailed", ns)
        return {"status": "failed", "reason": f"register_task_definition failed: {e}"}

    try:
        ecs.create_service(
            cluster=cluster,
            serviceName=service_name,
            taskDefinition=task_def_arn,
            desiredCount=1,
            launchType="FARGATE",
            networkConfiguration={
                "awsvpcConfiguration": {
                    "subnets": subnet_ids,
                    "securityGroups": [sg_id] if sg_id else [],
                    "assignPublicIp": "DISABLED",
                }
            },
            serviceRegistries=[{"registryArn": registry_arn}],
            deploymentConfiguration={
                "minimumHealthyPercent": 100,
                "maximumPercent": 200,
                "deploymentCircuitBreaker": {"enable": True, "rollback": True},
            },
        )
        print(json.dumps({"action": "service_created", "namespace": ns, "service": service_name}))
        _configure_auto_scaling(cluster, service_name, ns)
        _emit_metric("ReloadTriggered", ns)
        # A revision left by a failed earlier attempt is older, so this removes it too.
        _deregister_older_revisions([task_def_arn], context)
        return {"status": "provisioned", "namespace": ns, "service": service_name}
    except ecs.exceptions.InvalidParameterException as e:
        if "already exists" in str(e).lower() or "not idempotent" in str(e).lower():
            resp = ecs.update_service(
                cluster=cluster,
                service=service_name,
                taskDefinition=task_def_arn,
                forceNewDeployment=True,
                deploymentConfiguration=_DEPLOY_CONFIG,
            )
            _configure_auto_scaling(cluster, service_name, ns)
            print(json.dumps({"action": "reload_triggered", "namespace": ns, "service": service_name}))
            _emit_metric("ReloadTriggered", ns)
            # The winner's revision stays while its deployment is listed.
            _deregister_older_revisions([task_def_arn, *_deployment_task_defs(resp.get("service") or {})], context)
            return {"status": "reload_triggered", "namespace": ns}
        raise


def _scaling_ids(cluster, service_name):
    """Return the (resource id, policy name) of a per-namespace VKG service's scaling."""
    return f"service/{cluster.split('/')[-1]}/{service_name}", f"{service_name}-cpu-scaling"


def _configure_auto_scaling(cluster, service_name, ns, min_capacity=1):
    """Register auto-scaling for a per-namespace VKG service (min=min_capacity, max=3, CPU 70%).

    ``min_capacity`` is 0 only for a service scaled to zero. The CPU target-tracking
    policy cannot scale out from zero tasks (no CPUUtilization datapoints), so the
    service stays at zero until a deploy restores it.

    Returns whether both calls succeeded. Never raises. A failure is published as
    ``AutoScalingFailed`` instead of failing the reload.
    """
    resource_id, policy_name = _scaling_ids(cluster, service_name)
    try:
        _register_scalable_target(resource_id, service_name, min_capacity)
        _put_scaling_policy(resource_id, policy_name)
        print(json.dumps({"action": "autoscaling_configured", "service": service_name, "min_capacity": min_capacity}))
        return True
    except Exception as e:
        _autoscaling_failed(service_name, ns, e)
        return False


def _ensure_auto_scaling(cluster, service_name, ns):
    """Add a missing scalable target or CPU policy to an existing service.

    This repairs services that were provisioned while the auto-scaling setup failed.
    An existing target keeps its capacity, so operator changes stay. Never raises.
    """
    resource_id, policy_name = _scaling_ids(cluster, service_name)
    try:
        targets = autoscaling.describe_scalable_targets(
            ServiceNamespace="ecs",
            ResourceIds=[resource_id],
            ScalableDimension="ecs:service:DesiredCount",
        ).get("ScalableTargets")
        if not targets:
            _configure_auto_scaling(cluster, service_name, ns)
            return
        policies = autoscaling.describe_scaling_policies(
            ServiceNamespace="ecs",
            ResourceId=resource_id,
            ScalableDimension="ecs:service:DesiredCount",
            PolicyNames=[policy_name],
        ).get("ScalingPolicies")
        if policies:
            return
        _put_scaling_policy(resource_id, policy_name)
        print(json.dumps({"action": "autoscaling_configured", "service": service_name}))
    except Exception as e:
        _autoscaling_failed(service_name, ns, e)


def _register_scalable_target(resource_id, service_name, min_capacity=1):
    global _slr_retries_spent
    delays = () if _slr_retries_spent else _SLR_RETRY_DELAYS
    for delay in (*delays, None):
        try:
            autoscaling.register_scalable_target(
                ServiceNamespace="ecs",
                ResourceId=resource_id,
                ScalableDimension="ecs:service:DesiredCount",
                MinCapacity=min_capacity,
                MaxCapacity=3,
            )
            return
        except Exception as e:
            if _SLR_NOT_READY not in str(e):
                raise
            if delay is None:
                _slr_retries_spent = True
                raise
            print(json.dumps({"action": "autoscaling_retry", "service": service_name, "delay_s": delay}))
            time.sleep(delay)


def _put_scaling_policy(resource_id, policy_name):
    autoscaling.put_scaling_policy(
        PolicyName=policy_name,
        ServiceNamespace="ecs",
        ResourceId=resource_id,
        ScalableDimension="ecs:service:DesiredCount",
        PolicyType="TargetTrackingScaling",
        TargetTrackingScalingPolicyConfiguration={
            "TargetValue": 70.0,
            "PredefinedMetricSpecification": {"PredefinedMetricType": "ECSServiceAverageCPUUtilization"},
            "ScaleInCooldown": 300,
            "ScaleOutCooldown": 60,
        },
    )


def _autoscaling_failed(service_name, ns, error):
    # Non-fatal, but an IAM gap here leaves the service unscaled; the stack alarms on AutoScalingFailed.
    error_code = error.response.get("Error", {}).get("Code") if isinstance(error, ClientError) else None
    print(
        json.dumps(
            {
                "action": "autoscaling_failed",
                "level": "WARNING",
                "service": service_name,
                "error_type": type(error).__name__,
                "error_code": error_code,
                "error": str(error),
            }
        )
    )
    _emit_metric("AutoScalingFailed", ns)


def _ensure_cloud_map(ns, cloud_map_ns_id):
    """Create or look up Cloud Map service entry. Returns registry ARN."""
    try:
        resp = sd.create_service(
            Name=f"vkg-{ns}",
            NamespaceId=cloud_map_ns_id,
            DnsConfig={"DnsRecords": [{"Type": "A", "TTL": 10}], "RoutingPolicy": "MULTIVALUE"},
            HealthCheckCustomConfig={"FailureThreshold": 1},
        )
        return resp["Service"]["Arn"]
    except sd.exceptions.ServiceAlreadyExists:
        pass
    paginator = sd.get_paginator("list_services")
    for page in paginator.paginate(Filters=[{"Name": "NAMESPACE_ID", "Values": [cloud_map_ns_id], "Condition": "EQ"}]):
        for svc in page.get("Services", []):
            if svc["Name"] == f"vkg-{ns}":
                return svc["Arn"]
    raise RuntimeError(f"Cloud Map service vkg-{ns} not found after create reported it exists")
