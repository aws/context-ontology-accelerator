# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# shellcheck shell=bash

# coa_cdk_env_refused <allowed name>... prints the first name, in sorted order, that starts with CDK in
# the environment this shell's children get and is not one of the allowed names, or nothing when there is
# none. The CDK CLI a script runs reads each such name as one of its options (yargs .env("CDK"):
# CDK_REGION is --region, CDK-BUILD is --build). The names come from a child, not from compgen -e: bash
# 4.1 and later pass on a name that is not an identifier without keeping it as a variable, so compgen -e
# does not list it. A name with a character outside printable ASCII, a space included, comes as its JSON,
# so that it stays one line and shows what it is.
#
# The child is the interpreter that the python3 file on PATH runs (a shell function of that name is not
# looked at): asked for its sys.executable through that file, a shim or a wrapper included, then run
# directly with -I -S once that path is an executable file (ELF or Mach-O). What stands in front of it,
# a shell that drops a name that is not an identifier (zsh, dash) among them, cannot then hand the check
# another environment than this shell hands its children, and a shim that passes everything on (pyenv's,
# asdf's) is no reason to stop. The PATH it runs with, the operator's environment, is trusted.
#
# Nothing counts as checked unless the check says so. It gets a nonce made for this run and, once it has
# gone through every name and found none to refuse, prints "pass <nonce>"; only that line, byte for byte,
# with status 0, is a pass. One line that starts with CDK or "CDK, with status 0, is taken as the name to
# refuse, as the check prints it, and the callers stop on it. Anything else (no output, several lines,
# another nonce, another line) or another status fails the call, as does an interpreter it cannot find or
# run: it says why and prints nothing. It cannot see a variable that a launcher adds only when it runs cdk
# (a mise shim's [env], an npm script-shell's start-up file).
# Used by scripts/destroy.sh and infra/scripts/deploy-env.sh, each with its own allowed names.
coa_cdk_env_refused() {
  local python interpreter magic nonce out status
  python="$(type -P python3)" || { echo "python3 is not on PATH" >&2; return 1; }
  interpreter="$("$python" -I -S -c 'import sys; print(sys.executable)')" ||
    { printf 'python3 on PATH (%s) did not say which interpreter it runs\n' "$python" >&2; return 1; }
  case "$interpreter" in
    /*) magic="$(head -c 4 "$interpreter" 2>/dev/null | od -An -tx1 | tr -d ' \n')" ;;
    *) magic="" ;;
  esac
  case "$magic" in
    7f454c46 | cffaedfe | cefaedfe | feedfacf | feedface | cafebabe | cafebabf) ;;
    *)
      printf "the interpreter that python3 on PATH (%s) runs, '%s', is not an executable file, so the check of\n" \
        "$python" "$interpreter" >&2
      echo "  the CDK names has nothing to run directly. Put a python3 that runs an installed interpreter first on PATH" >&2
      echo "  (a virtualenv's bin, say)." >&2
      return 1 ;;
  esac
  nonce="$(od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n')" || nonce=""
  [ "${#nonce}" -eq 32 ] || { echo "could not read a nonce for the check of the CDK names from /dev/urandom" >&2; return 1; }
  # A NUL byte, which command substitution would drop, becomes a line break, which no verdict has; the "/<status>"
  # after the output keeps a line break at its end in what is compared. set +e: a shell in POSIX mode hands -e
  # on to a command substitution, which would end before the status is printed.
  out="$(set +e
    "$interpreter" -I -S -c '
import json, os, sys
nonce, allowed = sys.argv[1], set(sys.argv[2:])
for name in sorted(os.environ):
    if name.startswith("CDK") and name not in allowed:
        sys.stdout.write(name if all("!" <= c <= "~" for c in name) else json.dumps(name))
        break
else:
    sys.stdout.write("pass " + nonce)' "$nonce" "$@" | LC_ALL=C tr '\000' '\n'
    printf '/%s' "${PIPESTATUS[0]}")"
  status="${out##*/}"
  out="${out%/*}"
  if [ "$status" != 0 ]; then
    printf "the check of the CDK names, run with '%s', ended with status %s\n" "$interpreter" "$status" >&2
    return 1
  fi
  [ "$out" != "pass $nonce" ] || return 0
  case "$out" in
    *$'\n'*) ;;
    CDK* | '"CDK'*) printf '%s' "$out"; return 0 ;;
  esac
  printf "the check of the CDK names, run with '%s', did not report that it finished, so nothing counts as checked\n" \
    "$interpreter" >&2
  return 1
}
