# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for VKG reload Lambda handler."""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lambda" / "vkg-reload"))

ENV = {
    "CLUSTER_ARN": "arn:aws:ecs:us-west-2:111:cluster/vkg",
    "RESOURCE_PREFIX": "coa-dev",
    "CLOUD_MAP_NAMESPACE_ID": "ns-abc123",
    "VKG_EXECUTION_ROLE_ARN": "arn:aws:iam::111:role/exec",
    "VKG_TASK_ROLE_BOUNDARY_ARN": "arn:aws:iam::111:policy/coa-dev-vkg-task-boundary",
    "ONTOLOGY_BUCKET": "ontology-bucket",
    "PRIVATE_SUBNET_IDS": "subnet-a,subnet-b",
    "ECS_SECURITY_GROUP_ID": "sg-123",
    "AWS_REGION": "us-west-2",
    "VKG_IMAGE_PARAM_NAME": "/coa/vkg/container-image",
    # Set by the Lambda runtime; the sweep invokes this function by it.
    "AWS_LAMBDA_FUNCTION_NAME": "coa-dev-vkg-reload",
}


def _make_event(namespace="test-ns", version="v1"):
    return {"detail": {"namespace": namespace, "version": version}}


# Depth-1 files in ``latest/`` after a deploy, and what ``clear_latest`` leaves behind.
SERVABLE_LATEST = ("ontology.ttl", "mappings.r2rml", "schema.sql", "examples.json")
EMPTIED_LATEST = ("examples.json",)
# When the files in ``latest/`` were written, and when running tasks were created:
# after them, as once a deploy's reload has run, unless a test says otherwise.
LATEST_WRITTEN = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
TASKS_CREATED = LATEST_WRITTEN + timedelta(minutes=5)


def _answer_latest(mock_s3, by_namespace=None, default=SERVABLE_LATEST):
    """Make the S3 listing of ``ontologies/{ns}/latest/`` return ``by_namespace[ns]`` (else ``default``)."""
    by_namespace = by_namespace or {}

    def paginate(Bucket, Prefix, Delimiter):
        ns = Prefix.split("/")[1]
        names = by_namespace.get(ns, default)
        return [{"Contents": [{"Key": Prefix + name, "LastModified": LATEST_WRITTEN} for name in names]}]

    mock_s3.get_paginator.return_value.paginate.side_effect = paginate


def _service(desired, status="ACTIVE"):
    return {"services": [{"status": status, "desiredCount": desired, "taskDefinition": "arn:td:current"}]}


class _StatefulVkg:
    """S3 + ECS fakes with state: ``describe_services`` reflects the last ``update_service``.

    ``before_update`` hooks run one per ``update_service`` call, before that call lands,
    to model another writer (a deploy, a delete, or a whole concurrent invocation)
    finishing in between.
    """

    def __init__(self, mock_ecs, mock_s3, latest, desired, before_update=()):
        self.latest, self.desired = latest, desired
        self.before_update = list(before_update)
        mock_ecs.describe_services.side_effect = lambda cluster, services: _service(self.desired)
        mock_ecs.update_service.side_effect = self._update_service
        mock_s3.get_paginator.return_value.paginate.side_effect = self._list_latest

    def _list_latest(self, Bucket, Prefix, Delimiter):
        return [{"Contents": [{"Key": Prefix + name} for name in self.latest]}]

    def _update_service(self, **kwargs):
        if self.before_update:
            self.before_update.pop(0)(self)
        if "desiredCount" in kwargs:
            self.desired = kwargs["desiredCount"]
        return {"service": {"deployments": [{"id": "d"}]}}


def _lands(latest):
    """A ``before_update`` hook: another writer replaces ``latest/`` meanwhile."""
    return lambda vkg: setattr(vkg, "latest", latest)


def _vkg_service_pages(*pages):
    """A ListServices paginator with one page of service ARNs per tuple of service names."""
    paginator = MagicMock()
    paginator.paginate.return_value = [
        {"serviceArns": [f"arn:aws:ecs:us-west-2:111:service/vkg/{name}" for name in page]} for page in pages
    ]
    return paginator


def _dispatched(index):
    """``[(FunctionName, InvocationType, payload)]`` of every Invoke the handler made."""
    return [
        (c.kwargs["FunctionName"], c.kwargs["InvocationType"], json.loads(c.kwargs["Payload"]))
        for c in index.lambda_client.invoke.call_args_list
    ]


def _run_sweep(index, event):
    """Run a sweep, then every invocation it dispatched, as Lambda would.

    Returns the sweep's own result and ``{namespace: status}`` of the dispatched runs.
    """
    sweep = index.handler(event, None)
    runs = {payload["sweep_namespace"]: index.handler(payload, None)["status"] for _, _, payload in _dispatched(index)}
    return sweep, runs


def _reload_failed_for(index):
    """Namespaces that got a dimensioned ReloadFailed, in emit order."""
    return [
        entry["Dimensions"][0]["Value"]
        for c in index.cloudwatch.put_metric_data.call_args_list
        for entry in c.kwargs["MetricData"]
        if entry["MetricName"] == "ReloadFailed" and entry.get("Dimensions")
    ]


def _scaling_trace(calls):
    """``[(call name, MinCapacity or desiredCount)]`` in call order."""
    return [(name, kw.get("MinCapacity", kw.get("desiredCount"))) for name, _, kw in calls.mock_calls]


@pytest.fixture(autouse=True)
def mock_s3(_mock_metric_and_autoscaling_clients, monkeypatch):
    """The S3 client the handler gets on ``importlib.reload(index)``.

    ``latest/`` holds a loadable ontology + mappings unless a test says otherwise,
    which is the state every plain reload test assumes. Depends on the conftest
    fixture so this wraps its boto3 patch rather than being replaced by it.
    """
    s3 = MagicMock()
    _answer_latest(s3)
    real_client = boto3.client
    monkeypatch.setattr(boto3, "client", lambda name, *a, **kw: s3 if name == "s3" else real_client(name, *a, **kw))
    return s3


class TestHandler:
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_reload_with_new_image_registers_task_def(self, mock_ssm, mock_sd, mock_ecs):
        """When SSM image differs from current, register new task def before deploying."""
        mock_ssm.get_parameter.return_value = {
            "Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-NEW"}
        }
        mock_ecs.describe_services.return_value = {
            "services": [{"status": "ACTIVE", "desiredCount": 2, "taskDefinition": "arn:td:old"}]
        }
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-OLD"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:ns-rev2"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-1"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "reload_triggered"
        mock_ecs.register_task_definition.assert_called_once()
        # A running service keeps its auto-scaled count: no desiredCount override.
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-test-ns",
            taskDefinition="arn:td:ns-rev2",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
        )

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_reload_same_image_skips_task_def_registration(self, mock_ssm, mock_sd, mock_ecs):
        """When SSM image matches current, just forceNewDeployment without new task def."""
        same_image = "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-same"
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": same_image}}
        mock_ecs.describe_services.return_value = {
            "services": [{"status": "ACTIVE", "desiredCount": 1, "taskDefinition": "arn:td:current"}]
        }
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": same_image}]}
        }
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-1"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "reload_triggered"
        mock_ecs.register_task_definition.assert_not_called()
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-test-ns",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
        )

    @pytest.mark.parametrize(
        ("names", "servable"),
        [
            pytest.param(SERVABLE_LATEST, True, id="deployed"),
            pytest.param(("ontology.ttl", "mappings.obda"), True, id="obda"),
            pytest.param(("ontology.ttl", "schema.sql"), False, id="no-mappings"),
            pytest.param(("mappings.r2rml", "schema.sql"), False, id="no-ontology"),
            pytest.param(("ontology.owl", "mappings.r2rml"), False, id="owl-ontology"),
            pytest.param(("ontology.ttl", "old.r2rml", "old.obda"), False, id="other-mapping-names"),
            pytest.param(("constraints_shacl.ttl", "rules_shacl.ttl", "mappings.r2rml"), False, id="shacl-only"),
            pytest.param(EMPTIED_LATEST, False, id="cleared"),
            pytest.param((), False, id="empty"),
        ],
    )
    @patch.dict(os.environ, ENV)
    def test_latest_servable_mirrors_the_vkg_entrypoint(self, mock_s3, names, servable):
        """Servable means what entrypoint.sh fetches by exact key: ontology.ttl AND
        mappings.r2rml (or mappings.obda). A non-empty prefix is not enough: clear_latest
        keeps examples.json, and the SHACL artifacts are .ttl files but not the ontology."""
        import importlib

        import index

        importlib.reload(index)
        _answer_latest(mock_s3, default=names)

        assert index._latest_servable("test-ns") is servable
        mock_s3.get_paginator.assert_called_once_with("list_objects_v2")
        mock_s3.get_paginator.return_value.paginate.assert_called_once_with(
            Bucket=ENV["ONTOLOGY_BUCKET"], Prefix="ontologies/test-ns/latest/", Delimiter="/"
        )

    @pytest.mark.parametrize(
        ("describe_response", "reason"),
        [
            pytest.param({"services": [], "failures": [{"reason": "MISSING"}]}, "nothing to serve", id="missing"),
            pytest.param(_service(0, status="INACTIVE"), "nothing to serve", id="inactive"),
            pytest.param(_service(0, status="DRAINING"), "nothing to serve", id="draining"),
            pytest.param(_service(0), "already scaled to zero", id="active-at-zero"),
        ],
    )
    @pytest.mark.parametrize("version", [None, "v3"], ids=["null-event", "real-event"])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_unservable_latest_never_provisions_or_restores(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3, version, describe_response, reason
    ):
        """With no loadable files in latest/ (domain ontology deleted) there is nothing
        to serve, whatever the event's version: a missing, inactive or draining service
        is never provisioned (that would orphan it, e.g. racing a namespace delete), and
        a service already at zero stays there."""
        _answer_latest(mock_s3, default=EMPTIED_LATEST)
        mock_ecs.describe_services.return_value = describe_response

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        result = index.handler(_make_event(version=version), None)

        assert result == {"status": "skipped", "namespace": "test-ns", "reason": reason}
        mock_ecs.update_service.assert_not_called()
        mock_ecs.create_service.assert_not_called()
        mock_ecs.register_task_definition.assert_not_called()
        mock_sd.create_service.assert_not_called()
        mock_autoscaling.register_scalable_target.assert_not_called()
        mock_autoscaling.put_scaling_policy.assert_not_called()

    @pytest.mark.parametrize("version", [None, "v3"], ids=["null-event", "real-event"])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_unservable_latest_scales_running_service_to_zero(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3, version
    ):
        """A redeploy from the emptied latest/ would boot a task that fails /health and
        rolls back, leaving the old task serving the deleted ontology. Instead lower
        MinCapacity to 0 (so auto scaling cannot undo it), then scale to zero. A late
        or retried real event (deploy, then delete) must not undo that."""
        _answer_latest(mock_s3, default=EMPTIED_LATEST)
        mock_ecs.describe_services.return_value = _service(1)
        calls = MagicMock()
        calls.attach_mock(mock_autoscaling.register_scalable_target, "register_scalable_target")
        calls.attach_mock(mock_ecs.update_service, "update_service")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        result = index.handler(_make_event(version=version), None)

        assert result["status"] == "scaled_to_zero"
        assert [c[0] for c in calls.mock_calls] == ["register_scalable_target", "update_service"]
        target = mock_autoscaling.register_scalable_target.call_args.kwargs
        assert target["MinCapacity"] == 0
        assert target["MaxCapacity"] == 3  # same ceiling as provisioning
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"], service="coa-dev-vkg-test-ns", desiredCount=0
        )
        mock_ecs.register_task_definition.assert_not_called()
        mock_ecs.create_service.assert_not_called()
        mock_sd.create_service.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_scale_to_zero_proceeds_when_min_capacity_update_fails(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3
    ):
        """Auto-scaling errors are logged, not raised: with no tasks there is no CPU
        metric, so nothing scales the service back out even at the old MinCapacity."""
        _answer_latest(mock_s3, default=EMPTIED_LATEST)
        mock_ecs.describe_services.return_value = _service(1)
        mock_autoscaling.register_scalable_target.side_effect = RuntimeError("autoscaling API error")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        result = index.handler(_make_event(version=None), None)

        assert result["status"] == "scaled_to_zero"
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"], service="coa-dev-vkg-test-ns", desiredCount=0
        )

    @pytest.mark.parametrize("current_image", ["img:same", "img:old"], ids=["image-unchanged", "image-updated"])
    @pytest.mark.parametrize("desired", [1, 0], ids=["running", "at-zero"])
    @pytest.mark.parametrize("version", [None, "v2"], ids=["null-event", "real-event"])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_servable_latest_reloads_and_restores_a_zero_count_service(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3, version, desired, current_image
    ):
        """With loadable files in latest/ the service is reloaded, whatever the event's
        version (a retried null event after the next deploy must not scale it down). A
        service at zero comes back to one task, MinCapacity 1 first; a running one keeps
        its auto-scaled count."""
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_services.return_value = _service(desired)
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": current_image}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:rev2"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d1"}]}}
        calls = MagicMock()
        calls.attach_mock(mock_autoscaling.register_scalable_target, "register_scalable_target")
        calls.attach_mock(mock_ecs.update_service, "update_service")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        result = index.handler(_make_event(version=version), None)

        assert result["status"] == "reload_triggered"
        restored = desired == 0
        expected_calls = ["register_scalable_target", "update_service"] if restored else ["update_service"]
        assert [c[0] for c in calls.mock_calls] == expected_calls
        if restored:
            target = mock_autoscaling.register_scalable_target.call_args.kwargs
            assert (target["MinCapacity"], target["MaxCapacity"]) == (1, 3)
        update = mock_ecs.update_service.call_args.kwargs
        assert update.get("desiredCount") == (1 if restored else None)
        assert update["forceNewDeployment"] is True
        assert update["deploymentConfiguration"] == index._DEPLOY_CONFIG
        assert ("taskDefinition" in update) is (current_image != "img:same")

    @pytest.mark.parametrize(
        ("start", "landing", "trace", "final_desired"),
        [
            pytest.param(
                SERVABLE_LATEST,
                EMPTIED_LATEST,
                [("update_service", None), ("register_scalable_target", 0), ("update_service", 0)],
                0,
                id="deleted-mid-reload",
            ),
            pytest.param(
                EMPTIED_LATEST,
                SERVABLE_LATEST,
                [
                    ("register_scalable_target", 0),
                    ("update_service", 0),
                    ("register_scalable_target", 1),
                    ("update_service", 1),
                ],
                1,
                id="deployed-mid-scale-down",
            ),
        ],
    )
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_latest_changed_while_acting_is_followed(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3, start, landing, trace, final_desired
    ):
        """A deploy or delete can land while this invocation acts (events are async and
        run concurrently). latest/ is read again after every action until it matches the
        last one, so the invocation that writes last also reads last."""
        vkg = _StatefulVkg(mock_ecs, mock_s3, latest=start, desired=1, before_update=[_lands(landing)])
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:same"}]}
        }
        calls = MagicMock()
        calls.attach_mock(mock_autoscaling.register_scalable_target, "register_scalable_target")
        calls.attach_mock(mock_ecs.update_service, "update_service")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        result = index.handler(_make_event(version="v3"), None)

        assert result["status"] == ("scaled_to_zero" if final_desired == 0 else "reload_triggered")
        # MinCapacity always moves before desiredCount: 0 then 0 down, 1 then 1 up.
        assert _scaling_trace(calls) == trace
        assert vkg.desired == final_desired
        assert mock_s3.get_paginator.return_value.paginate.call_count == 3  # one read per action, plus the first

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_last_writer_reads_latest_after_a_concurrent_delete(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3
    ):
        """X scales down, a deploy lands, and X flips to restoring the service. While X's
        restore is in flight a delete lands and its null event Y runs end to end (already
        at zero: nothing to do). X's desiredCount=1 then lands last, so X must read
        latest/ again after that write and scale back down."""

        def delete_lands_and_y_runs(vkg):
            vkg.latest = EMPTIED_LATEST
            assert index.handler(_make_event(version=None), None)["reason"] == "already scaled to zero"

        vkg = _StatefulVkg(
            mock_ecs,
            mock_s3,
            latest=EMPTIED_LATEST,
            desired=1,
            before_update=[_lands(SERVABLE_LATEST), delete_lands_and_y_runs],
        )
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:same"}]}
        }

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        result = index.handler(_make_event(version="v3"), None)

        assert result["status"] == "scaled_to_zero"
        assert vkg.desired == 0
        assert [c.kwargs.get("desiredCount") for c in mock_ecs.update_service.call_args_list] == [0, 1, 0]

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_latest_that_keeps_changing_fails_for_a_later_retry(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3
    ):
        """The re-read loop is bounded: still flapping after the last round, the reload
        fails with ReloadFailed so the async retry reads latest/ again later."""
        _StatefulVkg(
            mock_ecs,
            mock_s3,
            latest=SERVABLE_LATEST,
            desired=1,
            before_update=[_lands(EMPTIED_LATEST), _lands(SERVABLE_LATEST)] * 2,
        )
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:same"}]}
        }

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        with pytest.raises(RuntimeError, match="kept changing"):
            index.handler(_make_event(version="v3"), None)

        assert mock_ecs.update_service.call_count == index._MAX_RECONCILE_ROUNDS == 4
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_real_event_on_inactive_zero_count_service_provisions_without_restoring_it(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3
    ):
        """An INACTIVE service (deleted) also reports desiredCount 0, but it is not a
        scaled-to-zero service: no scalable target is registered against it. The deploy
        provisions a fresh service, which configures auto scaling itself."""
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_services.return_value = _service(0, status="INACTIVE")
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:same"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:new"}}
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        result = index.handler(_make_event(version="v2"), None)

        assert result["status"] == "provisioned"
        mock_ecs.update_service.assert_not_called()
        mock_ecs.create_service.assert_called_once()
        mock_autoscaling.register_scalable_target.assert_called_once()  # by provisioning only
        assert mock_autoscaling.register_scalable_target.call_args.kwargs["MinCapacity"] == 1

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_describe_services_failure_fails_the_reload(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3):
        """Without the desired count a zero-count service would be force-deployed and
        stay at zero, so a DescribeServices error fails (and retries) the reload."""
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_services.side_effect = RuntimeError("ThrottlingException")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        with pytest.raises(RuntimeError, match="ThrottlingException"):
            index.handler(_make_event(version="v2"), None)

        mock_ecs.update_service.assert_not_called()
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_s3_listing_failure_fails_without_acting(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3):
        """If latest/ cannot be listed, neither reload nor scale down: emit ReloadFailed
        and raise so the event is retried."""
        mock_s3.get_paginator.return_value.paginate.side_effect = RuntimeError("AccessDenied")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        with pytest.raises(RuntimeError, match="AccessDenied"):
            index.handler(_make_event(version="v2"), None)

        mock_ecs.describe_services.assert_not_called()
        mock_ecs.update_service.assert_not_called()
        mock_autoscaling.register_scalable_target.assert_not_called()
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_reload_uses_latest_image_from_ssm(self, mock_ssm, mock_sd, mock_ecs):
        """The reload path must read image from SSM, not from a running service."""
        mock_ssm.get_parameter.return_value = {
            "Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-new123"}
        }
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:old"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-old"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:rev3"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-2"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        index.handler(_make_event(), None)

        mock_ssm.get_parameter.assert_called_with(Name="/coa/vkg/container-image")
        td_call = mock_ecs.register_task_definition.call_args
        container_defs = td_call[1]["containerDefinitions"]
        assert container_defs[0]["image"] == "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-new123"

    @pytest.mark.parametrize("version", ["v1", None], ids=["real-event", "null-event"])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_provision_when_service_not_found(self, mock_ssm, mock_sd, mock_ecs, version):
        """A missing service is provisioned while latest/ is servable, even for a null event."""
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {
            "Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-abc"}
        }
        mock_ecs.describe_services.return_value = {"services": []}
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:new"}}
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(version=version), None)
        assert result["status"] == "provisioned"
        mock_ecs.create_service.assert_called_once()
        assert mock_ecs.create_service.call_args[1]["serviceName"] == "coa-dev-vkg-test-ns"

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_invalid_namespace_rejected(self, mock_ssm, mock_sd, mock_ecs):
        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(namespace="../evil"), None)
        assert result["status"] == "skipped"
        assert "invalid" in result["reason"]
        mock_ecs.update_service.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_missing_namespace_rejected(self, mock_ssm, mock_sd, mock_ecs):
        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler({"detail": {"version": "v1"}}, None)
        assert result["status"] == "skipped"

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_race_condition_handles_not_idempotent(self, mock_ssm, mock_sd, mock_ecs):
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:latest"}}
        # No service yet: straight to provisioning, whose create loses the race.
        mock_ecs.describe_services.return_value = {"services": []}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-2"}]}}
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:new"}}
        mock_ecs.create_service.side_effect = mock_ecs.exceptions.InvalidParameterException(
            "Creation of service was not idempotent."
        )
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "reload_triggered"

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_service_not_active_triggers_provision(self, mock_ssm, mock_sd, mock_ecs):
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:latest"}}
        mock_ecs.describe_services.return_value = {"services": []}
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotActiveException("not active")
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:new"}}
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "provisioned"

    @patch.dict(os.environ, {**ENV, "CLOUD_MAP_NAMESPACE_ID": "", "PRIVATE_SUBNET_IDS": ""})
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_provision_skipped_when_env_vars_missing(self, mock_ssm, mock_sd, mock_ecs):
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:latest"}}
        mock_ecs.describe_services.return_value = {"services": []}
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:new"}}
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "skipped"
        assert "env vars" in result["reason"]

    @patch.dict(os.environ, {**ENV, "VKG_IMAGE_PARAM_NAME": ""})
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_reload_fails_when_ssm_param_not_configured(self, mock_ssm, mock_sd, mock_ecs):
        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "failed"
        assert "container image" in result["reason"]

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_provision_configures_auto_scaling(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        """New namespace provision must configure auto-scaling (min=1, max=3, CPU 70%)."""
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:latest"}}
        mock_ecs.describe_services.return_value = {"services": []}
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:new"}}
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        result = index.handler(_make_event(), None)
        assert result["status"] == "provisioned"
        mock_autoscaling.register_scalable_target.assert_called_once()
        target_call = mock_autoscaling.register_scalable_target.call_args[1]
        assert target_call["MinCapacity"] == 1
        assert target_call["MaxCapacity"] == 3
        mock_autoscaling.put_scaling_policy.assert_called_once()
        policy_call = mock_autoscaling.put_scaling_policy.call_args[1]
        assert policy_call["TargetTrackingScalingPolicyConfiguration"]["TargetValue"] == 70.0

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_provision_succeeds_even_if_autoscaling_fails(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        """Auto-scaling failure must not prevent service provisioning."""
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:latest"}}
        mock_ecs.describe_services.return_value = {"services": []}
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:new"}}
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})
        mock_autoscaling.register_scalable_target.side_effect = Exception("autoscaling API error")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        result = index.handler(_make_event(), None)
        assert result["status"] == "provisioned"

    def test_scaling_policy_access_denied_logged_as_warning_with_error_code(self, capsys):
        """A denied PutScalingPolicy must surface as a WARNING carrying the AWS error code."""
        import index
        from botocore.exceptions import ClientError

        mock_autoscaling = MagicMock()
        mock_autoscaling.put_scaling_policy.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "not authorized"}},
            "PutScalingPolicy",
        )
        with patch.object(index, "autoscaling", mock_autoscaling):
            index._configure_auto_scaling("arn:aws:ecs:us-west-2:111:cluster/vkg", "coa-dev-vkg-test-ns", "test-ns")

        log = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert log["action"] == "autoscaling_failed"
        assert log["level"] == "WARNING"
        assert log["error_code"] == "AccessDeniedException"
        assert "PutScalingPolicy" in log["error"]

    def test_autoscaling_failure_logging_never_raises(self, capsys):
        """An exception whose ``response`` is not a botocore dict must still be swallowed."""
        import index

        class _OddError(Exception):
            response = object()

        mock_autoscaling = MagicMock()
        mock_autoscaling.put_scaling_policy.side_effect = _OddError("boom")
        with patch.object(index, "autoscaling", mock_autoscaling):
            index._configure_auto_scaling("arn:aws:ecs:us-west-2:111:cluster/vkg", "coa-dev-vkg-test-ns", "test-ns")

        log = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert log["action"] == "autoscaling_failed"
        assert log["error_code"] is None

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_reload_enables_deployment_circuit_breaker(self, mock_ssm, mock_sd, mock_ecs):
        """A reload deploys with the ECS circuit breaker + rollback so a load that
        never goes healthy rolls back instead of leaving the namespace broken."""
        same_image = "img:same"
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": same_image}}
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:current"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": same_image}]}
        }
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d1"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        index.handler(_make_event(), None)

        cfg = mock_ecs.update_service.call_args.kwargs["deploymentConfiguration"]
        assert cfg["deploymentCircuitBreaker"] == {"enable": True, "rollback": True}

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_successful_reload_emits_reload_triggered_metric(self, mock_ssm, mock_sd, mock_ecs):
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:current"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:same"}]}
        }
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d1"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        index.handler(_make_event(), None)

        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadTriggered" in metrics

    @patch.dict(os.environ, {**ENV, "VKG_IMAGE_PARAM_NAME": ""})
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_unresolvable_image_emits_reload_failed_metric(self, mock_ssm, mock_sd, mock_ecs):
        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "failed"
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    @pytest.mark.parametrize("latest", [SERVABLE_LATEST, EMPTIED_LATEST], ids=["reload", "scale-to-zero"])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_reload_exception_emits_reload_failed_and_reraises(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3, latest
    ):
        _answer_latest(mock_s3, default=latest)
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_services.return_value = {
            "services": [{"status": "ACTIVE", "desiredCount": 1, "taskDefinition": "arn:td:current"}]
        }
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:same"}]}
        }
        mock_ecs.update_service.side_effect = RuntimeError("ecs boom")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        with pytest.raises(RuntimeError, match="ecs boom"):
            index.handler(_make_event(), None)

        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_provision_success_emits_reload_triggered_metric(self, mock_ssm, mock_sd, mock_ecs):
        """A first-time provision (create_service) must emit ReloadTriggered, like the update path."""
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:latest"}}
        mock_ecs.describe_services.return_value = {"services": []}
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:new"}}
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "provisioned"
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadTriggered" in metrics

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_provision_unresolvable_image_emits_reload_failed_metric(self, mock_ssm, mock_sd, mock_ecs):
        """The provision path's unresolvable-image failure must emit ReloadFailed, like its reload-path twin."""
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": ""}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index._provision_and_deploy("test-ns", "coa-dev-vkg-test-ns", ENV["CLUSTER_ARN"], "coa-dev", "v1")
        assert result["status"] == "failed"
        assert "cannot resolve container image" in result["reason"]
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    def test_emit_metric_publishes_dimensioned_and_undimensioned_series(self):
        """Each metric is published twice in one call: once dimensioned by
        Namespace (drill-down) and once undimensioned (the cluster-wide roll-up
        the ReloadFailedAlarm evaluates — a metric alarm can't use SEARCH())."""
        import importlib

        import index

        importlib.reload(index)
        index.cloudwatch = MagicMock()

        index._emit_metric("ReloadFailed", "some-ns")

        index.cloudwatch.put_metric_data.assert_called_once()
        call = index.cloudwatch.put_metric_data.call_args
        assert call.kwargs["Namespace"] == "COA/VKG"
        entries = call.kwargs["MetricData"]
        assert len(entries) == 2
        assert all(e["MetricName"] == "ReloadFailed" for e in entries)
        dimensioned = [e for e in entries if e.get("Dimensions")]
        undimensioned = [e for e in entries if not e.get("Dimensions")]
        assert len(dimensioned) == 1
        assert dimensioned[0]["Dimensions"] == [{"Name": "Namespace", "Value": "some-ns"}]
        # The alarm reads this undimensioned roll-up; it must exist.
        assert len(undimensioned) == 1


class TestEventFromAnotherDeployment:
    """The default event bus is shared, so an event naming another deployment's bucket is skipped."""

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_event_for_another_deployments_bucket_provisions_nothing(self, mock_ssm, mock_sd, mock_ecs):
        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        event = {"detail": {"namespace": "test-ns", "version": "v1", "s3Bucket": "other-deployment-bucket"}}
        result = index.handler(event, None)

        assert result == {"status": "skipped", "reason": "event from another deployment"}
        mock_ecs.describe_services.assert_not_called()
        mock_ecs.register_task_definition.assert_not_called()
        mock_ecs.create_service.assert_not_called()
        mock_ecs.update_service.assert_not_called()
        mock_sd.create_service.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_event_for_this_deployments_bucket_is_reloaded(self, mock_ssm, mock_sd, mock_ecs):
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-A"}}
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:old"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-B"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:rev2"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d1"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        event = {"detail": {"namespace": "test-ns", "version": "v1", "s3Bucket": ENV["ONTOLOGY_BUCKET"]}}
        assert index.handler(event, None)["status"] == "reload_triggered"
        mock_ecs.update_service.assert_called_once()


class TestSweep:
    """Scheduled-sweep mode: reconcile every per-namespace VKG service."""

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_fans_out_one_async_invocation_per_vkg_service(self, mock_ssm, mock_sd, mock_ecs, mock_s3):
        """{"sweep": true} only lists services and invokes this function once per
        <prefix>-vkg-* service, so the run's length no longer grows with each
        namespace's reconcile; non-vkg services are skipped."""
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:new"}}
        mock_ecs.get_paginator.return_value = _vkg_service_pages(
            ("coa-dev-vkg-ns1", "coa-dev-vkg-ns2", "coa-dev-notvkg")
        )

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler({"sweep": True}, None)

        assert result["status"] == "sweep_dispatched"
        assert result["total"] == 2  # the non-vkg service is filtered out
        assert result["dispatched"] == 2
        assert _dispatched(index) == [
            ("coa-dev-vkg-reload", "Event", {"sweep_namespace": "ns1", "trigger": "schedule"}),
            ("coa-dev-vkg-reload", "Event", {"sweep_namespace": "ns2", "trigger": "schedule"}),
        ]
        # Reconciling is left to the per-namespace invocations.
        mock_ecs.describe_services.assert_not_called()
        mock_ecs.update_service.assert_not_called()
        mock_s3.get_paginator.return_value.paginate.assert_not_called()

    @staticmethod
    def _load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr=None):
        import importlib

        import index

        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d"}]}}
        importlib.reload(index)
        index.ecs = mock_ecs
        index.ecr = mock_ecr if mock_ecr is not None else MagicMock()
        index.sd = mock_sd
        index.ssm = mock_ssm
        return index

    # A tag that CI pushes again for every build, as in `{repo}:{name}-latest`.
    REUSED_TAG = "111111111111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-latest"
    OLD_DIGEST = "sha256:" + "a" * 64
    NEW_DIGEST = "sha256:" + "b" * 64

    @staticmethod
    def _running(mock_ecs, digest_by_service, created=TASKS_CREATED):
        """Running tasks per service, each reporting the given image digest and creation time."""
        mock_ecs.list_tasks.side_effect = lambda cluster, serviceName, desiredStatus: {
            "taskArns": [f"arn:task/{serviceName}"] if serviceName in digest_by_service else []
        }
        mock_ecs.describe_tasks.side_effect = lambda cluster, tasks: {
            "tasks": [
                {"createdAt": created, "containers": [{"imageDigest": digest_by_service[t.split("/", 1)[1]]}]}
                for t in tasks
            ]
        }

    @staticmethod
    def _tag_points_at(mock_ecr, digest):
        mock_ecr.describe_images.return_value = {"imageDetails": [{"imageDigest": digest}]}

    @classmethod
    def _same_uri_everywhere(cls, mock_ssm, mock_ecs, image, *namespaces):
        """SSM and every service's task definition name the same image URI."""
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": image}}
        cls._services(mock_ecs, *namespaces)
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:current"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": image}]}
        }

    @staticmethod
    def _services(mock_ecs, *namespaces):
        paginator = MagicMock()
        paginator.paginate.return_value = [
            {"serviceArns": [f"arn:aws:ecs:us-west-2:111:service/vkg/coa-dev-vkg-{ns}" for ns in namespaces]}
        ]
        mock_ecs.get_paginator.return_value = paginator

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_leaves_services_already_on_latest_image_alone(self, mock_ssm, mock_sd, mock_ecs):
        """A service already running the image's current digest is not restarted (no update, no new revision)."""
        self._same_uri_everywhere(mock_ssm, mock_ecs, self.REUSED_TAG, "ns1", "ns2")
        self._running(mock_ecs, {"coa-dev-vkg-ns1": self.NEW_DIGEST, "coa-dev-vkg-ns2": self.NEW_DIGEST})
        mock_ecr = MagicMock()
        self._tag_points_at(mock_ecr, self.NEW_DIGEST)
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        sweep, runs = _run_sweep(index, {"sweep": True})

        assert sweep["status"] == "sweep_dispatched"
        assert sweep["total"] == 2
        assert runs == {"ns1": "unchanged", "ns2": "unchanged"}
        mock_ecs.update_service.assert_not_called()
        mock_ecs.register_task_definition.assert_not_called()
        mock_ecs.create_service.assert_not_called()
        # Each namespace runs in its own invocation, so each looks the tag up once.
        assert mock_ecr.describe_images.call_count == 2

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_moves_only_the_stale_services(self, mock_ssm, mock_sd, mock_ecs):
        """In a mixed cluster only the service on an old image gets a new revision and deployment."""
        new_image = self.REUSED_TAG.replace("vkg-latest", "vkg-new")
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": new_image}}
        self._services(mock_ecs, "fresh", "stale")
        mock_ecs.describe_services.side_effect = lambda cluster, services: {
            "services": [{"taskDefinition": f"arn:td:{services[0]}"}]
        }
        mock_ecs.describe_task_definition.side_effect = lambda taskDefinition: {
            "taskDefinition": {
                "containerDefinitions": [{"image": new_image if taskDefinition.endswith("fresh") else "img:old"}]
            }
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:stale-rev"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d"}]}}
        self._running(mock_ecs, {"coa-dev-vkg-fresh": self.NEW_DIGEST})
        mock_ecr = MagicMock()
        self._tag_points_at(mock_ecr, self.NEW_DIGEST)
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"fresh": "unchanged", "stale": "reload_triggered"}
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-stale",
            taskDefinition="arn:td:stale-rev",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
        )

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_deploy_trigger_runs_the_sweep_against_the_ssm_image(self, mock_ssm, mock_sd, mock_ecs):
        """The deploy-time payload runs the sweep; the target image still comes from SSM, not the payload."""
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:from-ssm"}}
        self._services(mock_ecs, "ns1")
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:old"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:old"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:rev"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d"}]}}
        index = self._load_index(mock_ssm, mock_sd, mock_ecs)

        sweep, runs = _run_sweep(index, {"sweep": True, "trigger": "deploy", "image": "img:from-payload"})

        assert sweep["status"] == "sweep_dispatched"
        # Only the namespace and the trigger are passed on, never the payload's image.
        assert [payload for _, _, payload in _dispatched(index)] == [{"sweep_namespace": "ns1", "trigger": "deploy"}]
        assert runs == {"ns1": "reload_triggered"}
        container = mock_ecs.register_task_definition.call_args.kwargs["containerDefinitions"][0]
        assert container["image"] == "img:from-ssm"
        # Read by the sweep (to fail fast) and again by the namespace's own invocation.
        assert [c.kwargs for c in mock_ssm.get_parameter.call_args_list] == [{"Name": "/coa/vkg/container-image"}] * 2

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_deploy_trigger_with_unchanged_images_restarts_nothing(self, mock_ssm, mock_sd, mock_ecs):
        """A deploy-time sweep where every service already runs the tag's digest is a pure no-op."""
        self._same_uri_everywhere(mock_ssm, mock_ecs, self.REUSED_TAG, "ns1", "ns2", "ns3")
        self._running(mock_ecs, {f"coa-dev-vkg-ns{i}": self.NEW_DIGEST for i in (1, 2, 3)})
        mock_ecr = MagicMock()
        self._tag_points_at(mock_ecr, self.NEW_DIGEST)
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True, "trigger": "deploy"})

        assert runs == {"ns1": "unchanged", "ns2": "unchanged", "ns3": "unchanged"}
        mock_ecs.update_service.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_restarts_a_reused_tag_that_points_at_a_new_build(self, mock_ssm, mock_sd, mock_ecs):
        """Same URI text, new digest behind the tag: the service is restarted so ECS pulls the new build."""
        self._same_uri_everywhere(mock_ssm, mock_ecs, self.REUSED_TAG, "ns1")
        self._running(mock_ecs, {"coa-dev-vkg-ns1": self.OLD_DIGEST})
        mock_ecr = MagicMock()
        self._tag_points_at(mock_ecr, self.NEW_DIGEST)
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"ns1": "reload_triggered"}
        mock_ecr.describe_images.assert_called_once_with(
            registryId="111111111111", repositoryName="scl", imageIds=[{"imageTag": "vkg-latest"}]
        )
        mock_ecs.list_tasks.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"], serviceName="coa-dev-vkg-ns1", desiredStatus="RUNNING"
        )
        # Same URI -> no new revision, just a fresh deployment that re-resolves the tag.
        mock_ecs.register_task_definition.assert_not_called()
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-ns1",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
        )

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_restarts_when_any_running_task_has_another_digest(self, mock_ssm, mock_sd, mock_ecs):
        """One task on the old digest is enough to roll the service."""
        self._same_uri_everywhere(mock_ssm, mock_ecs, self.REUSED_TAG, "ns1")
        mock_ecs.list_tasks.return_value = {"taskArns": ["t1", "t2"]}
        mock_ecs.describe_tasks.return_value = {
            "tasks": [
                {"containers": [{"imageDigest": self.NEW_DIGEST}]},
                {"containers": [{"imageDigest": self.OLD_DIGEST}]},
            ]
        }
        mock_ecr = MagicMock()
        self._tag_points_at(mock_ecr, self.NEW_DIGEST)
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"ns1": "reload_triggered"}
        mock_ecs.update_service.assert_called_once()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_digest_pinned_uri_needs_no_registry_lookup(self, mock_ssm, mock_sd, mock_ecs):
        """A URI pinned with @sha256: is its own digest: equal -> unchanged, without calling ECR."""
        pinned = f"111111111111.dkr.ecr.us-west-2.amazonaws.com/scl@{self.NEW_DIGEST}"
        self._same_uri_everywhere(mock_ssm, mock_ecs, pinned, "same", "other")
        self._running(mock_ecs, {"coa-dev-vkg-same": self.NEW_DIGEST, "coa-dev-vkg-other": self.OLD_DIGEST})
        mock_ecr = MagicMock()
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"same": "unchanged", "other": "reload_triggered"}
        mock_ecr.describe_images.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_falls_back_to_force_new_deployment_when_the_registry_lookup_fails(self, mock_ssm, mock_sd, mock_ecs):
        """ECR error -> digest unknown -> restart as before; a lookup failure never stops a rollout."""
        self._same_uri_everywhere(mock_ssm, mock_ecs, self.REUSED_TAG, "ns1")
        self._running(mock_ecs, {"coa-dev-vkg-ns1": self.NEW_DIGEST})
        mock_ecr = MagicMock()
        mock_ecr.describe_images.side_effect = Exception("AccessDeniedException")
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"ns1": "reload_triggered"}
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-ns1",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
        )

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_falls_back_to_force_new_deployment_when_task_digests_are_unknown(self, mock_ssm, mock_sd, mock_ecs):
        """No running task, an ECS error, or a task without a digest -> restart as before."""
        self._same_uri_everywhere(mock_ssm, mock_ecs, self.REUSED_TAG, "none", "err", "nodigest")

        def list_tasks(cluster, serviceName, desiredStatus):
            if serviceName.endswith("err"):
                raise Exception("ThrottlingException")
            return {"taskArns": [] if serviceName.endswith("none") else ["t1"]}

        mock_ecs.list_tasks.side_effect = list_tasks
        mock_ecs.describe_tasks.return_value = {"tasks": [{"containers": [{"name": "ontop"}]}]}
        mock_ecr = MagicMock()
        self._tag_points_at(mock_ecr, self.NEW_DIGEST)
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"none": "reload_triggered", "err": "reload_triggered", "nodigest": "reload_triggered"}
        assert mock_ecs.update_service.call_count == 3

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_restarts_when_the_image_is_not_in_ecr(self, mock_ssm, mock_sd, mock_ecs):
        """A non-ECR image's digest cannot be resolved, so the service is restarted as before."""
        self._same_uri_everywhere(mock_ssm, mock_ecs, "public.example/vkg:latest", "ns1")
        self._running(mock_ecs, {"coa-dev-vkg-ns1": self.NEW_DIGEST})
        mock_ecr = MagicMock()
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"ns1": "reload_triggered"}
        mock_ecr.describe_images.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_restores_a_service_at_zero_even_on_the_current_digest(self, mock_ssm, mock_sd, mock_ecs):
        """The digest skip never leaves a servable namespace at zero, even while its
        stopping tasks still report the digest the tag points at."""
        self._same_uri_everywhere(mock_ssm, mock_ecs, self.REUSED_TAG, "ns1")
        mock_ecs.describe_services.return_value = _service(0)
        self._running(mock_ecs, {"coa-dev-vkg-ns1": self.NEW_DIGEST})
        mock_ecr = MagicMock()
        self._tag_points_at(mock_ecr, self.NEW_DIGEST)
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"ns1": "reload_triggered"}
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-ns1",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
            desiredCount=1,
        )
        assert index.autoscaling.register_scalable_target.call_args.kwargs["MinCapacity"] == 1

    @pytest.mark.parametrize(
        "created",
        [
            pytest.param(LATEST_WRITTEN - timedelta(days=2), id="task-older-than-latest"),
            pytest.param(None, id="task-age-unknown"),
        ],
    )
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_restarts_a_current_digest_service_that_has_not_loaded_latest(
        self, mock_ssm, mock_sd, mock_ecs, created
    ):
        """VKG reads latest/ only when a task starts. A task on the current digest created
        before the files there were written missed that deploy's ontology.deployed (lost
        or late), so the sweep restarts it to load them; so it does when the age is unknown."""
        self._same_uri_everywhere(mock_ssm, mock_ecs, self.REUSED_TAG, "ns1")
        mock_ecs.describe_services.return_value = _service(1)
        self._running(mock_ecs, {"coa-dev-vkg-ns1": self.NEW_DIGEST}, created=created)
        mock_ecr = MagicMock()
        self._tag_points_at(mock_ecr, self.NEW_DIGEST)
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"ns1": "reload_triggered"}
        mock_ecs.register_task_definition.assert_not_called()
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-ns1",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
        )

    @pytest.mark.parametrize("stray", ["examples.json", "other.sql", "rules_shacl.ttl", "old.r2rml"])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_ignores_latest_files_vkg_does_not_load(self, mock_ssm, mock_sd, mock_ecs, mock_s3, stray):
        """Only the files VKG loads count: an examples.json, a SHACL artifact, or any object
        but the entrypoint's exact keys, written after the tasks were created, does not
        restart a service that already serves the deployed files."""
        vkg_files = ("ontology.ttl", "mappings.r2rml", "schema.sql")
        mock_s3.get_paginator.return_value.paginate.side_effect = lambda Bucket, Prefix, Delimiter: [
            {
                "Contents": [{"Key": Prefix + name, "LastModified": LATEST_WRITTEN} for name in vkg_files]
                + [{"Key": Prefix + stray, "LastModified": TASKS_CREATED + timedelta(days=1)}]
            }
        ]
        self._same_uri_everywhere(mock_ssm, mock_ecs, self.REUSED_TAG, "ns1")
        self._running(mock_ecs, {"coa-dev-vkg-ns1": self.NEW_DIGEST})
        mock_ecr = MagicMock()
        self._tag_points_at(mock_ecr, self.NEW_DIGEST)
        index = self._load_index(mock_ssm, mock_sd, mock_ecs, mock_ecr)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"ns1": "unchanged"}
        mock_ecs.update_service.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_ontology_publish_still_restarts_a_service_on_the_latest_image(self, mock_ssm, mock_sd, mock_ecs):
        """The skip is sweep-only: a publish must restart the task so it loads the new mappings."""
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:current"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:same"}]}
        }
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d"}]}}
        index = self._load_index(mock_ssm, mock_sd, mock_ecs)

        result = index.handler(_make_event(), None)

        assert result["status"] == "reload_triggered"
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-test-ns",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
        )

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_continues_after_a_failed_dispatch(self, mock_ssm, mock_sd, mock_ecs):
        """A namespace whose Invoke fails is recorded with ReloadFailed and the rest
        are still dispatched; the sweep does not raise (a retry would re-dispatch all)."""
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:new"}}
        mock_ecs.get_paginator.return_value = _vkg_service_pages(
            ("coa-dev-vkg-ns1", "coa-dev-vkg-ns2", "coa-dev-vkg-ns3")
        )

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.lambda_client.invoke.side_effect = [{}, RuntimeError("TooManyRequestsException"), {}]

        result = index.handler({"sweep": True}, None)

        assert result["status"] == "sweep_dispatched"
        assert result["total"] == 3
        assert result["dispatched"] == 2
        assert {r["namespace"]: r["status"] for r in result["results"]} == {
            "ns1": "dispatched",
            "ns2": "failed",
            "ns3": "dispatched",
        }
        assert [p["sweep_namespace"] for _, _, p in _dispatched(index)] == ["ns1", "ns2", "ns3"]
        assert _reload_failed_for(index) == ["ns2"]

    @patch.dict(os.environ, {**ENV, "VKG_IMAGE_PARAM_NAME": ""})
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_fails_fast_when_image_unresolvable(self, mock_ssm, mock_sd, mock_ecs):
        """If the SSM image can't be resolved, the sweep fails without listing or dispatching."""
        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler({"sweep": True}, None)

        assert result["status"] == "failed"
        assert "container image" in result["reason"]
        mock_ecs.get_paginator.assert_not_called()
        index.lambda_client.invoke.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_no_services_is_a_clean_noop(self, mock_ssm, mock_sd, mock_ecs):
        """A cluster with no VKG services completes as an empty sweep (nothing dispatched)."""
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:new"}}
        mock_ecs.get_paginator.return_value = _vkg_service_pages(())

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler({"sweep": True}, None)
        assert result["status"] == "sweep_dispatched"
        assert result["total"] == 0
        assert result["dispatched"] == 0
        index.lambda_client.invoke.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_walks_paginated_list_services(self, mock_ssm, mock_sd, mock_ecs):
        """_list_vkg_namespaces must dispatch services across every ListServices page."""
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:new"}}
        mock_ecs.get_paginator.return_value = _vkg_service_pages(("coa-dev-vkg-ns1",), ("coa-dev-vkg-ns2",))

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler({"sweep": True}, None)
        assert result["total"] == 2
        assert [p["sweep_namespace"] for _, _, p in _dispatched(index)] == ["ns1", "ns2"]

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_handles_list_services_failure(self, mock_ssm, mock_sd, mock_ecs):
        """A ListServices failure ends the sweep cleanly (failed + ReloadFailed), not an uncaught raise."""
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:new"}}
        paginator = MagicMock()
        paginator.paginate.side_effect = RuntimeError("Throttling: Rate exceeded")
        mock_ecs.get_paginator.return_value = paginator

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler({"sweep": True}, None)
        assert result["status"] == "failed"
        assert "list services failed" in result["reason"]
        index.lambda_client.invoke.assert_not_called()
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_sweep_namespace_reconciles_serving_with_latest(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3
    ):
        """A {"sweep_namespace": ns} invocation applies the same latest/-based rule as
        an event, so a lost or out-of-order event is corrected within a week: servable
        at zero is restored, unservable but running is scaled down, servable and
        running is refreshed to the SSM image, and unservable at zero is left alone."""
        desired = {"restore": 0, "scale-down": 1, "refresh": 1, "idle": 0}
        _answer_latest(mock_s3, {"scale-down": EMPTIED_LATEST, "idle": EMPTIED_LATEST})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:new"}}
        mock_ecs.describe_services.side_effect = lambda cluster, services: _service(
            desired[services[0].removeprefix("coa-dev-vkg-")]
        )
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:old"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:rev"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling

        statuses = {ns: index.handler({"sweep_namespace": ns}, None)["status"] for ns in desired}

        assert statuses == {
            "restore": "reload_triggered",
            "scale-down": "scaled_to_zero",
            "refresh": "reload_triggered",
            "idle": "skipped",
        }
        updates = {
            c.kwargs["service"].removeprefix("coa-dev-vkg-"): c.kwargs for c in mock_ecs.update_service.call_args_list
        }
        assert set(updates) == {"restore", "scale-down", "refresh"}
        assert updates["restore"]["desiredCount"] == 1
        assert updates["restore"]["forceNewDeployment"] is True
        assert updates["scale-down"] == {
            "cluster": ENV["CLUSTER_ARN"],
            "service": "coa-dev-vkg-scale-down",
            "desiredCount": 0,
        }
        assert "desiredCount" not in updates["refresh"]
        registered = {
            c.kwargs["family"].removeprefix("coa-dev-vkg-"): c.kwargs["containerDefinitions"][0]["image"]
            for c in mock_ecs.register_task_definition.call_args_list
        }
        assert registered == {"restore": "img:new", "refresh": "img:new"}
        min_capacity = {
            c.kwargs["ResourceId"].removeprefix("service/vkg/coa-dev-vkg-"): c.kwargs["MinCapacity"]
            for c in mock_autoscaling.register_scalable_target.call_args_list
        }
        assert min_capacity == {"restore": 1, "scale-down": 0}
        index.lambda_client.invoke.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_namespace_failure_emits_reload_failed_and_raises(self, mock_ssm, mock_sd, mock_ecs, mock_s3):
        """A namespace whose latest/ cannot be listed fails only its own invocation:
        ReloadFailed for it, no ECS action, and a raise so Lambda retries just it."""
        mock_s3.get_paginator.return_value.paginate.side_effect = RuntimeError("AccessDenied")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        with pytest.raises(RuntimeError, match="AccessDenied"):
            index.handler({"sweep_namespace": "ns1"}, None)

        mock_ecs.update_service.assert_not_called()
        assert _reload_failed_for(index) == ["ns1"]

    @pytest.mark.parametrize("ns", ["../etc", "", None])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_sweep_namespace_rejects_invalid_namespace(self, mock_ssm, mock_sd, mock_ecs, mock_s3, ns):
        """A malformed sweep_namespace is skipped like a malformed event, without touching ECS or S3."""
        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler({"sweep_namespace": ns}, None)

        assert result["status"] == "skipped"
        mock_ecs.describe_services.assert_not_called()
        mock_s3.get_paginator.return_value.paginate.assert_not_called()

    @patch.dict(
        os.environ,
        {
            **ENV,
            "VKG_TASK_CPU": "2048",
            "VKG_TASK_MEMORY": "4096",
            "VKG_ONTOP_JAVA_ARGS": "-Xmx3072m -Xms1024m",
        },
    )
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_task_sizing_env_threaded_into_task_definition(self, mock_ssm, mock_sd, mock_ecs):
        """Reload threads VKG_TASK_CPU/MEMORY/ONTOP_JAVA_ARGS into the registered task definition."""
        mock_ssm.get_parameter.return_value = {
            "Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-NEW"}
        }
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:old"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-OLD"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:ns-rev2"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-1"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "reload_triggered"
        td_kwargs = mock_ecs.register_task_definition.call_args.kwargs
        assert td_kwargs["cpu"] == "2048"
        assert td_kwargs["memory"] == "4096"
        env = {e["name"]: e["value"] for e in td_kwargs["containerDefinitions"][0]["environment"]}
        # The Lambda enforces the loopback bind itself, even when the env value lacks it.
        assert env["ONTOP_JAVA_ARGS"] == "-Xmx3072m -Xms1024m -Dserver.address=127.0.0.1"
        # The unused JAVA_OPTS variable must NOT be emitted.
        assert "JAVA_OPTS" not in env

    @pytest.mark.parametrize(
        ("java_args", "expected"),
        [
            # A whitespace-only value counts as unset: the heap is derived (default 2048 MiB task).
            ("   ", "-Xmx1536m -Xms512m -Dserver.address=127.0.0.1"),
            # The stack's value already ends with the flag: no duplicate.
            ("-Xmx3072m -Xms1024m -Dserver.address=127.0.0.1", "-Xmx3072m -Xms1024m -Dserver.address=127.0.0.1"),
            # The flag set earlier, then overridden: the guard looks at the last arg, so it appends again.
            # A "contains the flag" guard would leave 0.0.0.0 as the effective bind.
            (
                "-Dserver.address=127.0.0.1 -Dserver.address=0.0.0.0",
                "-Dserver.address=127.0.0.1 -Dserver.address=0.0.0.0 -Dserver.address=127.0.0.1",
            ),
            # A conflicting address is superseded: Java keeps the last -D for a property.
            (
                "-Xmx3072m -Dserver.address=0.0.0.0",
                "-Xmx3072m -Dserver.address=0.0.0.0 -Dserver.address=127.0.0.1",
            ),
        ],
    )
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_loopback_bind_enforced_on_any_java_args(self, mock_ssm, mock_sd, mock_ecs, java_args, expected):
        mock_ssm.get_parameter.return_value = {
            "Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-NEW"}
        }
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:old"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-OLD"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:ns-rev2"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-1"}]}}

        import importlib

        import index

        with patch.dict(os.environ, {**ENV, "VKG_ONTOP_JAVA_ARGS": java_args}):
            importlib.reload(index)
            index.ecs = mock_ecs
            index.sd = mock_sd
            index.ssm = mock_ssm
            result = index.handler(_make_event(), None)
        assert result["status"] == "reload_triggered"
        td_kwargs = mock_ecs.register_task_definition.call_args.kwargs
        env = {e["name"]: e["value"] for e in td_kwargs["containerDefinitions"][0]["environment"]}
        assert env["ONTOP_JAVA_ARGS"] == expected

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_task_sizing_defaults_match_cdk_when_env_unset(self, mock_ssm, mock_sd, mock_ecs):
        """With the sizing env unset, the reload falls back to the CDK stack defaults."""
        mock_ssm.get_parameter.return_value = {
            "Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-NEW"}
        }
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:old"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-OLD"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:ns-rev2"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-1"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "reload_triggered"
        td_kwargs = mock_ecs.register_task_definition.call_args.kwargs
        assert td_kwargs["cpu"] == "1024"
        assert td_kwargs["memory"] == "2048"
        env = {e["name"]: e["value"] for e in td_kwargs["containerDefinitions"][0]["environment"]}
        assert env["ONTOP_JAVA_ARGS"] == "-Xmx1536m -Xms512m -Dserver.address=127.0.0.1"

    @staticmethod
    def _new_image_reload(mock_ssm, mock_sd, mock_ecs, create_raises=None, legacy_raises=None):
        """Load the handler for a reload that registers a new revision; return it and the call order.

        ``create_raises`` is ``"exists"`` or ``"denied"`` to make ``create_log_group`` raise;
        ``legacy_raises`` is ``"missing"`` or ``"denied"`` for retention on the legacy group.
        """
        import importlib

        import index

        mock_ssm.get_parameter.return_value = {
            "Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-NEW"}
        }
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:old"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-OLD"}]}
        }
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-1"}]}}
        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        order = []
        already_exists = type("ResourceAlreadyExistsException", (Exception,), {})
        not_found = type("ResourceNotFoundException", (Exception,), {})
        index.logs.exceptions.ResourceAlreadyExistsException = already_exists
        index.logs.exceptions.ResourceNotFoundException = not_found
        errors = {"exists": already_exists("exists"), "denied": RuntimeError("AccessDenied")}
        legacy_errors = {"missing": not_found("missing"), "denied": RuntimeError("AccessDenied")}

        def create_log_group(**_):
            order.append("create_log_group")
            if create_raises:
                raise errors[create_raises]

        def put_retention_policy(logGroupName, **_):
            order.append(("put_retention_policy", logGroupName))
            if legacy_raises and logGroupName == "/ecs/vkg-test-ns":
                raise legacy_errors[legacy_raises]

        def register_task_definition(**_):
            order.append("register_task_definition")
            return {"taskDefinition": {"taskDefinitionArn": "arn:td:ns-rev2"}}

        index.logs.create_log_group.side_effect = create_log_group
        index.logs.put_retention_policy.side_effect = put_retention_policy
        mock_ecs.register_task_definition.side_effect = register_task_definition
        return index, order

    @pytest.mark.parametrize("create_raises", [None, "exists"])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_task_logs_to_a_prefixed_group_that_has_retention(self, mock_ssm, mock_sd, mock_ecs, create_raises):
        """New or already there, the group has 30-day retention before the revision is registered."""
        index, order = self._new_image_reload(mock_ssm, mock_sd, mock_ecs, create_raises)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"

        options = mock_ecs.register_task_definition.call_args.kwargs["containerDefinitions"][0]["logConfiguration"][
            "options"
        ]
        assert options["awslogs-group"] == "/ecs/coa-dev-vkg-test-ns"
        assert options["awslogs-create-group"] == "true"
        index.logs.create_log_group.assert_called_once_with(logGroupName="/ecs/coa-dev-vkg-test-ns")
        assert order == [
            "create_log_group",
            ("put_retention_policy", "/ecs/coa-dev-vkg-test-ns"),
            ("put_retention_policy", "/ecs/vkg-test-ns"),
            "register_task_definition",
        ]
        assert {c.kwargs["retentionInDays"] for c in index.logs.put_retention_policy.call_args_list} == {30}

    @pytest.mark.parametrize("legacy_raises", ["missing", "denied"])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_legacy_group_retention_is_best_effort(self, mock_ssm, mock_sd, mock_ecs, legacy_raises, capsys):
        """A missing or unwritable legacy group does not stop the reload; only a real failure is logged."""
        index, _ = self._new_image_reload(mock_ssm, mock_sd, mock_ecs, legacy_raises=legacy_raises)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"

        mock_ecs.register_task_definition.assert_called_once()
        assert ("legacy_log_retention_failed" in capsys.readouterr().out) == (legacy_raises == "denied")

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_failed_log_group_setup_fails_the_reload_before_registering(self, mock_ssm, mock_sd, mock_ecs):
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        index, _ = self._new_image_reload(mock_ssm, mock_sd, mock_ecs, "denied")

        with pytest.raises(RuntimeError, match="AccessDenied"):
            index.handler(_make_event(), None)

        mock_ecs.register_task_definition.assert_not_called()
        mock_ecs.update_service.assert_not_called()
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    @patch.dict(os.environ, {**ENV, "VKG_TASK_MEMORY": "8192"}, clear=False)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_heap_derived_from_task_memory_when_java_args_unset(self, mock_ssm, mock_sd, mock_ecs):
        """When VKG_ONTOP_JAVA_ARGS is unset, the heap is derived from VKG_TASK_MEMORY."""
        # Ensure no explicit heap override leaks in from a broader ENV.
        os.environ.pop("VKG_ONTOP_JAVA_ARGS", None)
        mock_ssm.get_parameter.return_value = {
            "Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-NEW"}
        }
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:old"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-OLD"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:ns-rev2"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-1"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "reload_triggered"
        td_kwargs = mock_ecs.register_task_definition.call_args.kwargs
        assert td_kwargs["memory"] == "8192"
        env = {e["name"]: e["value"] for e in td_kwargs["containerDefinitions"][0]["environment"]}
        # 8192 * 3//4 = 6144, 8192 // 4 = 2048
        assert env["ONTOP_JAVA_ARGS"] == "-Xmx6144m -Xms2048m -Dserver.address=127.0.0.1"

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_register_task_definition_failure_fails_cleanly_without_creating_service(self, mock_ssm, mock_sd, mock_ecs):
        """A failed register_task_definition returns failed and never calls create_service."""
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        same_image = "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-abc"
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": same_image}}
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:old"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": same_image}]}
        }
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})
        mock_ecs.register_task_definition.side_effect = RuntimeError("ThrottlingException")

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm

        result = index.handler(_make_event(), None)
        assert result["status"] == "failed"
        assert "register_task_definition failed" in result["reason"]
        mock_ecs.create_service.assert_not_called()
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics


class TestTaskDefinitionLifecycle:
    """Per-namespace task-definition revisions."""

    FAMILY = "coa-dev-vkg-test-ns"
    TD = "arn:aws:ecs:us-west-2:111:task-definition/"

    @classmethod
    def _load(cls, mock_ssm, mock_sd, mock_ecs, revisions=()):
        """Load the handler with the family's ACTIVE revisions listed by ``list_task_definitions``."""
        import importlib

        import index

        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:new"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d"}]}}
        td_paginator = MagicMock()
        td_paginator.paginate.return_value = [{"taskDefinitionArns": [cls.TD + r for r in revisions]}]
        mock_ecs.get_paginator.side_effect = lambda name: td_paginator if name == "list_task_definitions" else None
        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        return index

    @classmethod
    def _service_on(cls, mock_ecs, revision, image="img:old", deployments=(), desired=1):
        """``deployments``: ``(status, revision)`` of the service's deployments."""
        mock_ecs.describe_services.return_value = {
            "services": [
                {
                    "status": "ACTIVE",
                    "desiredCount": desired,
                    "taskDefinition": f"{cls.TD}{cls.FAMILY}:{revision}",
                    "deployments": cls._deployments(deployments),
                }
            ]
        }
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": image}]}
        }

    @classmethod
    def _deployments(cls, deployments):
        return [{"status": st, "taskDefinition": f"{cls.TD}{cls.FAMILY}:{rev}"} for st, rev in deployments]

    @staticmethod
    def _deregistered(mock_ecs):
        calls = mock_ecs.deregister_task_definition.call_args_list
        return sorted(c.kwargs["taskDefinition"].rsplit("/", 1)[1] for c in calls)

    @classmethod
    def _registers(cls, mock_ecs, revision):
        mock_ecs.register_task_definition.return_value = {
            "taskDefinition": {"taskDefinitionArn": f"{cls.TD}{cls.FAMILY}:{revision}"}
        }

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_first_provision_registers_one_revision(self, mock_ssm, mock_sd, mock_ecs):
        index = self._load(mock_ssm, mock_sd, mock_ecs)
        mock_ecs.describe_services.return_value = {"services": [], "failures": [{"reason": "MISSING"}]}
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")
        self._registers(mock_ecs, 1)
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}

        result = index.handler(_make_event(), None)

        assert result["status"] == "provisioned"
        assert mock_ecs.register_task_definition.call_count == 1

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_first_provision_logs_to_the_prefixed_group_with_retention(self, mock_ssm, mock_sd, mock_ecs):
        index = self._load(mock_ssm, mock_sd, mock_ecs)
        mock_ecs.describe_services.return_value = {"services": [], "failures": [{"reason": "MISSING"}]}
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")
        self._registers(mock_ecs, 1)
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}

        assert index.handler(_make_event(), None)["status"] == "provisioned"

        td_kwargs = mock_ecs.register_task_definition.call_args.kwargs
        assert td_kwargs["family"] == self.FAMILY
        assert td_kwargs["containerDefinitions"][0]["logConfiguration"]["options"]["awslogs-group"] == (
            f"/ecs/{self.FAMILY}"
        )
        index.logs.create_log_group.assert_called_once_with(logGroupName=f"/ecs/{self.FAMILY}")
        index.logs.put_retention_policy.assert_any_call(logGroupName=f"/ecs/{self.FAMILY}", retentionInDays=30)

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_new_image_deregisters_revisions_older_than_the_rollback_target(self, mock_ssm, mock_sd, mock_ecs):
        """The replaced revision stays ACTIVE for the circuit breaker's rollback; older ones go."""
        revisions = [f"{self.FAMILY}:{n}" for n in (1, 2, 3, 4)] + [f"{self.FAMILY}0:1"]  # a prefix-sharing family
        index = self._load(mock_ssm, mock_sd, mock_ecs, revisions)
        self._service_on(mock_ecs, 3)
        self._registers(mock_ecs, 4)

        result = index.handler(_make_event(), None)

        assert result["status"] == "reload_triggered"
        assert self._deregistered(mock_ecs) == [f"{self.FAMILY}:1", f"{self.FAMILY}:2"]

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_reload_during_an_unfinished_deployment_keeps_the_last_completed_revision(
        self, mock_ssm, mock_sd, mock_ecs
    ):
        """The service names :4, still rolling out over :3; :3 is the rollback target and stays."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:{n}" for n in (1, 2, 3, 4, 5)])
        self._service_on(mock_ecs, 4, deployments=[("PRIMARY", 4), ("ACTIVE", 3)])
        self._registers(mock_ecs, 5)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        assert self._deregistered(mock_ecs) == [f"{self.FAMILY}:1", f"{self.FAMILY}:2"]

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_deployment_seen_only_in_the_update_response_keeps_its_revision(self, mock_ssm, mock_sd, mock_ecs):
        """A concurrent reload moved the service to :4 between our describe (:3) and our update to :5."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:{n}" for n in (1, 2, 3, 4, 5)])
        self._service_on(mock_ecs, 3, deployments=[("PRIMARY", 3)])
        self._registers(mock_ecs, 5)
        deployments = self._deployments([("PRIMARY", 5), ("ACTIVE", 4), ("ACTIVE", 3)])
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d", **d} for d in deployments]}}

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        assert self._deregistered(mock_ecs) == [f"{self.FAMILY}:1", f"{self.FAMILY}:2"]

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_failed_deregistration_does_not_fail_the_reload(self, mock_ssm, mock_sd, mock_ecs):
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:1", f"{self.FAMILY}:2"])
        self._service_on(mock_ecs, 2)
        self._registers(mock_ecs, 3)
        mock_ecs.deregister_task_definition.side_effect = RuntimeError("AccessDenied")

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_provision_that_loses_the_create_race_still_deregisters_older_revisions(
        self, mock_ssm, mock_sd, mock_ecs
    ):
        """The winner created the service on :2; we registered :3 and update to it. :1 is a leftover."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:{n}" for n in (1, 2, 3)])
        mock_ecs.describe_services.return_value = {"services": []}
        self._registers(mock_ecs, 3)
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_ecs.create_service.side_effect = mock_ecs.exceptions.InvalidParameterException(
            "Creation of service was not idempotent."
        )
        deployments = self._deployments([("PRIMARY", 3), ("ACTIVE", 2)])
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d", **d} for d in deployments]}}

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        assert self._deregistered(mock_ecs) == [f"{self.FAMILY}:1"]

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_provision_deregisters_a_revision_left_by_a_failed_attempt(self, mock_ssm, mock_sd, mock_ecs):
        """:1 was registered by an earlier provision whose create_service failed."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:1", f"{self.FAMILY}:2"])
        mock_ecs.describe_services.return_value = {"services": []}
        self._registers(mock_ecs, 2)
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}

        assert index.handler(_make_event(), None)["status"] == "provisioned"
        assert self._deregistered(mock_ecs) == [f"{self.FAMILY}:1"]

    @pytest.mark.parametrize("services", [[], [{"status": "INACTIVE", "taskDefinition": "arn:td:old"}]])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_service_that_is_not_active_is_provisioned_with_one_revision(self, mock_ssm, mock_sd, mock_ecs, services):
        """A DRAINING or INACTIVE service (namespace deleted and re-created) is provisioned, not updated."""
        index = self._load(mock_ssm, mock_sd, mock_ecs)
        mock_ecs.describe_services.return_value = {"services": services}
        self._registers(mock_ecs, 1)
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}

        assert index.handler(_make_event(), None)["status"] == "provisioned"
        assert mock_ecs.register_task_definition.call_count == 1
        mock_ecs.create_service.assert_called_once()
        mock_ecs.update_service.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_failed_service_lookup_deregisters_nothing(self, mock_ssm, mock_sd, mock_ecs):
        """Without the current revision the rollback target is unknown, so every revision stays.

        A failed DescribeServices fails the reload before anything changes (see
        ``test_describe_services_failure_fails_the_reload``); a failed task definition
        lookup returns no revision and the reload goes on.
        """
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:{n}" for n in (1, 2, 3)])
        self._service_on(mock_ecs, 3)
        mock_ecs.describe_task_definition.side_effect = RuntimeError("throttled")
        self._registers(mock_ecs, 4)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        mock_ecs.update_service.assert_called_once()
        mock_ecs.deregister_task_definition.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_concurrent_reloads_newer_revision_stays_registered(self, mock_ssm, mock_sd, mock_ecs):
        """:6 belongs to another reload that registered it after ours (:4)."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:{n}" for n in (1, 2, 3, 4, 6)])
        self._service_on(mock_ecs, 3)
        self._registers(mock_ecs, 4)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        assert self._deregistered(mock_ecs) == [f"{self.FAMILY}:1", f"{self.FAMILY}:2"]

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_the_reload_is_reported_before_the_cleanup_runs(self, mock_ssm, mock_sd, mock_ecs, capsys):
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:{n}" for n in (1, 2, 3)])
        index.cloudwatch = MagicMock()
        self._service_on(mock_ecs, 2)
        self._registers(mock_ecs, 3)
        reported_first = []
        mock_ecs.deregister_task_definition.side_effect = lambda **kw: reported_first.append(
            index.cloudwatch.put_metric_data.called and '"action": "reload_triggered"' in capsys.readouterr().out
        )

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        assert reported_first == [True]

    @pytest.mark.parametrize(
        ("remaining_ms", "deregistered"), [([60_000, 60_000], 2), ([60_000, 5_000], 1), ([5_000], 0)]
    )
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_the_cleanup_stops_when_the_invocation_runs_low_on_time(
        self, mock_ssm, mock_sd, mock_ecs, capsys, remaining_ms, deregistered
    ):
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:{n}" for n in (1, 2, 3, 4)])
        index.cloudwatch = MagicMock()
        self._service_on(mock_ecs, 3)
        self._registers(mock_ecs, 4)
        context = MagicMock()
        context.get_remaining_time_in_millis.side_effect = remaining_ms

        assert index.handler(_make_event(), context)["status"] == "reload_triggered"
        assert mock_ecs.deregister_task_definition.call_count == deregistered
        out = capsys.readouterr().out
        if deregistered < 2:
            assert (
                f'"action": "task_defs_deregister_deferred", "family": "{self.FAMILY}", "left": {2 - deregistered}'
                in out
            )
        else:
            assert "task_defs_deregister_deferred" not in out

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_one_failed_deregistration_does_not_stop_the_rest(self, mock_ssm, mock_sd, mock_ecs):
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:{n}" for n in (1, 2, 3, 4)])
        self._service_on(mock_ecs, 3)
        self._registers(mock_ecs, 4)
        mock_ecs.deregister_task_definition.side_effect = [RuntimeError("throttled"), {}]

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        assert self._deregistered(mock_ecs) == [f"{self.FAMILY}:1", f"{self.FAMILY}:2"]

    @pytest.mark.parametrize(("remaining_ms", "deregistered"), [(60_000, (1, 2)), (5_000, ())])
    @pytest.mark.parametrize(
        "event", [_make_event(version=None), {"sweep_namespace": "test-ns"}], ids=["delete-event", "sweep"]
    )
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_scaling_to_zero_deregisters_older_revisions(
        self, mock_ssm, mock_sd, mock_ecs, mock_s3, event, remaining_ms, deregistered
    ):
        """Nothing is registered, so the service's revision (the next scale-up uses it) and its
        unfinished deployment's (the rollback target) stay. Older ones go while time is left."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:{n}" for n in (1, 2, 3, 4)])
        _answer_latest(mock_s3, default=EMPTIED_LATEST)
        self._service_on(mock_ecs, 4, deployments=[("PRIMARY", 4), ("ACTIVE", 3)])
        context = MagicMock()
        context.get_remaining_time_in_millis.return_value = remaining_ms

        assert index.handler(event, context)["status"] == "scaled_to_zero"
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"], service="coa-dev-vkg-test-ns", desiredCount=0
        )
        mock_ecs.register_task_definition.assert_not_called()
        assert self._deregistered(mock_ecs) == [f"{self.FAMILY}:{n}" for n in deregistered]

    @pytest.mark.parametrize(
        ("image", "listed"), [("img:new", (1, 2, 3)), ("img:old", (1, 2, 3, 4))], ids=["same-image", "new-image"]
    )
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_scaling_back_up_from_zero_deregisters_older_revisions(self, mock_ssm, mock_sd, mock_ecs, image, listed):
        """Restoring a service at zero is a reload: the revisions it uses stay and older ones go."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, [f"{self.FAMILY}:{n}" for n in listed])
        self._service_on(mock_ecs, 3, image=image, deployments=[("PRIMARY", 3)], desired=0)
        self._registers(mock_ecs, 4)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        assert mock_ecs.update_service.call_args.kwargs["desiredCount"] == 1
        assert self._deregistered(mock_ecs) == [f"{self.FAMILY}:1", f"{self.FAMILY}:2"]


class TestScaleUpFromZero:
    """A service left at zero tasks is scaled back to one by its next reload or sweep.

    The sweep's case is ``TestSweep.test_sweep_restores_a_service_at_zero_even_on_the_current_digest``.
    """

    IMAGE = "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-same"

    @staticmethod
    def _metrics(index):
        return [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]

    @staticmethod
    def _reload_log(out):
        return next(json.loads(line) for line in out.splitlines() if '"action": "reload_triggered"' in line)

    @staticmethod
    def _load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling, desired_count, image=IMAGE, current_image=IMAGE):
        import importlib

        import index

        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": image}}
        mock_ecs.describe_services.return_value = {
            "services": [{"taskDefinition": "arn:td:current", "desiredCount": desired_count}]
        }
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": current_image}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:new"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d"}]}}
        importlib.reload(index)
        index.ecs = mock_ecs
        index.ecr = MagicMock()
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling
        return index

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_a_publish_scales_a_service_at_zero_back_to_one(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, capsys
    ):
        """MinCapacity goes back to 1 before the desired count, so auto scaling cannot undo it."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling, desired_count=0)
        order = []
        mock_autoscaling.register_scalable_target.side_effect = lambda **_: order.append("min_capacity")
        mock_ecs.update_service.side_effect = lambda **_: (
            order.append("desired_count") or {"service": {"deployments": [{"id": "d"}]}}
        )

        result = index.handler(_make_event(), None)

        assert result["status"] == "reload_triggered"
        assert order == ["min_capacity", "desired_count"]
        target = mock_autoscaling.register_scalable_target.call_args[1]
        assert target["ResourceId"] == "service/vkg/coa-dev-vkg-test-ns"
        assert (target["MinCapacity"], target["MaxCapacity"]) == (1, 3)
        mock_autoscaling.put_scaling_policy.assert_called_once()
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-test-ns",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
            desiredCount=1,
        )
        log = self._reload_log(capsys.readouterr().out)
        assert (log["scaled_up_from_zero"], log["min_capacity_restored"]) == (True, True)
        assert "ReloadFailed" not in self._metrics(index)

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_a_new_image_also_scales_a_service_at_zero_back_to_one(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling, desired_count=0, current_image="img:old")

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        mock_autoscaling.register_scalable_target.assert_called_once()
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-test-ns",
            taskDefinition="arn:td:new",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
            desiredCount=1,
        )

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_a_running_service_keeps_its_desired_count(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, capsys):
        """Auto scaling owns the count of a service with tasks; the reload leaves it and MinCapacity alone."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling, desired_count=2)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        mock_autoscaling.register_scalable_target.assert_not_called()
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-test-ns",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
        )
        log = self._reload_log(capsys.readouterr().out)
        assert log["scaled_up_from_zero"] is False
        assert "min_capacity_restored" not in log

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_a_failed_min_capacity_update_still_scales_up(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, capsys):
        """The task count comes back anyway, and the failure is logged and alarmed on."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling, desired_count=0)
        mock_autoscaling.register_scalable_target.side_effect = RuntimeError("AccessDenied")

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        assert mock_ecs.update_service.call_args[1]["desiredCount"] == 1
        out = capsys.readouterr().out
        failed = next(json.loads(line) for line in out.splitlines() if '"action": "autoscaling_failed"' in line)
        assert failed["error"] == "AccessDenied"
        assert self._reload_log(out)["min_capacity_restored"] is False
        assert {"ReloadTriggered", "ReloadFailed"} <= set(self._metrics(index))

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_a_failed_cpu_policy_counts_as_a_failed_restore_though_min_capacity_is_1(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, capsys
    ):
        """MinCapacity is back at 1 but the CPU policy call failed: logged and alarmed on all the same."""
        from botocore.exceptions import ClientError

        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling, desired_count=0)
        mock_autoscaling.put_scaling_policy.side_effect = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "not authorized"}}, "PutScalingPolicy"
        )

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        assert mock_autoscaling.register_scalable_target.call_args[1]["MinCapacity"] == 1
        assert mock_ecs.update_service.call_args[1]["desiredCount"] == 1
        out = capsys.readouterr().out
        failed = next(json.loads(line) for line in out.splitlines() if '"action": "autoscaling_failed"' in line)
        assert failed["error_code"] == "AccessDeniedException"
        assert self._reload_log(out)["min_capacity_restored"] is False
        assert {"ReloadTriggered", "ReloadFailed"} <= set(self._metrics(index))

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_a_failed_task_definition_lookup_still_scales_up(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        """DescribeServices gave the count, so the reload registers a revision and scales up, with no cleanup."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling, desired_count=0)
        mock_ecs.describe_task_definition.side_effect = RuntimeError("throttled")
        order = []
        mock_autoscaling.register_scalable_target.side_effect = lambda **_: order.append("min_capacity")
        mock_ecs.update_service.side_effect = lambda **_: (
            order.append("desired_count") or {"service": {"deployments": [{"id": "d"}]}}
        )

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"
        assert order == ["min_capacity", "desired_count"]
        assert mock_autoscaling.register_scalable_target.call_args[1]["MinCapacity"] == 1
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-test-ns",
            taskDefinition="arn:td:new",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
            desiredCount=1,
        )
        mock_ecs.deregister_task_definition.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_a_failed_service_lookup_does_not_scale(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        """Without a desired count the reload fails, to be retried, before it touches the count or MinCapacity."""
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling, desired_count=0)
        mock_ecs.describe_services.side_effect = RuntimeError("throttled")

        with pytest.raises(RuntimeError, match="throttled"):
            index.handler(_make_event(), None)
        mock_autoscaling.register_scalable_target.assert_not_called()
        mock_ecs.update_service.assert_not_called()


class TestAutoScaling:
    """Auto-scaling of per-namespace services: failures are published, and an
    existing service that never got scaling (e.g. provisioned before the reload
    Lambda could create the service-linked role) gets it on its next reload."""

    RESOURCE_ID = "service/vkg/coa-dev-vkg-test-ns"
    POLICY_NAME = "coa-dev-vkg-test-ns-cpu-scaling"
    # What Application Auto Scaling returned live in an account without its ECS
    # service-linked role, to a caller without iam:CreateServiceLinkedRole.
    SLR_DENIED = (
        "An error occurred (ValidationException) when calling the RegisterScalableTarget operation: "
        "User is missing the following permissions: iam:CreateServiceLinkedRole"
    )

    @staticmethod
    def _load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling):
        import importlib

        import index

        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})
        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.autoscaling = mock_autoscaling
        return index

    @staticmethod
    def _new_service(mock_ssm, mock_sd, mock_ecs):
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:latest"}}
        mock_ecs.describe_services.return_value = {"services": []}
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:new"}}
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}

    @staticmethod
    def _existing_service(mock_ssm, mock_ecs):
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:current"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:same"}]}
        }
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "d1"}]}}

    @staticmethod
    def _metric_calls(index, name):
        return [
            c.kwargs["MetricData"]
            for c in index.cloudwatch.put_metric_data.call_args_list
            if c.kwargs["MetricData"][0]["MetricName"] == name
        ]

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_provision_autoscaling_failure_emits_autoscaling_failed_metric(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, capsys
    ):
        """A provision whose scaling fails still succeeds, but publishes AutoScalingFailed (not ReloadFailed)."""
        self._new_service(mock_ssm, mock_sd, mock_ecs)
        mock_autoscaling.register_scalable_target.side_effect = Exception(self.SLR_DENIED)
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")

        result = index.handler(_make_event(), None)

        assert result["status"] == "provisioned"
        [entries] = self._metric_calls(index, "AutoScalingFailed")
        assert entries[0]["Dimensions"] == [{"Name": "Namespace", "Value": "test-ns"}]
        assert "Dimensions" not in entries[1]  # the roll-up series the alarm evaluates
        assert self._metric_calls(index, "ReloadFailed") == []
        assert self._metric_calls(index, "ReloadTriggered")
        logged = capsys.readouterr().out
        assert '"action": "autoscaling_failed"' in logged
        assert "iam:CreateServiceLinkedRole" in logged

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_provision_autoscaling_success_emits_no_failure_metric(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        self._new_service(mock_ssm, mock_sd, mock_ecs)
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")

        assert index.handler(_make_event(), None)["status"] == "provisioned"

        mock_autoscaling.register_scalable_target.assert_called_once()
        mock_autoscaling.put_scaling_policy.assert_called_once()
        assert self._metric_calls(index, "AutoScalingFailed") == []

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_reload_of_service_without_scaling_configures_it(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        """Upgrade path: a service provisioned while scaling failed gets it on its next reload."""
        self._existing_service(mock_ssm, mock_ecs)
        mock_autoscaling.describe_scalable_targets.return_value = {"ScalableTargets": []}
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"

        mock_autoscaling.describe_scalable_targets.assert_called_once_with(
            ServiceNamespace="ecs", ResourceIds=[self.RESOURCE_ID], ScalableDimension="ecs:service:DesiredCount"
        )
        target = mock_autoscaling.register_scalable_target.call_args.kwargs
        assert (target["ResourceId"], target["MinCapacity"], target["MaxCapacity"]) == (self.RESOURCE_ID, 1, 3)
        policy = mock_autoscaling.put_scaling_policy.call_args.kwargs
        assert policy["PolicyName"] == self.POLICY_NAME
        assert policy["PolicyType"] == "TargetTrackingScaling"
        assert self._metric_calls(index, "AutoScalingFailed") == []

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_reload_keeps_existing_scaling_untouched(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        """An existing target and policy are not re-registered, so capacity an operator changed is kept."""
        self._existing_service(mock_ssm, mock_ecs)
        mock_autoscaling.describe_scalable_targets.return_value = {
            "ScalableTargets": [{"ResourceId": self.RESOURCE_ID, "MinCapacity": 2, "MaxCapacity": 6}]
        }
        mock_autoscaling.describe_scaling_policies.return_value = {
            "ScalingPolicies": [{"PolicyName": self.POLICY_NAME}]
        }
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"

        mock_autoscaling.describe_scaling_policies.assert_called_once_with(
            ServiceNamespace="ecs",
            ResourceId=self.RESOURCE_ID,
            ScalableDimension="ecs:service:DesiredCount",
            PolicyNames=[self.POLICY_NAME],
        )
        mock_autoscaling.register_scalable_target.assert_not_called()
        mock_autoscaling.put_scaling_policy.assert_not_called()
        assert self._metric_calls(index, "AutoScalingFailed") == []

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_reload_adds_missing_policy_without_re_registering_target(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs
    ):
        self._existing_service(mock_ssm, mock_ecs)
        mock_autoscaling.describe_scalable_targets.return_value = {"ScalableTargets": [{"MaxCapacity": 6}]}
        mock_autoscaling.describe_scaling_policies.return_value = {"ScalingPolicies": []}
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"

        mock_autoscaling.register_scalable_target.assert_not_called()
        assert mock_autoscaling.put_scaling_policy.call_args.kwargs["PolicyName"] == self.POLICY_NAME
        assert self._metric_calls(index, "AutoScalingFailed") == []

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_reload_scaling_failure_does_not_fail_the_reload(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        self._existing_service(mock_ssm, mock_ecs)
        mock_autoscaling.describe_scalable_targets.return_value = {"ScalableTargets": []}
        mock_autoscaling.register_scalable_target.side_effect = Exception(self.SLR_DENIED)
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"

        assert self._metric_calls(index, "AutoScalingFailed")
        assert self._metric_calls(index, "ReloadFailed") == []

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_scale_up_from_zero_registers_scaling_once(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        self._existing_service(mock_ssm, mock_ecs)
        mock_ecs.describe_services.return_value = {
            "services": [{"taskDefinition": "arn:td:current", "desiredCount": 0}]
        }
        mock_autoscaling.register_scalable_target.side_effect = Exception(self.SLR_DENIED)
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"

        mock_autoscaling.register_scalable_target.assert_called_once()
        mock_autoscaling.describe_scalable_targets.assert_not_called()
        assert len(self._metric_calls(index, "AutoScalingFailed")) == 1

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_failed_scaling_lookup_does_not_fail_the_reload(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        self._existing_service(mock_ssm, mock_ecs)
        mock_autoscaling.describe_scalable_targets.side_effect = Exception("AccessDenied")
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"

        mock_autoscaling.register_scalable_target.assert_not_called()
        assert self._metric_calls(index, "AutoScalingFailed")
        assert self._metric_calls(index, "ReloadFailed") == []

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_scaling_failure_after_losing_the_create_race_does_not_fail_the_provision(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs
    ):
        self._new_service(mock_ssm, mock_sd, mock_ecs)
        mock_autoscaling.register_scalable_target.side_effect = Exception(self.SLR_DENIED)
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)
        mock_ecs.create_service.side_effect = mock_ecs.exceptions.InvalidParameterException("Service already exists.")
        mock_ecs.update_service.return_value = {"service": {"deployments": []}}

        assert index.handler(_make_event(), None)["status"] == "reload_triggered"

        [entries] = self._metric_calls(index, "AutoScalingFailed")
        assert entries[0]["Dimensions"] == [{"Name": "Namespace", "Value": "test-ns"}]
        assert self._metric_calls(index, "ReloadFailed") == []

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_sweep_adds_scaling_to_services_it_leaves_unchanged(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        """The deploy-time sweep adds missing scaling even where the image is current (no restart)."""
        image = TestSweep.REUSED_TAG
        TestSweep._same_uri_everywhere(mock_ssm, mock_ecs, image, "ns1")
        TestSweep._running(mock_ecs, {"coa-dev-vkg-ns1": TestSweep.NEW_DIGEST})
        mock_autoscaling.describe_scalable_targets.return_value = {"ScalableTargets": []}
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)
        index.ecr = MagicMock()
        TestSweep._tag_points_at(index.ecr, TestSweep.NEW_DIGEST)

        _, runs = _run_sweep(index, {"sweep": True})

        assert runs == {"ns1": "unchanged"}
        mock_ecs.update_service.assert_not_called()
        assert mock_autoscaling.register_scalable_target.call_args.kwargs["ResourceId"] == "service/vkg/coa-dev-vkg-ns1"
        mock_autoscaling.put_scaling_policy.assert_called_once()

    SLR_NOT_READY = (
        "An error occurred (ValidationException) when calling the RegisterScalableTarget operation: "
        "Unable to assume IAM role: arn:aws:iam::111:role/aws-service-role/ecs.application-autoscaling.amazonaws.com/"
        "AWSServiceRoleForApplicationAutoScaling_ECSService"
    )

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_provision_retries_while_new_service_linked_role_propagates(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs
    ):
        """The registration that just created the role fails until IAM propagates it; a retry succeeds."""
        self._new_service(mock_ssm, mock_sd, mock_ecs)
        mock_autoscaling.register_scalable_target.side_effect = [Exception(self.SLR_NOT_READY), {}]
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")

        with patch.object(index.time, "sleep") as sleep:
            assert index.handler(_make_event(), None)["status"] == "provisioned"

        assert mock_autoscaling.register_scalable_target.call_count == 2
        sleep.assert_called_once_with(index._SLR_RETRY_DELAYS[0])
        mock_autoscaling.put_scaling_policy.assert_called_once()
        assert self._metric_calls(index, "AutoScalingFailed") == []

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_provision_gives_up_after_bounded_retries(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        self._new_service(mock_ssm, mock_sd, mock_ecs)
        mock_autoscaling.register_scalable_target.side_effect = Exception(self.SLR_NOT_READY)
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")

        with patch.object(index.time, "sleep") as sleep:
            assert index.handler(_make_event(), None)["status"] == "provisioned"

        assert mock_autoscaling.register_scalable_target.call_count == len(index._SLR_RETRY_DELAYS) + 1
        assert [c.args[0] for c in sleep.call_args_list] == list(index._SLR_RETRY_DELAYS)
        mock_autoscaling.put_scaling_policy.assert_not_called()
        assert self._metric_calls(index, "AutoScalingFailed")

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_provision_does_not_retry_other_registration_errors(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        """A missing permission will not fix itself: fail at once, without sleeping."""
        self._new_service(mock_ssm, mock_sd, mock_ecs)
        mock_autoscaling.register_scalable_target.side_effect = Exception(self.SLR_DENIED)
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)
        mock_ecs.update_service.side_effect = mock_ecs.exceptions.ServiceNotFoundException("not found")

        with patch.object(index.time, "sleep") as sleep:
            index.handler(_make_event(), None)

        mock_autoscaling.register_scalable_target.assert_called_once()
        sleep.assert_not_called()
        assert self._metric_calls(index, "AutoScalingFailed")

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_each_sweep_run_waits_for_the_role_at_most_once(self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs):
        """A role that never becomes assumable costs each namespace's run one retry budget.

        The sweep only dispatches, so the runs wait in their own invocations, side by side.
        """
        image = TestSweep.REUSED_TAG
        TestSweep._same_uri_everywhere(mock_ssm, mock_ecs, image, "ns1", "ns2", "ns3")
        TestSweep._running(mock_ecs, {f"coa-dev-vkg-ns{n}": TestSweep.NEW_DIGEST for n in (1, 2, 3)})
        mock_autoscaling.describe_scalable_targets.return_value = {"ScalableTargets": []}
        mock_autoscaling.register_scalable_target.side_effect = Exception(self.SLR_NOT_READY)
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)
        index.ecr = MagicMock()
        TestSweep._tag_points_at(index.ecr, TestSweep.NEW_DIGEST)

        with patch.object(index.time, "sleep") as sleep:
            sweep, runs = _run_sweep(index, {"sweep": True})

        assert sweep["dispatched"] == 3
        assert runs == {"ns1": "unchanged", "ns2": "unchanged", "ns3": "unchanged"}
        assert [c.args[0] for c in sleep.call_args_list] == list(index._SLR_RETRY_DELAYS) * 3
        assert mock_autoscaling.register_scalable_target.call_count == 3 * (len(index._SLR_RETRY_DELAYS) + 1)
        assert len(self._metric_calls(index, "AutoScalingFailed")) == 3

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    @patch("index.autoscaling")
    def test_a_second_registration_in_one_invocation_does_not_wait_again(
        self, mock_autoscaling, mock_ssm, mock_sd, mock_ecs, mock_s3
    ):
        """A delete lands while a deploy's reload runs: the scale-down's registration fails fast."""
        vkg = _StatefulVkg(mock_ecs, mock_s3, latest=SERVABLE_LATEST, desired=1, before_update=[_lands(EMPTIED_LATEST)])
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "img:same"}}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:same"}]}
        }
        mock_autoscaling.describe_scalable_targets.return_value = {"ScalableTargets": []}
        mock_autoscaling.register_scalable_target.side_effect = Exception(self.SLR_NOT_READY)
        index = self._load(mock_ssm, mock_sd, mock_ecs, mock_autoscaling)

        with patch.object(index.time, "sleep") as sleep:
            result = index.handler(_make_event(), None)

        assert result["status"] == "scaled_to_zero"
        assert vkg.desired == 0
        assert [c.args[0] for c in sleep.call_args_list] == list(index._SLR_RETRY_DELAYS)
        min_capacities = [c.kwargs["MinCapacity"] for c in mock_autoscaling.register_scalable_target.call_args_list]
        assert min_capacities == [1] * (len(index._SLR_RETRY_DELAYS) + 1) + [0]
        assert len(self._metric_calls(index, "AutoScalingFailed")) == 2


class TestPerNamespaceTaskRole:
    """The reload Lambda gives each namespace its own task role, scoped to
    ontologies/<ns>/latest/* and capped by a permissions boundary, so a task
    for one namespace cannot read another namespace's ontology artifacts."""

    ROLE_ARN = "arn:aws:iam::111:role/coa-dev-vkg-task-test-ns"
    # The template task role every revision ran as before each namespace had its own.
    SHARED_ROLE_ARN = "arn:aws:iam::111:role/coa-dev-VkgTaskDefTaskRoleShared"

    @staticmethod
    def _mock_iam():
        mock_iam = MagicMock()
        mock_iam.exceptions.EntityAlreadyExistsException = type("EntityAlreadyExistsException", (Exception,), {})
        role = {"Role": {"Arn": TestPerNamespaceTaskRole.ROLE_ARN}}
        mock_iam.create_role.return_value = role
        mock_iam.get_role.return_value = role
        return mock_iam

    @staticmethod
    def _load_for_new_image_reload(mock_ssm, mock_sd, mock_ecs):
        mock_ssm.get_parameter.return_value = {
            "Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-NEW"}
        }
        mock_ecs.describe_services.return_value = {"services": [{"taskDefinition": "arn:td:old"}]}
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg-OLD"}]}
        }
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:ns-rev2"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-1"}]}}

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        return index

    @staticmethod
    def _load_on_role(mock_ssm, mock_sd, mock_ecs, task_role_arn, desired=1):
        """A service on the SSM image whose revision runs as ``task_role_arn``.

        Its tasks run the digest the tag points at and were created after latest/ was
        written, so a sweep leaves the service alone when that role is its own.
        """
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": TestSweep.REUSED_TAG}}
        mock_ecs.describe_services.return_value = {
            "services": [{"taskDefinition": "arn:td:old", "desiredCount": desired}]
        }
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": TestSweep.REUSED_TAG}], "taskRoleArn": task_role_arn}
        }
        TestSweep._running(mock_ecs, {"coa-dev-vkg-test-ns": TestSweep.NEW_DIGEST})
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:migrated"}}
        index = TestSweep._load_index(mock_ssm, mock_sd, mock_ecs)
        TestSweep._tag_points_at(index.ecr, TestSweep.NEW_DIGEST)
        index.iam = TestPerNamespaceTaskRole._mock_iam()
        return index

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_registers_namespace_scoped_task_role_with_boundary(self, mock_ssm, mock_sd, mock_ecs):
        index = self._load_for_new_image_reload(mock_ssm, mock_sd, mock_ecs)
        mock_iam = self._mock_iam()
        index.iam = mock_iam

        result = index.handler(_make_event(namespace="test-ns"), None)
        assert result["status"] == "reload_triggered"

        # The role is created, trusting ECS tasks and carrying the mandatory boundary.
        mock_iam.create_role.assert_called_once()
        create_kwargs = mock_iam.create_role.call_args.kwargs
        assert create_kwargs["RoleName"] == "coa-dev-vkg-task-test-ns"
        assert create_kwargs["PermissionsBoundary"] == ENV["VKG_TASK_ROLE_BOUNDARY_ARN"]
        trust = json.loads(create_kwargs["AssumeRolePolicyDocument"])
        assert trust["Statement"][0]["Principal"]["Service"] == "ecs-tasks.amazonaws.com"

        # The inline policy reads only this namespace's current-version prefix.
        mock_iam.put_role_policy.assert_called_once()
        put_kwargs = mock_iam.put_role_policy.call_args.kwargs
        assert put_kwargs["RoleName"] == "coa-dev-vkg-task-test-ns"
        stmts = {s["Sid"]: s for s in json.loads(put_kwargs["PolicyDocument"])["Statement"]}
        assert stmts["OntologyObjectRead"]["Action"] == "s3:GetObject"
        assert stmts["OntologyObjectRead"]["Resource"] == "arn:aws:s3:::ontology-bucket/ontologies/test-ns/latest/*"
        assert stmts["OntologyBucketList"]["Action"] == "s3:ListBucket"
        assert stmts["OntologyBucketList"]["Resource"] == "arn:aws:s3:::ontology-bucket"
        assert stmts["OntologyBucketList"]["Condition"]["StringLike"]["s3:prefix"] == ["ontologies/test-ns/latest/*"]

        # The registered task definition runs under the per-namespace role.
        assert mock_ecs.register_task_definition.call_args.kwargs["taskRoleArn"] == self.ROLE_ARN

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_task_role_grants_no_read_under_another_namespace(self, mock_ssm, mock_sd, mock_ecs):
        """Exit criterion (d): from namespace A's task role, no object under ontologies/B/ is readable."""
        index = self._load_for_new_image_reload(mock_ssm, mock_sd, mock_ecs)
        index.iam = self._mock_iam()

        index.handler(_make_event(namespace="ns-a"), None)

        doc = json.loads(index.iam.put_role_policy.call_args.kwargs["PolicyDocument"])
        # Every granted object/list resource is confined to namespace A's own prefix
        # (or the bare bucket for the prefix-conditioned ListBucket). None reach ns-b.
        for stmt in doc["Statement"]:
            resources = stmt["Resource"] if isinstance(stmt["Resource"], list) else [stmt["Resource"]]
            for resource in resources:
                assert resource.endswith(":::ontology-bucket") or "/ontologies/ns-a/latest/" in resource
        assert "ontologies/ns-b/" not in json.dumps(doc)

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_existing_task_role_is_reused_and_policy_rewritten(self, mock_ssm, mock_sd, mock_ecs):
        index = self._load_for_new_image_reload(mock_ssm, mock_sd, mock_ecs)
        mock_iam = self._mock_iam()
        mock_iam.create_role.side_effect = mock_iam.exceptions.EntityAlreadyExistsException("exists")
        index.iam = mock_iam

        result = index.handler(_make_event(namespace="test-ns"), None)
        assert result["status"] == "reload_triggered"
        mock_iam.get_role.assert_called_once_with(RoleName="coa-dev-vkg-task-test-ns")
        # The inline policy is (re)written even when the role already existed.
        mock_iam.put_role_policy.assert_called_once()
        assert mock_ecs.register_task_definition.call_args.kwargs["taskRoleArn"] == self.ROLE_ARN

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_service_on_a_stale_role_is_migrated_without_an_image_change(self, mock_ssm, mock_sd, mock_ecs):
        """Rollout safety: a service whose task def still names the old shared role is
        re-registered onto its per-namespace role even though the image is current, so it
        stops depending on the shared role (which no longer reads the ontology bucket).
        Its tasks run the current digest and have loaded latest/: on its own role the
        sweep would leave it alone (test_a_service_on_its_own_role_keeps_its_revision)."""
        index = self._load_on_role(mock_ssm, mock_sd, mock_ecs, self.SHARED_ROLE_ARN)

        result = index.handler({"sweep_namespace": "test-ns"}, None)

        assert result["status"] == "reload_triggered"
        mock_ecs.register_task_definition.assert_called_once()
        assert mock_ecs.register_task_definition.call_args.kwargs["taskRoleArn"] == self.ROLE_ARN
        assert mock_ecs.update_service.call_args.kwargs["taskDefinition"] == "arn:td:migrated"

    @pytest.mark.parametrize(
        ("sweep", "desired"),
        [
            pytest.param(False, 1, id="deploy-event"),
            pytest.param(False, 0, id="deploy-event-at-zero"),
            pytest.param(True, 0, id="sweep-at-zero"),
        ],
    )
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_restart_on_the_same_image_moves_a_shared_role_service_to_its_own(
        self, mock_ssm, mock_sd, mock_ecs, sweep, desired
    ):
        """A deploy event and a scale-up from zero restart a service without a new image.
        On the shared role they first register a revision that runs as the namespace's
        own role, so no task starts from the shared-role revision."""
        index = self._load_on_role(mock_ssm, mock_sd, mock_ecs, self.SHARED_ROLE_ARN, desired=desired)

        result = index.handler({"sweep_namespace": "test-ns"} if sweep else _make_event(), None)

        assert result["status"] == "reload_triggered"
        assert mock_ecs.register_task_definition.call_args.kwargs["taskRoleArn"] == self.ROLE_ARN
        mock_ecs.update_service.assert_called_once_with(
            cluster=ENV["CLUSTER_ARN"],
            service="coa-dev-vkg-test-ns",
            taskDefinition="arn:td:migrated",
            forceNewDeployment=True,
            deploymentConfiguration=index._DEPLOY_CONFIG,
            **({"desiredCount": 1} if desired == 0 else {}),
        )

    @pytest.mark.parametrize(
        ("sweep", "status"),
        [pytest.param(True, "unchanged", id="sweep"), pytest.param(False, "reload_triggered", id="deploy-event")],
    )
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_service_on_its_own_role_keeps_its_revision(self, mock_ssm, mock_sd, mock_ecs, sweep, status):
        """The namespace's own role is current: a sweep leaves the service alone and a deploy
        event restarts the same revision. Neither registers a revision or touches IAM."""
        index = self._load_on_role(mock_ssm, mock_sd, mock_ecs, self.ROLE_ARN)

        result = index.handler({"sweep_namespace": "test-ns"} if sweep else _make_event(), None)

        assert result["status"] == status
        mock_ecs.register_task_definition.assert_not_called()
        index.iam.create_role.assert_not_called()
        index.iam.put_role_policy.assert_not_called()
        if sweep:
            mock_ecs.update_service.assert_not_called()
        else:
            mock_ecs.update_service.assert_called_once_with(
                cluster=ENV["CLUSTER_ARN"],
                service="coa-dev-vkg-test-ns",
                forceNewDeployment=True,
                deploymentConfiguration=index._DEPLOY_CONFIG,
            )

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_reload_fails_closed_when_create_role_is_denied(self, mock_ssm, mock_sd, mock_ecs):
        """iam:CreateRole denied (e.g. the boundary condition does not match, or the
        role name is outside the granted prefix): the reload fails closed — no task
        definition is registered, the service is not touched, and ReloadFailed fires.
        _ensure_task_role is on the critical path of every registration (index.py)."""
        index = self._load_for_new_image_reload(mock_ssm, mock_sd, mock_ecs)
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_iam = self._mock_iam()
        mock_iam.create_role.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "boundary condition does not match"}}, "CreateRole"
        )
        index.iam = mock_iam

        with pytest.raises(ClientError):
            index.handler(_make_event(namespace="test-ns"), None)

        mock_ecs.register_task_definition.assert_not_called()
        mock_ecs.update_service.assert_not_called()
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_reload_fails_closed_when_put_role_policy_is_denied(self, mock_ssm, mock_sd, mock_ecs):
        """The role was created but its scoped inline policy cannot be written: the
        reload still fails closed rather than registering a task def with a role that
        has no ontology grant (or a stale one)."""
        index = self._load_for_new_image_reload(mock_ssm, mock_sd, mock_ecs)
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_iam = self._mock_iam()
        mock_iam.put_role_policy.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "PutRolePolicy denied"}}, "PutRolePolicy"
        )
        index.iam = mock_iam

        with pytest.raises(ClientError):
            index.handler(_make_event(namespace="test-ns"), None)

        mock_ecs.register_task_definition.assert_not_called()
        mock_ecs.update_service.assert_not_called()
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_provision_fails_closed_when_create_role_is_denied(self, mock_ssm, mock_sd, mock_ecs):
        """On the provision path the same denial returns a register_task_definition
        failure, emits ReloadFailed, and never creates the ECS service onto a role
        that could not be scoped."""
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg"}}
        mock_ecs.describe_services.return_value = {"services": []}  # no ACTIVE service -> provision path
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        mock_iam = self._mock_iam()
        mock_iam.create_role.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "boundary condition does not match"}}, "CreateRole"
        )
        index.iam = mock_iam

        result = index.handler(_make_event(namespace="test-ns"), None)

        assert result["status"] == "failed"
        assert "register_task_definition failed" in result["reason"]
        mock_ecs.register_task_definition.assert_not_called()
        mock_ecs.create_service.assert_not_called()
        metrics = [c.kwargs["MetricData"][0]["MetricName"] for c in index.cloudwatch.put_metric_data.call_args_list]
        assert "ReloadFailed" in metrics

    @pytest.mark.parametrize("race", [pytest.param(False, id="provision"), pytest.param(True, id="provision-race")])
    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_a_provisioned_service_runs_as_the_namespace_role(self, mock_ssm, mock_sd, mock_ecs, race):
        """A new namespace's first revision runs as its own role, and the service is created
        on it. When another invocation created the service first, the update that follows
        puts that revision on the service instead."""
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.exceptions.InvalidParameterException = type("InvalidParameterException", (Exception,), {})
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "111.dkr.ecr.us-west-2.amazonaws.com/scl:vkg"}}
        mock_ecs.describe_services.return_value = {"services": []}  # no ACTIVE service -> provision path
        mock_ecs.register_task_definition.return_value = {"taskDefinition": {"taskDefinitionArn": "arn:td:ns-rev1"}}
        mock_ecs.update_service.return_value = {"service": {"deployments": [{"id": "deploy-1"}]}}
        if race:
            mock_ecs.create_service.side_effect = mock_ecs.exceptions.InvalidParameterException(
                "Creation of service was not idempotent."
            )
        mock_sd.create_service.return_value = {"Service": {"Arn": "arn:sd:svc"}}
        mock_sd.exceptions.ServiceAlreadyExists = type("ServiceAlreadyExists", (Exception,), {})

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs
        index.sd = mock_sd
        index.ssm = mock_ssm
        index.iam = self._mock_iam()

        result = index.handler(_make_event(namespace="test-ns"), None)

        assert result["status"] == ("reload_triggered" if race else "provisioned")
        assert index.iam.create_role.call_args.kwargs["RoleName"] == "coa-dev-vkg-task-test-ns"
        mock_ecs.register_task_definition.assert_called_once()
        assert mock_ecs.register_task_definition.call_args.kwargs["taskRoleArn"] == self.ROLE_ARN
        assert mock_ecs.create_service.call_args.kwargs["taskDefinition"] == "arn:td:ns-rev1"
        if race:
            assert mock_ecs.update_service.call_args.kwargs["taskDefinition"] == "arn:td:ns-rev1"
        else:
            mock_ecs.update_service.assert_not_called()

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    def test_get_current_service_state_surfaces_the_task_role_arn(self, mock_ecs):
        """_get_current_service_state returns the running task definition's taskRoleArn so a
        reload can tell whether a service is already on its own per-namespace role.
        On the shared-role baseline this value was never surfaced."""
        mock_ecs.exceptions.ServiceNotFoundException = type("ServiceNotFoundException", (Exception,), {})
        mock_ecs.exceptions.ServiceNotActiveException = type("ServiceNotActiveException", (Exception,), {})
        mock_ecs.describe_services.return_value = {
            "services": [{"taskDefinition": "arn:td:1", "status": "ACTIVE", "desiredCount": 1, "deployments": []}]
        }
        mock_ecs.describe_task_definition.return_value = {
            "taskDefinition": {"containerDefinitions": [{"image": "img:1"}], "taskRoleArn": self.ROLE_ARN}
        }

        import importlib

        import index

        importlib.reload(index)
        index.ecs = mock_ecs

        task_def_arn, image, task_role_arn, desired_count, _deployed = index._get_current_service_state(
            ENV["CLUSTER_ARN"], "coa-dev-vkg-test-ns"
        )
        assert task_def_arn == "arn:td:1"
        assert image == "img:1"
        assert task_role_arn == self.ROLE_ARN
        assert desired_count == 1

    @patch.dict(os.environ, ENV)
    @patch("index.ecs")
    @patch("index.sd")
    @patch("index.ssm")
    def test_service_on_a_path_qualified_foreign_role_is_migrated(self, mock_ssm, mock_sd, mock_ecs):
        """rpartition('/') must extract the role name from a path-qualified ARN so a
        service on another namespace's role is detected as stale and re-registered
        even though the image is unchanged. A regression in that comparison would
        either leak the foreign role here or re-register every current service."""
        # Another namespace's role, behind an IAM path: rpartition keeps the name.
        foreign_role = "arn:aws:iam::111:role/some/path/coa-dev-vkg-task-OTHER-ns"
        index = self._load_on_role(mock_ssm, mock_sd, mock_ecs, foreign_role)

        result = index.handler({"sweep_namespace": "test-ns"}, None)

        assert result["status"] == "reload_triggered"
        mock_ecs.register_task_definition.assert_called_once()
        assert mock_ecs.register_task_definition.call_args.kwargs["taskRoleArn"] == self.ROLE_ARN

    @patch.dict(os.environ, ENV)
    def test_task_role_name_matches_teardown_format_for_prefixed_and_empty(self):
        """The reload Lambda builds the role name the same way control-plane teardown
        does. Both branches are pinned here and in test_vkg_lifecycle so the create
        side and the delete side cannot drift apart (including the empty-prefix case)."""
        import importlib

        import index

        importlib.reload(index)
        assert index._vkg_task_role_name("coa-dev", "ns-1") == "coa-dev-vkg-task-ns-1"
        assert index._vkg_task_role_name("", "ns-1") == "vkg-task-ns-1"
