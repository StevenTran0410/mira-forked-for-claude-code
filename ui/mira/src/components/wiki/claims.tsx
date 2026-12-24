import {
  CircleDashed,
  ExternalLink,
  History,
  Quote,
  ShieldCheck,
  Check,
  X,
} from "lucide-react"
import { Popover } from "radix-ui"
import { useState, type ReactNode } from "react"

import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import type { Book, ClaimStatus, Evidence } from "@/lib/api/knowledge"
import { cn } from "@/lib/utils"

import { shortCommit, sourceKey, sourceUrl, uniqueSources } from "./format"

/** Text with `backticked` names set as code. Everything else stays plain text. */
export function RichText({ text }: { text: string }) {
  const parts: ReactNode[] = []
  let end = 0
  for (const match of text.matchAll(/(`+)(.+?)\1/g)) {
    parts.push(text.slice(end, match.index))
    parts.push(
      <code
        key={match.index}
        className="rounded bg-muted px-1 py-0.5 font-mono text-[0.875em] wrap-anywhere"
      >
        {match[2]}
      </code>
    )
    end = match.index + match[0].length
  }
  parts.push(text.slice(end))
  return <>{parts}</>
}

const STATUS = {
  proven: {
    icon: ShieldCheck,
    label: "Proven",
    help: "Code decided this from the source.",
    color: "text-emerald-700 dark:text-emerald-400",
  },
  supported: {
    icon: Check,
    label: "Supported",
    help: "The quoted code exists and a second model agreed with the statement.",
    color: "text-sky-700 dark:text-sky-400",
  },
  quoted: {
    icon: Quote,
    label: "Quoted",
    help: "The quoted code exists, but it does not prove the whole statement.",
    color: "text-muted-foreground",
  },
  unchecked: {
    icon: CircleDashed,
    label: "Unchecked",
    help: "Orientation text that was not checked against the source.",
    color: "text-muted-foreground",
  },
  stale: {
    icon: History,
    label: "Stale",
    help: "The source changed after this was written.",
    color: "text-amber-700 dark:text-amber-400",
  },
  rejected: {
    icon: X,
    label: "Rejected",
    help: "The check against the source failed.",
    color: "text-destructive",
  },
} as const

export function StatusMark({
  status,
  reason,
}: {
  status: ClaimStatus
  reason?: string
}) {
  const [open, setOpen] = useState(false)
  const { icon: Icon, label, help, color } = STATUS[status]
  const text = `${label}. ${help}${reason ? ` ${reason}` : ""}`
  return (
    <Tooltip open={open} onOpenChange={setOpen}>
      <TooltipTrigger
        aria-label={text}
        // A tap has no hover; keep the explanation open instead of closing it.
        onClick={(e) => {
          e.preventDefault()
          setOpen(true)
        }}
        className={cn(
          "ml-1 inline-flex size-5 cursor-help items-center justify-center rounded align-text-bottom focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
          color
        )}
      >
        <Icon aria-hidden className="size-3.5" />
      </TooltipTrigger>
      <TooltipContent>{text}</TooltipContent>
    </Tooltip>
  )
}

type Repo = Pick<Book, "platform" | "owner" | "repo" | "commit">

/** Small numbers behind a sentence; the numbers count the sources of its section. */
export function SourceNumbers({
  evidence,
  sources,
  repo,
}: {
  evidence: Evidence[]
  sources: Evidence[]
  repo: Repo
}) {
  const keys = sources.map(sourceKey)
  return uniqueSources(evidence).map((item) => (
    <SourceChip
      key={sourceKey(item)}
      evidence={item}
      repo={repo}
      number={keys.indexOf(sourceKey(item)) + 1}
    />
  ))
}

export function SourceChips({
  evidence,
  repo,
  className,
}: {
  evidence: Evidence[]
  repo: Repo
  className?: string
}) {
  const unique = uniqueSources(evidence)
  if (!unique.length) return null
  return (
    <span className={cn("flex flex-wrap gap-1.5", className)}>
      {unique.map((item) => (
        <SourceChip key={sourceKey(item)} evidence={item} repo={repo} />
      ))}
    </span>
  )
}

function SourceChip({
  evidence,
  repo,
  number,
}: {
  evidence: Evidence
  repo: Repo
  number?: number
}) {
  const { path, start, end, quote } = evidence
  const lines = start ? `:${start}${end > start ? `-${end}` : ""}` : ""
  const parts = path.split("/")
  const short = parts.length > 2 ? `…/${parts.slice(-2).join("/")}` : path
  const url = sourceUrl(repo, evidence)
  return (
    <Popover.Root>
      <Popover.Trigger
        aria-label={`Source ${path}${lines}`}
        className={cn(
          "cursor-pointer rounded text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
          number
            ? "ml-0.5 min-w-5 px-1 align-super text-[11px] leading-5 tabular-nums"
            : "max-w-full border px-1.5 py-0.5 font-mono text-[11px] leading-4 wrap-anywhere"
        )}
      >
        {number ?? `${short}${lines}`}
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          sideOffset={4}
          collisionPadding={8}
          className="z-50 w-[min(36rem,calc(100vw-1rem))] space-y-2 rounded-lg border bg-popover p-3 text-xs text-popover-foreground shadow-md"
        >
          <p className="font-mono wrap-anywhere">
            {path}
            {lines}
          </p>
          {quote ? (
            <pre
              tabIndex={0}
              className="themed-scrollbar max-h-64 overflow-auto rounded-md bg-muted p-2 font-mono leading-5"
            >
              {quote}
            </pre>
          ) : (
            <p className="text-muted-foreground">No code was quoted.</p>
          )}
          {url && (
            <a
              href={url}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 underline underline-offset-2"
            >
              Open on GitHub at {shortCommit(repo.commit)}
              <ExternalLink aria-hidden className="size-3" />
            </a>
          )}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  )
}
