import { Loader2 } from "lucide-react"

import { Badge } from "@/components/ui/badge"
import { STATE_LABELS } from "@/lib/review-text"
import { cn } from "@/lib/utils"

const STATE_STYLES: Record<string, string> = {
  queued: "border-border text-muted-foreground",
  running: "bg-blue-500/10 text-blue-700 dark:text-blue-300",
  paused: "bg-amber-500/15 text-amber-800 dark:text-amber-300",
  completed: "bg-emerald-500/10 text-emerald-700 dark:text-emerald-300",
  incomplete: "bg-orange-500/15 text-orange-800 dark:text-orange-300",
  failed: "bg-destructive/10 text-destructive dark:bg-destructive/20",
  skipped: "bg-muted text-muted-foreground",
}

export function StateBadge({
  state,
  reasonCode,
}: {
  state: string
  reasonCode?: string
}) {
  const waiting = reasonCode === "busy" ? "busy" : "usage limit"
  return (
    <Badge
      variant="outline"
      className={cn(
        "border-transparent bg-transparent dark:bg-transparent",
        STATE_STYLES[state]
      )}
    >
      {state === "running" && <Loader2 className="animate-spin" />}
      {STATE_LABELS[state] ?? state}
      {state === "paused" && reasonCode && `: ${waiting}`}
    </Badge>
  )
}

/** Local time, with the full timestamp and zone on hover. */
export function Time({ at, className }: { at: number; className?: string }) {
  if (!at) return <span className={className}>—</span>
  const date = new Date(at * 1000)
  return (
    <time
      dateTime={date.toISOString()}
      title={date.toLocaleString(undefined, {
        dateStyle: "full",
        timeStyle: "long",
      })}
      className={className}
    >
      {date.toLocaleString(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      })}
    </time>
  )
}
