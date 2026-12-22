import { useEffect, useState } from "react"

import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { api } from "@/lib/api"
import type { RepoReviewEngine } from "@/lib/api/claude"
import { useAuth } from "@/lib/auth-context"
import { ENGINE_LABELS } from "@/lib/review-text"

// Select value for the stored "" (inherit); Radix rejects an empty string.
const INHERIT = "inherit"

export function ReviewEngineCard({
  owner,
  repo,
}: {
  owner: string
  repo: string
}) {
  const { user } = useAuth()
  const [data, setData] = useState<RepoReviewEngine>()
  const [message, setMessage] = useState("")

  useEffect(() => {
    api
      .getReviewEngine(owner, repo)
      .then(setData, () => setMessage("Could not load the review engine."))
  }, [owner, repo])

  const save = async (value: string) => {
    setMessage("Saving…")
    try {
      const engine = value === INHERIT ? "" : value
      setData(
        await api.saveReviewEngine(
          owner,
          repo,
          engine as RepoReviewEngine["engine"]
        )
      )
      setMessage("Saved")
    } catch {
      setMessage("Could not save the review engine.")
    }
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Review engine</CardTitle>
        <CardDescription>Which engine reviews this repository.</CardDescription>
      </CardHeader>
      <CardContent className="space-y-2">
        {data ? (
          <>
            <Select
              value={data.engine || INHERIT}
              onValueChange={save}
              disabled={!user?.is_admin}
            >
              <SelectTrigger aria-label="Review engine" className="w-64">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={INHERIT}>
                  Inherit ({ENGINE_LABELS[data.default]})
                </SelectItem>
                {Object.entries(ENGINE_LABELS).map(([value, label]) => (
                  <SelectItem key={value} value={value}>
                    {label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <p className="text-muted-foreground">
              In use: {ENGINE_LABELS[data.effective]}
            </p>
            {data.effective === "claude_code" && data.platform !== "github" && (
              <p className="text-destructive">
                Claude Code only reviews GitHub pull requests, so reviews of
                this repository will fail. Choose Built-in.
              </p>
            )}
          </>
        ) : (
          !message && <Skeleton className="h-7 w-64" />
        )}
        <p role="status" className="text-muted-foreground empty:hidden">
          {message}
        </p>
      </CardContent>
    </Card>
  )
}
