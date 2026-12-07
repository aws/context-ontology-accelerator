// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The path under content/ that `href` names, resolved against the page at `fromPath`
 * (`guide.md` and `../rules.md` from `workflow-agents/runbook.md`), with any `#fragment` dropped.
 * Kept free of imports so a plain `node --test` can load it.
 */
export function resolvePagePath(href: string, fromPath = ''): string {
  const target = href.split('#')[0]
  const parts = fromPath.split('/').slice(0, -1)
  for (const segment of target.split('/')) {
    if (segment === '..') parts.pop()
    else if (segment !== '.' && segment !== '') parts.push(segment)
  }
  return parts.join('/')
}
