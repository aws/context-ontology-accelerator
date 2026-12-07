// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

export interface Section {
  readonly level: number
  /** The heading line as written, e.g. `## Settings`. */
  readonly heading: string
  /** The markdown between this heading and the next one that starts a section. */
  body: string
  readonly children: Section[]
}

export interface ParsedSections {
  /** The markdown before the first section (the page title and its lead-in). */
  intro: string
  sections: Section[]
}

/**
 * Split markdown into nested sections at the heading `levels` given (for example `[2]`, or `[2, 3]` to nest
 * each `###` under its `##`). A heading inside a fenced code block does not start a section. Joining the
 * intro, every heading and every body in order gives the input back. Kept free of imports so a plain
 * `node --test` can load it.
 */
export function parseSections(md: string, levels: readonly number[]): ParsedSections {
  const intro: string[] = []
  const roots: Section[] = []
  const stack: Section[] = []
  const bodies = new Map<Section, string[]>()
  let fence = ''
  for (const line of md.split('\n')) {
    const marker = /^\s*(```+|~~~+)/.exec(line)
    if (marker) {
      if (!fence) fence = marker[1][0]
      else if (marker[1][0] === fence) fence = ''
    }
    const heading = fence ? null : /^(#{1,6}) \S/.exec(line)
    const level = heading ? heading[1].length : 0
    if (heading && levels.includes(level)) {
      while (stack.length && stack[stack.length - 1].level >= level) stack.pop()
      const section: Section = { level, heading: line, body: '', children: [] }
      bodies.set(section, [])
      if (stack.length) stack[stack.length - 1].children.push(section)
      else roots.push(section)
      stack.push(section)
      continue
    }
    const current = stack[stack.length - 1]
    if (current) bodies.get(current)?.push(line)
    else intro.push(line)
  }
  for (const [section, lines] of bodies) section.body = lines.join('\n')
  return { intro: intro.join('\n'), sections: roots }
}
