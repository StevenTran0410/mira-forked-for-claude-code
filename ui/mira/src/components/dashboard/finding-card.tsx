import { ChevronRight } from "lucide-react"
import { useId, useState, type ReactNode } from "react"
import { toast } from "sonner"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { RichText } from "@/components/wiki/claims"
import { api } from "@/lib/api"
import {
  FINDINGS_CHANGED,
  type FindingState,
  type FindingTarget,
  type Outcome,
} from "@/lib/api/findings"
import { SEVERITY_STYLES, VERIFICATION_LABELS } from "@/lib/review-text"
import { cn } from "@/lib/utils"

export interface FindingStatus {
  // "" when the ledger has no row for the finding.
  state: FindingState | ""
  verdict: string
  note: string
}

const CLOSE: [Outcome, string][] = [
  ["fixed", "Fixed"],
  ["accepted", "Accept"],
  ["wrong", "Wrong"],
  ["trivial", "Trivial"],
]

const AFTER: Record<Outcome, [FindingState, string]> = {
  fixed: ["fixed", "valid"],
  accepted: ["accepted", "valid"],
  wrong: ["dismissed", "wrong"],
  trivial: ["dismissed", "trivial"],
  reopen: ["open", ""],
}

const STATE_NAMES: Record<FindingState, string> = {
  open: "Open",
  fixed: "Fixed",
  accepted: "Accepted",
  dismissed: "Dismissed",
  withdrawn: "Withdrawn",
}

export function FindingCard({
  severity,
  title,
  body,
  quote,
  suggestion,
  meta,
  status,
  target,
  canAct,
  extraActions,
  collapsible,
  onStatus,
  children,
}: {
  severity: string
  title: string
  body: string
  quote?: string
  suggestion?: string
  meta: ReactNode
  status: FindingStatus
  target: FindingTarget | null
  canAct: boolean
  // Shown beside the closing actions of an open finding.
  extraActions?: ReactNode
  collapsible?: boolean
  onStatus?: (status: FindingStatus) => void
  children?: ReactNode
}) {
  const id = useId()
  const [expanded, setExpanded] = useState(false)
  const [override, setOverride] = useState<FindingStatus | null>(null)
  const [note, setNote] = useState("")
  const [saving, setSaving] = useState(false)
  const current = override ?? status
  const open = !collapsible || expanded

  const apply = (next: FindingStatus) => {
    setOverride(next)
    onStatus?.(next)
  }

  const close = async (outcome: Outcome) => {
    if (!target) return
    const [state, verdict] = AFTER[outcome]
    const text = outcome === "reopen" ? "" : note.trim()
    setSaving(true)
    apply({ state, verdict, note: text })
    try {
      await api.closeFinding(target, outcome, text)
      setNote("")
      window.dispatchEvent(new Event(FINDINGS_CHANGED))
    } catch {
      apply(current)
      toast.error("Could not save. The finding is unchanged.")
    } finally {
      setSaving(false)
    }
  }

  const heading = (
    <>
      <Badge variant="secondary" className={SEVERITY_STYLES[severity]}>
        {severity}
      </Badge>
      <span dir="auto" className="min-w-0 font-medium wrap-anywhere">
        <RichText text={title} />
      </span>
    </>
  )

  return (
    <li className="space-y-2 rounded-lg border p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        {collapsible ? (
          <button
            type="button"
            aria-expanded={expanded}
            aria-controls={id}
            onClick={() => setExpanded(!expanded)}
            className="flex min-w-0 cursor-pointer flex-wrap items-center gap-2 rounded-md text-left focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
          >
            <ChevronRight
              aria-hidden
              className={cn(
                "size-3.5 shrink-0 transition-transform",
                expanded && "rotate-90"
              )}
            />
            {heading}
          </button>
        ) : (
          heading
        )}
        {current.state && (
          <Badge variant="outline">
            {STATE_NAMES[current.state]}
            {current.state === "dismissed" &&
              current.verdict &&
              `: ${current.verdict}`}
          </Badge>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
        {meta}
      </div>
      {open && (
        <div id={id} className="space-y-2">
          <p
            dir="auto"
            className="max-w-[72ch] wrap-anywhere whitespace-pre-wrap"
          >
            <RichText text={body} />
          </p>
          {[quote, suggestion].map(
            (code, i) =>
              code && (
                <pre
                  key={i}
                  tabIndex={0}
                  aria-label={i ? "Suggested code" : "Quoted code"}
                  className="themed-scrollbar max-h-48 overflow-auto rounded-md bg-muted p-2 font-mono text-xs"
                >
                  {code}
                </pre>
              )
          )}
          {children}
          {current.note && (
            <p className="wrap-anywhere text-muted-foreground">
              Note: {current.note}
            </p>
          )}
          {/* Withdrawn comes back by itself when its pull request reopens. */}
          {canAct &&
            target &&
            current.state &&
            current.state !== "withdrawn" && (
              <div className="flex flex-wrap items-center gap-2">
                {current.state === "open" ? (
                  <>
                    <div
                      role="group"
                      aria-label={`Close ${title}`}
                      className="flex flex-wrap gap-1"
                    >
                      {extraActions}
                      {CLOSE.map(([outcome, label]) => (
                        <Button
                          key={outcome}
                          size="sm"
                          variant="outline"
                          disabled={saving}
                          onClick={() => close(outcome)}
                        >
                          {label}
                        </Button>
                      ))}
                    </div>
                    <Input
                      aria-label={`Note on ${title}`}
                      className="h-8 min-w-40 flex-1"
                      placeholder="Note (optional), saved with the action"
                      maxLength={2000}
                      value={note}
                      onChange={(e) => setNote(e.target.value)}
                    />
                  </>
                ) : (
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={saving}
                    onClick={() => close("reopen")}
                  >
                    Reopen
                  </Button>
                )}
              </div>
            )}
        </div>
      )}
    </li>
  )
}

export function Verification({
  value,
  reason,
}: {
  value: string
  reason?: string
}) {
  return value ? (
    <span title={reason}>{VERIFICATION_LABELS[value] ?? value}</span>
  ) : null
}
