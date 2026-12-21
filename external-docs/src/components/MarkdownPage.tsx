// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useRef, useState, useCallback, isValidElement } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { pages, type PageId } from '../pages'
import { resolvePagePath } from '../utils/pageLinks'
import { parseSections, type Section } from '../utils/sections'
import { slugify } from '../utils/slugify'

// Map each page's path under content/ to its hash route page ID. A link is resolved against the folder of the
// page it is on, so `guide.md` from workflow-agents/runbook.md and `../rules.md` from it both find their page.
const mdFileToPageId: Record<string, PageId> = {
  'architecture.md': 'architecture',
  'deploying.md': 'deploying',
  'deploying-private.md': 'deploying-private',
  'private-mode-setup-guide.md': 'private-mode-setup-guide',
  'namespaces.md': 'namespaces',
  'authentication-setup.md': 'authentication-setup',
  'role-permission-management.md': 'role-permissions',
  'agent-access.md': 'agent-access',
  'workflow-agents/index.md': 'workflow-agents',
  'workflow-agents/guide.md': 'workflow-agents-guide',
  'workflow-agents/tutorial.md': 'workflow-agents-tutorial',
  'workflow-agents/cookbook.md': 'workflow-agents-cookbook',
  'workflow-agents/reference.md': 'workflow-agents-reference',
  'workflow-agents/runbook.md': 'workflow-agents-runbook',
  'cedar-policy-authoring.md': 'cedar-policies',
  'sources.md': 'sources',
  'index.md': 'sources',
  'cross-account-sources.md': 'cross-account-sources',
  'custom-connector-sources.md': 'custom-connector-sources',
  'databricks-sources.md': 'databricks-sources',
  'ontologies.md': 'ontologies',
  'rules.md': 'rules',
  'metrics.md': 'metrics',
  'coa-native.md': 'coa-native',
  'ossie-fragment-metrics.md': 'ossie-fragment-metrics',
  'cross-network-connectivity.md': 'cross-network-connectivity',
  'serve.md': 'serve',
  'asking-questions.md': 'asking-questions',
  'getting-started.md': 'getting-started',
  'package-guide.md': 'package-guide',
  'smithy-codegen.md': 'smithy-codegen'
}

// Pages whose sections fold: the heading levels that start a section, and the levels that start closed.
// The tool reference is 2,000 lines of per-agent sections, so those start closed; the rest start open.
const COLLAPSIBLE_PAGES: Partial<Record<PageId, { levels: number[]; closed: number[] }>> = {
  'workflow-agents-guide': { levels: [2], closed: [] },
  'workflow-agents-tutorial': { levels: [2], closed: [] },
  'workflow-agents-cookbook': { levels: [2], closed: [] },
  'workflow-agents-reference': { levels: [2, 3], closed: [3] },
  'workflow-agents-runbook': { levels: [2], closed: [] },
}

// Open every folded section around `el`, so a link to something inside one can scroll to it.
function openAround(el: HTMLElement): void {
  for (let d = el.closest('details'); d; d = d.parentElement?.closest('details') ?? null) d.open = true
}

// Load mermaid lazily to avoid blocking initial render
let mermaidPromise: Promise<typeof import('mermaid')> | null = null
function getMermaid() {
  if (!mermaidPromise) {
    mermaidPromise = import('mermaid').then((mod) => {
      mod.default.initialize({
        startOnLoad: false,
        theme: 'default',
        securityLevel: 'strict',
      })
      return mod
    })
  }
  return mermaidPromise!
}

interface MarkdownPageProps {
  content: string
  /** The page being shown, so its relative links resolve against its own folder. */
  pageId?: PageId
}

// Convert MkDocs admonition syntax to blockquotes that react-markdown renders
// !!! type "title"\n    content  →  > **Type: title**\n> content
function preprocessAdmonitions(md: string): string {
  return md.replace(
    /^!!! (\w+)(?: "([^"]*)")?\s*\n((?:    .+\n?)*)/gm,
    (_match, type: string, title: string | undefined, body: string) => {
      const label = type.charAt(0).toUpperCase() + type.slice(1)
      const heading = title ? `**${label}: ${title}**` : `**${label}**`
      const lines = body
        .split('\n')
        .map((line) => `> ${line.replace(/^    /, '')}`)
        .join('\n')
      return `> ${heading}\n>\n${lines}`
    },
  )
}

function Mermaid({ chart }: { chart: string }): React.JSX.Element {
  const containerRef = useRef<HTMLDivElement>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const el = containerRef.current
    if (!el) return

    let cancelled = false
    const id = `mermaid-${Math.random().toString(36).slice(2, 9)}`

    getMermaid()
      .then((mod) => mod.default.render(id, chart))
      .then(({ svg }) => {
        if (!cancelled && el) {
          // SVG is from mermaid.render() with our own committed markdown as input.
          // No user-supplied content reaches here, so innerHTML is safe.
          el.innerHTML = svg
        }
      })
      .catch(() => {
        if (!cancelled) setError(chart)
      })

    return () => {
      cancelled = true
    }
  }, [chart])

  if (error) {
    return <pre className="text-sm bg-gray-100 p-4 rounded overflow-x-auto"><code>{error}</code></pre>
  }
  return <div ref={containerRef} className="mermaid-diagram my-4 flex justify-center [&_svg]:max-w-full" />
}

// Each page's own path, for resolving its relative links (the first path listed for an ID wins).
const pageIdToPath: Partial<Record<PageId, string>> = {}
for (const [path, id] of Object.entries(mdFileToPageId)) pageIdToPath[id] ??= path

/** `href` (a path to a .md file, relative to the page at `fromPath`) as a hash route, or unchanged. */
function resolveHref(href: string, fromPath = ''): string {
  const pageId = mdFileToPageId[resolvePagePath(href, fromPath)]
  if (pageId && pageId in pages) {
    return `#/${pageId}`
  }
  return href
}

/**
 * Flatten a heading's children to plain text so it can be slugified.
 *
 * Headings are not always a bare string — `### A.3 Quotas` is, but anything
 * containing inline code or emphasis arrives as an array of nodes.
 */
function childrenToText(children: React.ReactNode): string {
  if (typeof children === 'string') return children
  if (typeof children === 'number') return String(children)
  if (Array.isArray(children)) return children.map(childrenToText).join('')
  if (isValidElement<{ children?: React.ReactNode }>(children)) {
    return childrenToText(children.props.children)
  }
  return ''
}

export function MarkdownPage({ content, pageId }: MarkdownPageProps): React.JSX.Element {
  const articleRef = useRef<HTMLElement>(null)
  const fromPath = pageId ? (pageIdToPath[pageId] ?? '') : ''
  const renderCode = useCallback(
    (props: { className?: string; children?: React.ReactNode }) => {
      const match = /language-mermaid/.exec(props.className ?? '')
      if (match) {
        const chart = String(props.children).replace(/\n$/, '')
        return <Mermaid chart={chart} />
      }
      return <code className={props.className}>{props.children}</code>
    },
    [],
  )

  const renderLink = useCallback(
    (props: { href?: string; children?: React.ReactNode }) => {
      const href = props.href ?? ''
      if (href.endsWith('.md') || href.includes('.md#') || href.includes('.md)')) {
        const resolved = resolveHref(href, fromPath)
        return <a href={resolved}>{props.children}</a>
      }
      // Same-page anchor (e.g. `[Appendix A](#appendix-a-...)`). Scroll directly
      // instead of letting the browser change the hash: the app routes off
      // `window.location.hash`, so an unrecognised fragment would fall through
      // to the home tab — which is what these links used to do. Always
      // preventDefault, so a stale anchor is a no-op rather than a jump home.
      //
      // `#/...` is excluded deliberately — that is the app's own route format
      // (see `resolveHref` and `getTabFromHash`), so those must reach the router.
      if (href.startsWith('#') && !href.startsWith('#/')) {
        return (
          <a
            href={href}
            onClick={(event) => {
              event.preventDefault()
              const target = document.getElementById(href.slice(1))
              if (!target) return
              openAround(target)
              target.scrollIntoView({ behavior: 'smooth', block: 'start' })
            }}
          >
            {props.children}
          </a>
        )
      }
      return (
        <a href={href} target="_blank" rel="noopener noreferrer">
          {props.children}
        </a>
      )
    },
    [fromPath],
  )

  const components = {
    code: renderCode,
    a: renderLink,
    // The markdown is authored for MkDocs, which auto-generates heading
    // ids for its in-page links. react-markdown does not, so add them
    // here — without these, every `](#...)` link in content/ has no
    // target to scroll to.
    h2: ({ children }: { children?: React.ReactNode }) => <h2 id={slugify(childrenToText(children))}>{children}</h2>,
    h3: ({ children }: { children?: React.ReactNode }) => <h3 id={slugify(childrenToText(children))}>{children}</h3>,
    h4: ({ children }: { children?: React.ReactNode }) => <h4 id={slugify(childrenToText(children))}>{children}</h4>,
  }
  // Pages carry HTML comments (the generated-block markers); without skipHtml they show as text.
  const render = (md: string): React.JSX.Element => (
    <Markdown remarkPlugins={[remarkGfm]} skipHtml components={components}>
      {md}
    </Markdown>
  )

  const fold = pageId ? COLLAPSIBLE_PAGES[pageId] : undefined
  if (!fold) return <article className="prose max-w-none">{render(preprocessAdmonitions(content))}</article>

  const { intro, sections } = parseSections(preprocessAdmonitions(content), fold.levels)
  const renderSection = (section: Section, index: number): React.JSX.Element => (
    <details key={`${index}-${section.heading}`} className="doc-section" open={!fold.closed.includes(section.level)}>
      <summary>{render(section.heading)}</summary>
      {section.body.trim() && render(section.body)}
      {section.children.map(renderSection)}
    </details>
  )
  const setAll = (open: boolean): void => {
    for (const d of articleRef.current?.querySelectorAll('details') ?? []) d.open = open
  }
  return (
    <article className="prose max-w-none" key={pageId} ref={articleRef}>
      {render(intro)}
      <p className="doc-section-controls">
        <button type="button" onClick={() => setAll(true)}>Expand all</button>
        {' · '}
        <button type="button" onClick={() => setAll(false)}>Collapse all</button>
      </p>
      {sections.map(renderSection)}
    </article>
  )
}
