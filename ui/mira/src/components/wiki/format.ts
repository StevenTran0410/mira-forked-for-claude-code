import { useSyncExternalStore } from "react"

import type { Book, BookPage, Evidence } from "@/lib/api/knowledge"

export type Repo = Pick<Book, "platform" | "owner" | "repo" | "commit">

export const shortCommit = (commit: string) => commit.slice(0, 7) || "unknown"

export function sourceUrl(repo: Repo, evidence: Evidence): string {
  // A moving ref would point at other lines than the ones quoted.
  if (repo.platform !== "github" || !/^[0-9a-f]{7,64}$/.test(repo.commit))
    return ""
  const encode = (path: string) =>
    path.split("/").map(encodeURIComponent).join("/")
  const end = Math.max(evidence.end, evidence.start)
  const lines = evidence.start ? `#L${evidence.start}-L${end}` : ""
  return `https://github.com/${encode(repo.owner)}/${encode(repo.repo)}/blob/${repo.commit}/${encode(evidence.path)}${lines}`
}

export interface PageEntry {
  number: string
  depth: number
  page: BookPage
}

/** Depth-first tree order with numbers such as "2.1", as in the Markdown export. */
export function numberPages(pages: BookPage[]): PageEntry[] {
  const ordered = [...pages].sort((a, b) => a.order - b.order)
  const slugs = new Set(ordered.map((p) => p.slug))
  const result: PageEntry[] = []
  const seen = new Set<BookPage>()
  const walk = (parent: string, prefix: string, depth: number) => {
    const children = ordered.filter(
      (p) => !seen.has(p) && (slugs.has(p.parent) ? p.parent : "") === parent
    )
    children.forEach((page, i) => {
      seen.add(page)
      const number = `${prefix}${i + 1}`
      result.push({ number, depth, page })
      walk(page.slug, `${number}.`, depth + 1)
    })
  }
  walk("", "", 0)
  // Pages in a parent cycle are still listed.
  for (const page of ordered)
    if (!seen.has(page))
      result.push({ number: String(result.length + 1), depth: 0, page })
  return result
}

const isDark = () => document.documentElement.classList.contains("dark")

const watchTheme = (changed: () => void) => {
  const observer = new MutationObserver(changed)
  observer.observe(document.documentElement, { attributeFilter: ["class"] })
  return () => observer.disconnect()
}

/** The theme actually applied, including "system". */
export const useIsDark = () => useSyncExternalStore(watchTheme, isDark)

export const sourceKey = (e: Evidence) => `${e.path}:${e.start}:${e.end}`

/** Each distinct source of a section once, in reading order. */
export function uniqueSources(evidence: Evidence[]): Evidence[] {
  return [...new Map(evidence.map((e) => [sourceKey(e), e])).values()]
}
