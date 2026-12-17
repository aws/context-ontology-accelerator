#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

# CDK_DOCKER wrapper used by deploy.sh: runs the real container engine (SCL_CDK_DOCKER_REAL), retrying
# `login` and `push`. Every other command is passed straight through.
#
# Both are safe to repeat: a login stores the same token again, and a push skips the layers the registry
# already has. A push can lose its connection mid-upload ("write: broken pipe"), and cdk does not retry
# it, so one failed image fails the whole deploy. Parallel logins can also collide in a keychain
# credential helper (macOS error -25299, "item already exists"); a retry is expected to absorb that,
# but it has not yet been seen working with SCL_ASSET_BUILD_CONCURRENCY above 1.
#
# SCL_CDK_DOCKER_ATTEMPTS (default 5) bounds the attempts. Between them it waits a random 0.5-2 s times the
# attempt number, so two colliding logins do not retry in step.
set -uo pipefail

real="${SCL_CDK_DOCKER_REAL:-docker}"
# cdk puts `--config <dir>` before the command when it has set up registry credentials of its own.
case "${1:-}" in
  --config) command_name="${3:-}" ;;
  --config=*) command_name="${2:-}" ;;
  *) command_name="${1:-}" ;;
esac

if [[ "$(basename -- "$real")" == "cdk-docker-retry.sh" ]]; then
  echo "cdk-docker-retry: SCL_CDK_DOCKER_REAL names this wrapper; set it to the container engine" >&2
  exit 2
fi

if [[ "$command_name" != "login" && "$command_name" != "push" ]]; then
  exec "$real" "$@"
fi

attempts="${SCL_CDK_DOCKER_ATTEMPTS:-5}"
[[ "$attempts" =~ ^[1-9][0-9]*$ ]] || {
  echo "cdk-docker-retry: SCL_CDK_DOCKER_ATTEMPTS must be a positive integer (got '$attempts')" >&2
  exit 2
}

# stdin can be read only once, so `login --password-stdin` keeps the token in memory for each attempt.
replay_stdin=false
if [[ "$command_name" == "login" && ( " $* " == *" --password-stdin "* || " $* " == *" --password-stdin="* ) ]]; then
  replay_stdin=true
  token=$(cat)
fi

attempt=1
while true; do
  if $replay_stdin; then
    printf '%s' "$token" | "$real" "$@"
    rc=${PIPESTATUS[1]}
  else
    "$real" "$@"
    rc=$?
  fi
  [[ $rc -eq 0 ]] && exit 0
  if [[ $rc -eq 126 || $rc -eq 127 ]]; then
    echo "cdk-docker-retry: $real could not be run (exit $rc), not retrying" >&2
    exit "$rc"
  fi
  # Above 128 the engine was stopped by a signal (130 for Ctrl-C): cdk has given up, so stop too.
  if ((rc > 128)); then
    exit "$rc"
  fi
  if ((attempt >= attempts)); then
    echo "cdk-docker-retry: $command_name failed after $attempt attempts (exit $rc)" >&2
    exit "$rc"
  fi
  wait_ms=$(((RANDOM % 1500 + 500) * attempt))
  echo "cdk-docker-retry: $command_name failed (exit $rc), attempt $attempt of $attempts; retrying in ${wait_ms} ms" >&2
  sleep "$((wait_ms / 1000)).$(printf '%03d' $((wait_ms % 1000)))"
  attempt=$((attempt + 1))
done
