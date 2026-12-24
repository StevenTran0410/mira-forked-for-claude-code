import { Plus } from "lucide-react"
import { useId, useState, type FormEvent } from "react"
import { useNavigate } from "react-router"
import { toast } from "sonner"

import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { api } from "@/lib/api"
import { useAsync } from "@/lib/hooks"

function refusal(error: unknown): string {
  const text = error instanceof Error ? error.message : ""
  try {
    const { detail } = JSON.parse(text.slice(text.indexOf("{")))
    if (typeof detail === "string") return detail
  } catch {
    // Not a JSON body.
  }
  return "Could not start the job. Check the values and try again."
}

type Preset = { owner: string; repo: string }

export function StartDialog({
  kind,
  label,
  title,
  preset,
}: {
  kind: "books" | "audits"
  label: string
  title: string
  // Repository chosen in advance.
  preset?: Preset
}) {
  const [open, setOpen] = useState(false)
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button>
          <Plus aria-hidden /> {label}
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>
            This runs a model and uses your plan usage. The job stops when it
            reaches the budget.
          </DialogDescription>
        </DialogHeader>
        <StartForm
          kind={kind}
          label={label}
          preset={preset}
          onDone={() => setOpen(false)}
        />
      </DialogContent>
    </Dialog>
  )
}

function StartForm({
  kind,
  label,
  preset,
  onDone,
}: {
  kind: "books" | "audits"
  label: string
  preset?: Preset
  onDone: () => void
}) {
  const id = useId()
  const navigate = useNavigate()
  const { data: repos, error: reposError } = useAsync(() => api.listRepos(), [])
  const [chosen, setSelected] = useState("")
  const match = repos?.findIndex(
    (r) => r.owner === preset?.owner && r.repo === preset.repo
  )
  const selected =
    chosen || (match === undefined || match < 0 ? "" : `${match}`)
  const [ref, setRef] = useState("")
  const target = selected ? repos?.[Number(selected)] : undefined
  const { data: branches } = useAsync(
    () =>
      target
        ? api.getBranches(target.owner, target.repo).catch(() => null)
        : Promise.resolve(null),
    [target?.owner, target?.repo]
  )
  const [budget, setBudget] = useState("5")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")

  const submit = async (event: FormEvent) => {
    event.preventDefault()
    const repo = repos?.[Number(selected)]
    if (!selected || !repo) return setError("Choose a repository.")
    setBusy(true)
    setError("")
    try {
      const { job_id } = await api.startKnowledge(kind, {
        platform: repo.platform || "github",
        owner: repo.owner,
        repo: repo.repo,
        ref: ref.trim(),
        budget_usd: Number(budget),
      })
      toast.success("Job queued")
      onDone()
      // The job page shows its progress.
      navigate(`/reviews/${job_id}`)
    } catch (err) {
      setError(refusal(err))
      setBusy(false)
    }
  }

  return (
    <form onSubmit={submit} className="space-y-3">
      <div className="space-y-1">
        <label htmlFor={`${id}-repo`} className="font-medium">
          Repository
        </label>
        <Select value={selected} onValueChange={setSelected}>
          <SelectTrigger id={`${id}-repo`} className="w-full">
            <SelectValue
              placeholder={repos ? "Choose a repository" : "Loading…"}
            />
          </SelectTrigger>
          <SelectContent>
            {repos?.map((r, i) => (
              <SelectItem key={i} value={String(i)}>
                {r.owner}/{r.repo}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {reposError && (
          <p className="text-destructive">Could not load the repositories.</p>
        )}
        {repos?.length === 0 && (
          <p className="text-muted-foreground">
            Add a repository on the Repositories page first.
          </p>
        )}
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-ref`} className="font-medium">
          Branch, tag or commit (optional)
        </label>
        <Input
          id={`${id}-ref`}
          value={ref}
          onChange={(e) => setRef(e.target.value)}
          placeholder={target?.chosen_ref || "Default branch"}
          list={`${id}-branches`}
          maxLength={200}
        />
        <datalist id={`${id}-branches`}>
          {branches?.map((name) => (
            <option key={name} value={name} />
          ))}
        </datalist>
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-budget`} className="font-medium">
          Budget in USD, estimated at list price
        </label>
        <Input
          id={`${id}-budget`}
          type="number"
          min="0.5"
          max="500"
          step="0.5"
          required
          value={budget}
          onChange={(e) => setBudget(e.target.value)}
        />
      </div>
      {error && (
        <p role="alert" className="text-destructive">
          {error}
        </p>
      )}
      <DialogFooter>
        <Button type="submit" disabled={busy || !repos?.length}>
          {busy ? "Starting…" : label}
        </Button>
      </DialogFooter>
    </form>
  )
}
