import { ExternalLink, Loader2 } from "lucide-react"
import { useCallback, useEffect, useState } from "react"
import { Link } from "react-router"

import { Time } from "@/components/dashboard/job-state"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Skeleton } from "@/components/ui/skeleton"
import { api } from "@/lib/api"
import type {
  ClaudeSettingKey,
  ClaudeSettingsResponse,
  ClaudeStatus,
  PollingStatus,
} from "@/lib/api/claude"
import { useAuth } from "@/lib/auth-context"
import { useDocumentTitle } from "@/lib/hooks"
import { ENGINE_LABELS, formatDuration } from "@/lib/review-text"

const LOGIN_COMMAND = "docker compose exec runner claude auth login"
// Select value for "use the deployment config"; Radix rejects an empty string.
const DEFAULT = "default"

const NUMBERS: Partial<Record<ClaudeSettingKey, [number, number]>> = {
  review_max_turns: [5, 200],
  timeout_seconds: [60, 7200],
  polling_interval_seconds: [20, 3600],
}

type Draft = Partial<Record<ClaudeSettingKey, string>>

export function ClaudeSettingsPage() {
  useDocumentTitle("Claude Code")
  const { user } = useAuth()

  if (!user?.is_admin) {
    return (
      <div className="p-6 text-sm text-muted-foreground">
        Admin access required.
      </div>
    )
  }
  return <ClaudeSettingsContent />
}

function ClaudeSettingsContent() {
  const [data, setData] = useState<ClaudeSettingsResponse>()
  const [loadError, setLoadError] = useState("")
  const [draft, setDraft] = useState<Draft>({})
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [error, setError] = useState<{ field: string; message: string }>()

  useEffect(() => {
    api
      .getClaudeSettings()
      .then(setData, () =>
        setLoadError("Could not load the settings. Reload the page to retry.")
      )
  }, [])

  const save = async () => {
    // A number input reads junk as "", which would silently clear the override.
    const junk = Object.keys(NUMBERS).find(
      (key) =>
        (document.getElementById(`claude-${key}`) as HTMLInputElement | null)
          ?.validity.badInput
    )
    if (junk) {
      setSaved(false)
      setError({ field: junk, message: "Enter a whole number" })
      return
    }
    const changes = Object.fromEntries(
      Object.entries(draft).map(([key, text]) => {
        const value = text.trim()
        if (value === "" || value === DEFAULT) return [key, null]
        if (key in NUMBERS) return [key, Number(value)]
        if (
          key === "polling_enabled" ||
          key === "local_only" ||
          key === "report_small"
        )
          return [key, value === "on"]
        return [key, value]
      })
    )
    setSaving(true)
    setSaved(false)
    setError(undefined)
    try {
      setData(await api.saveClaudeSettings(changes))
      setDraft({})
      setSaved(true)
    } catch (err) {
      const raw = err instanceof Error ? err.message : String(err)
      let detail: { field?: string; message?: string } | undefined
      try {
        detail = JSON.parse(raw.replace(/^API error \d+: /, "")).detail
      } catch {
        // Not JSON: the general message below applies.
      }
      setError(
        detail?.message
          ? { field: detail.field ?? "", message: detail.message }
          : { field: "", message: "Could not save the settings." }
      )
    } finally {
      setSaving(false)
    }
  }

  const change = (key: ClaudeSettingKey, value: string) => {
    setSaved(false)
    setDraft((d) => ({ ...d, [key]: value }))
  }

  const stored = (key: ClaudeSettingKey): string => {
    const value = data?.stored[key]
    if (value === null || value === undefined) return ""
    if (typeof value === "boolean") return value ? "on" : "off"
    return String(value)
  }

  const field = (
    key: ClaudeSettingKey,
    label: string,
    hint: string,
    options?: [string, string][]
  ) => {
    if (!data) return null
    const value = draft[key] ?? stored(key)
    const raw = data.defaults[key]
    const fallback =
      typeof raw === "boolean"
        ? raw
          ? "on"
          : "off"
        : (ENGINE_LABELS[String(raw)] ?? (String(raw) || "none"))
    const id = `claude-${key}`
    const invalid = error?.field === key
    // A stored model id that is not an alias must stay selectable.
    const all =
      options &&
      value &&
      value !== DEFAULT &&
      !options.some(([v]) => v === value)
        ? [...options, [value, value] as [string, string]]
        : options
    return (
      <div className="space-y-1">
        <div className="flex flex-wrap items-baseline justify-between gap-x-2">
          <label htmlFor={id} className="text-sm font-medium">
            {label}
          </label>
          <span className="text-[11px] text-muted-foreground">
            {data.source[key] === "dashboard"
              ? `Set here · deployment: ${fallback}`
              : "From deployment config"}
          </span>
        </div>
        {all ? (
          <Select
            value={value || DEFAULT}
            onValueChange={(v) => change(key, v)}
          >
            <SelectTrigger id={id} className="w-full" aria-invalid={invalid}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={DEFAULT}>
                Deployment default ({fallback})
              </SelectItem>
              {all.map(([v, text]) => (
                <SelectItem key={v} value={v}>
                  {text}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        ) : (
          <Input
            id={id}
            type={key in NUMBERS ? "number" : "text"}
            min={NUMBERS[key]?.[0]}
            max={NUMBERS[key]?.[1]}
            value={value}
            placeholder={`Deployment default: ${fallback}`}
            aria-invalid={invalid}
            autoComplete="off"
            onChange={(e) => change(key, e.target.value)}
          />
        )}
        {invalid ? (
          <p role="alert" className="text-xs text-destructive">
            {error.message}
          </p>
        ) : (
          <p className="text-xs text-muted-foreground">{hint}</p>
        )}
      </div>
    )
  }

  const dirty = Object.keys(draft).length > 0
  const saveRow = (
    <div className="flex flex-wrap items-center gap-3">
      <Button size="sm" onClick={save} disabled={saving || !dirty}>
        {saving && <Loader2 className="size-3 animate-spin" />}
        Save
      </Button>
      <span role="status" className="text-xs text-muted-foreground">
        {saved ? "Saved" : ""}
      </span>
      {error && !(error.field in draft) && (
        <span role="alert" className="text-xs text-destructive">
          {error.message}
        </span>
      )}
    </div>
  )

  // With another provider the Models page lists models Claude Code cannot run.
  const ownModels = !!data && data.facts.llm_backend !== "claude-cli"
  const models = data?.facts.model_aliases.map(
    (m) => [m, m] as [string, string]
  )

  return (
    <div className="space-y-6 p-4 sm:p-6">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Claude Code</h1>
        <p className="text-sm text-muted-foreground">
          The review engine that runs the official Claude Code CLI
        </p>
      </div>

      <StatusCard />

      {data && <AccessNote facts={data.facts} />}

      {loadError && (
        <p role="alert" className="text-sm text-destructive">
          {loadError}
        </p>
      )}
      {!data && !loadError && <Skeleton className="h-80 w-full" />}

      {data && (
        <>
          <Card>
            <CardHeader>
              <CardTitle>Reviews</CardTitle>
              <CardDescription>
                Limits of the Claude Code engine. Models and thinking are chosen
                under{" "}
                <Link to="/settings/models" className="underline">
                  Settings, Models
                </Link>
                {ownModels &&
                  ", except for this engine, whose models are below"}
                .
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="grid gap-4 md:grid-cols-2">
                {field(
                  "engine",
                  "Default review engine",
                  "A repository can choose its own on its Review Policy tab.",
                  Object.entries(ENGINE_LABELS)
                )}
                {field(
                  "account",
                  "GitHub account",
                  "The login whose pull requests a subscription may review."
                )}
                {ownModels && (
                  <>
                    {field(
                      "review_model",
                      "Model for the review",
                      "Finds the problems.",
                      models
                    )}
                    {field(
                      "verify_model",
                      "Model for the second check",
                      "Confirms or rejects each finding before it is posted.",
                      models
                    )}
                    {field(
                      "effort",
                      "Effort",
                      "Higher is slower and uses more of the limit.",
                      data.facts.effort_values.map((v) => [v, v])
                    )}
                  </>
                )}
                {field(
                  "report_small",
                  "Report small findings",
                  "Off: only blockers and warnings are checked and posted. Small ones are listed in the report, unchecked.",
                  [
                    ["on", "On"],
                    ["off", "Off"],
                  ]
                )}
                {field(
                  "review_max_turns",
                  "Turn limit",
                  "5 to 200 turns per model run."
                )}
                {field(
                  "timeout_seconds",
                  "Timeout (seconds)",
                  "60 to 7200 seconds per model run."
                )}
              </div>
              {saveRow}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>Publishing and evaluation</CardTitle>
              <CardDescription>
                Local only reviews every pull request as usual and keeps the
                results here: nothing is written to GitHub.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="grid gap-4 md:grid-cols-2">
                {data.defaults.local_only ? (
                  <p className="text-sm">
                    <span className="font-medium">Local only is on.</span> The
                    deployment forbids publishing, so it cannot be turned off
                    here.
                  </p>
                ) : (
                  field(
                    "local_only",
                    "Local only",
                    "Takes effect with the next review.",
                    [
                      ["on", "On"],
                      ["off", "Off"],
                    ]
                  )
                )}
              </div>
              {saveRow}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>GitHub polling</CardTitle>
              <CardDescription>
                Looks for new pull requests and commands when GitHub cannot
                reach this server with webhooks.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <div className="grid gap-4 md:grid-cols-2">
                {field(
                  "polling_enabled",
                  "Polling",
                  "Takes effect at the next round.",
                  [
                    ["on", "On"],
                    ["off", "Off"],
                  ]
                )}
                {field(
                  "polling_interval_seconds",
                  "Interval (seconds)",
                  "20 to 3600 seconds between rounds."
                )}
              </div>
              <LastPoll githubApp={data.facts.github_app} />
              {saveRow}
            </CardContent>
          </Card>
        </>
      )}
    </div>
  )
}

function AccessNote({ facts }: { facts: ClaudeSettingsResponse["facts"] }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>Who is reviewed</CardTitle>
      </CardHeader>
      <CardContent className="space-y-2 text-sm">
        {facts.auth_mode === "subscription" ? (
          <p>
            Subscription mode: only pull requests written by the configured
            GitHub account are reviewed. Other authors need API key mode.
          </p>
        ) : (
          <p>
            API key mode: pull requests of every author are reviewed and billed
            to the API key.
          </p>
        )}
        <p>
          <a
            href={facts.legal_url}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 underline underline-offset-2"
          >
            Claude Code legal and compliance
            <ExternalLink aria-hidden className="size-3" />
          </a>
        </p>
        <p className="text-xs text-muted-foreground">
          Login happens in the runner container with the official CLI (
          <code className="font-mono wrap-anywhere">{LOGIN_COMMAND}</code>).
          This dashboard never asks for or stores a token or key.
        </p>
      </CardContent>
    </Card>
  )
}

function StatusCard() {
  const [status, setStatus] = useState<ClaudeStatus>()
  const [failed, setFailed] = useState(false)
  const [resuming, setResuming] = useState(false)
  const [message, setMessage] = useState("")

  const load = useCallback(
    () =>
      api.getClaudeStatus().then(
        (s) => {
          setStatus(s)
          setFailed(false)
        },
        () => setFailed(true)
      ),
    []
  )

  useEffect(() => {
    load()
    const timer = setInterval(load, 30000)
    return () => clearInterval(timer)
  }, [load])

  const resume = async () => {
    setResuming(true)
    setMessage("")
    try {
      const { jobs_due } = await api.clearClaudePause()
      setMessage(
        `Pause cleared. ${jobs_due} waiting ${jobs_due === 1 ? "job starts" : "jobs start"} within a minute.`
      )
      await load()
    } catch {
      setMessage("Could not clear the pause.")
    } finally {
      setResuming(false)
    }
  }

  const reachable = !!status && (status.installed || !status.error)

  return (
    <Card>
      <CardHeader>
        <CardTitle>Status</CardTitle>
        <CardDescription>Checked at most every 30 seconds</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {failed && (
          <p role="alert" className="text-sm text-destructive">
            Could not load the status.
          </p>
        )}
        {!status && !failed && <Skeleton className="h-20 w-full" />}
        {status && (
          <>
            <dl className="grid gap-3 text-sm sm:grid-cols-2 xl:grid-cols-4">
              <Fact label="Claude Code">
                <Dot ok={status.installed} />
                {status.installed
                  ? `Installed ${status.version}`
                  : reachable
                    ? "Not installed"
                    : "Unknown"}
              </Fact>
              <Fact label="Login">
                <Dot ok={status.logged_in} />
                {status.logged_in
                  ? status.auth_method && status.auth_method !== "none"
                    ? `Logged in (${status.auth_method})`
                    : "Logged in"
                  : reachable
                    ? "Not logged in"
                    : "Unknown"}
              </Fact>
              <Fact label="Mode">
                {status.auth_mode === "subscription"
                  ? "Subscription"
                  : "API key"}
              </Fact>
              <Fact label="Runner">
                <Dot ok={reachable} />
                {status.runner === "remote"
                  ? "Separate container"
                  : "This server"}
                {reachable ? ", reachable" : ", unreachable"}
              </Fact>
            </dl>
            {status.error && (
              <p className="text-xs wrap-anywhere text-destructive">
                {status.error}
              </p>
            )}
            {reachable && !status.logged_in && (
              <p className="text-xs">
                Log in from the server:{" "}
                <code className="rounded bg-muted px-1.5 py-0.5 font-mono wrap-anywhere">
                  {LOGIN_COMMAND}
                </code>
              </p>
            )}
            {status.pause && (
              <div
                role="alert"
                className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3"
              >
                <div className="min-w-0">
                  <p className="flex flex-wrap items-center gap-2 text-sm font-medium">
                    <Badge variant="outline">Paused</Badge>
                    Usage limit reached. Resumes{" "}
                    <Time at={status.pause.until} />
                  </p>
                  <p className="text-xs wrap-anywhere text-muted-foreground">
                    {status.pause.message}
                  </p>
                </div>
                <Button size="sm" onClick={resume} disabled={resuming}>
                  {resuming && <Loader2 className="size-3 animate-spin" />}
                  Resume now
                </Button>
              </div>
            )}
          </>
        )}
        <p role="status" className="text-xs text-muted-foreground empty:hidden">
          {message}
        </p>
      </CardContent>
    </Card>
  )
}

function Fact({
  label,
  children,
}: {
  label: string
  children: React.ReactNode
}) {
  return (
    <div>
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="flex items-center gap-1.5 font-medium">{children}</dd>
    </div>
  )
}

/** Decorative: the text beside it says the same. */
function Dot({ ok }: { ok: boolean }) {
  return (
    <span
      aria-hidden
      className={`size-2 shrink-0 rounded-full ${ok ? "bg-emerald-500" : "bg-destructive"}`}
    />
  )
}

function LastPoll({ githubApp }: { githubApp: boolean }) {
  const [poll, setPoll] = useState<PollingStatus>()

  useEffect(() => {
    const load = () => api.getPollingStatus().then(setPoll, () => {})
    load()
    const timer = setInterval(load, 15000)
    return () => clearInterval(timer)
  }, [])

  return (
    <div className="min-h-14 space-y-1 rounded-md border p-3 text-xs">
      {!githubApp && (
        <p>Polling needs GitHub App credentials, which are not configured.</p>
      )}
      {!poll ? null : poll.last_round_at ? (
        <p>
          Last poll <Time at={poll.last_round_at} />: {poll.repos_watched}{" "}
          {poll.repos_watched === 1 ? "repository" : "repositories"}
          {poll.last_duration_seconds !== null &&
            ` in ${formatDuration(poll.last_duration_seconds)}`}
          {poll.last_error ? ", with an error" : ", no errors"}
        </p>
      ) : (
        <p className="text-muted-foreground">
          No poll has run since the server started.
        </p>
      )}
      {poll?.last_error && (
        <p className="wrap-anywhere text-destructive">{poll.last_error}</p>
      )}
      {poll?.rate_limited_until && (
        <p>
          GitHub rate limit: polling continues{" "}
          <Time at={poll.rate_limited_until} />.
        </p>
      )}
    </div>
  )
}
