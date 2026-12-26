# Setup on a home PC

Three containers on your own machine: the **server** (dashboard and GitHub polling), the
**runner** (the Claude Code CLI) and **Postgres**. No public address is needed.

This setup has not been verified with a live model yet. See [Security model](#security-model).

## Login and terms

- **Subscription** (`MIRA_CLAUDE_AUTH=subscription`, the default): you log the CLI in yourself, and
  it is used only for pull requests written by your own GitHub account and for commands from that
  account.
- **API key** (`MIRA_CLAUDE_AUTH=api_key` and `ANTHROPIC_API_KEY`): use this for everything else.

You are responsible for following Anthropic's terms:
<https://code.claude.com/docs/en/legal-and-compliance>

The runner image contains the official, unmodified Claude Code CLI, installed from npm by your own
build. Images are built locally by you and are not published by this project. Do not push them to a
public registry.

## What you need

- Docker with Compose v2: Docker Desktop on Windows, Docker Engine inside WSL, or Docker Engine on
  Linux. With the engine inside WSL, run every command below in the WSL shell.
- About 4 GB of disk for the images, and memory for the runner (limit 4 GB, `MIRA_RUNNER_MEMORY`).
- A GitHub account, and a Claude subscription or an Anthropic API key.

## 1. Create the GitHub App

GitHub > Settings > Developer settings > GitHub Apps > **New GitHub App**.

- Name: any free name. Its slug is what you mention in comments.
- Homepage URL: any URL, for example your fork.
- Webhook: untick **Active** (polling needs no webhook).
- Where can it be installed: **Only on this account** (a private app).

Repository permissions:

| Permission | Access | Used for |
| --- | --- | --- |
| Metadata | Read-only (automatic) | list repositories, check who may run a command |
| Contents | Read-only | download the head commit, read files, compare commits |
| Pull requests | Read and write | read the diff, post reviews and replies, edit the summary |
| Issues | Read and write | walkthrough comment, comments on the pull request, labels |
| Checks | Read and write | the review status on the head commit |

No organisation or account permissions. The app never writes to your code. GitHub is reported to
require **Contents: Read and write** for resolving review threads; grant it only if fixed findings
stay unresolved and you want them closed automatically.

Only for webhooks, subscribe to these events: Pull request, Pull request review, Pull request
review comment, Issue comment, Push, Repository.

Then:

1. Note the **App ID**.
2. **Generate a private key** and save the file as `secrets/github-app.pem` in your clone of this
   repository (create the `secrets` folder; git ignores it).
3. **Install App** and select only your own repositories.

On Linux, the server runs as user 10001 and must be able to read the key:

```bash
sudo chown 10001 secrets/github-app.pem && sudo chmod 400 secrets/github-app.pem
```

## 2. Write `.env`

```bash
cp .env.example .env
```

Fill in:

- `POSTGRES_PASSWORD` and `MIRA_RUNNER_SECRET`: two different random values. This prints one:

  ```bash
  docker run --rm python:3.12-slim python -c "import secrets; print(secrets.token_hex(24))"
  ```

- `MIRA_GITHUB_APP_ID`: the App ID.
- `MIRA_CLAUDE_ACCOUNT`: your GitHub login (subscription mode).
- For API key mode: `MIRA_CLAUDE_AUTH=api_key` and `ANTHROPIC_API_KEY`.

`deploy/mira.yaml` makes everything, including summaries, commands and indexing, run on Claude Code.
To use another provider, copy it, edit it and point `MIRA_CONFIG_FILE` at the copy.

## 3. Start

```bash
docker compose up -d --build
docker compose ps
```

The dashboard is at <http://localhost:8080> (`MIRA_PORT`). It listens on this machine only.

## 4. Log in the CLI (subscription mode)

```bash
docker compose exec runner claude auth login
docker compose exec runner claude auth status
```

Follow what the CLI prints. You log in with the CLI itself; this project never reads, copies or asks
for a token. The login stays in the `claude-config` volume. Do not mount your own `~/.claude`.

## 5. First admin password

User `admin`. The password is `ADMIN_PASSWORD` from `.env` if you set it before the first start.
Otherwise a random one was generated:

```bash
docker compose exec server cat /data/indexes/initial_admin_password
```

Log in, change the password, then delete the file:

```bash
docker compose exec server rm /data/indexes/initial_admin_password
```

## 6. Account and engine

In the dashboard, **Settings > Claude Code**:

- **GitHub account**: your login, if you did not set `MIRA_CLAUDE_ACCOUNT`.
- **Default review engine**: *Claude Code* reads a copy of the repository and checks each finding a
  second time; *Built-in* reviews the diff in chunks.

A single repository can override the engine: **Repositories** > the repository > **Review Policy** tab.

## 7. First review

The first poll of a repository only records what is already there, so old pull requests are not
reviewed all at once. Once **Settings > Claude Code** shows a last poll with your repository counted, do
one of these:

- open a new pull request or push a commit to an open one, or
- comment `@<your-app-slug> review` on a pull request.

The job appears under **Reviews** within about a minute. Indexing is optional and started by you on
the repository page; it reads the whole repository and uses a lot of your limit.

## Polling or webhook

Polling is the default and needs nothing from outside. For instant delivery, use a webhook instead:

1. Set `MIRA_WEBHOOK_SECRET` (a random value) and `MIRA_POLLING=0` in `.env`, then
   `docker compose up -d`.
2. In the App: tick **Active**, set the same secret, the URL `https://<host>/github/webhook` and the
   events listed above.
3. Publish **only the path `/github/webhook`**. Never make the dashboard or anything else public.
   With a Cloudflare tunnel:

   ```yaml
   ingress:
     - hostname: hooks.example.com
       path: ^/github/webhook$
       service: http://localhost:8080
     - service: http_status:404
   ```

A polling setting saved in the dashboard wins over `MIRA_POLLING`.

## Usage limit

When Claude reports the usage limit, all Claude work pauses. Jobs show **Paused**, nothing partial
is posted, and they resume by themselves after the reset time (30 minutes if none is reported).
An admin can use **Resume now** under Settings > Claude Code.

## Local only: review without publishing

Set `MIRA_LOCAL_ONLY=1` in `.env`, or turn **Local only** on under Settings > Claude Code (the
`.env` setting wins: the dashboard cannot turn it off). Pull requests are reviewed as usual and
nothing is written to GitHub: no comments, reviews, checks, labels, replies or description edits.
Comment commands other than `review` and `review-rest` are ignored. A request guard refuses every
write to the code host, so an App with only **Read** permissions on Metadata, Contents, Pull
requests and Issues is enough.

`MIRA_REPOS=owner/name,owner/other` limits an App that is installed on many repositories.
Repositories outside the list are not listed, reviewed or indexed.

A push to the default branch updates the index of an indexed repository, and a full index of a
large repository can cost hundreds of model calls. `MIRA_AUTO_INDEX=0` stops every indexing run
that nobody asked for (push, retry after a usage limit, restart); indexing from the dashboard
still works.

To judge the reviews, open one under **Reviews** and close each finding as *Fixed*, *Accept*,
*Wrong* or *Trivial*, or mark it *Valid* and leave it open. **Evaluation** shows the totals per week
and per repository.

## Findings

**Findings** lists the defects of every repository, whichever review or audit found them:

- *open*: nobody dealt with it. Later reviews are told about it and do not repeat it.
- *fixed*: a person said so, or a recheck of the code saw the repair and its pull request is merged.
- *accepted*, *dismissed*: a person decided. The same finding on the same code is not raised again.
- *withdrawn*: its pull request was closed without a merge. It returns when that one is reopened.

## What a review reads and reports

The index hands the reviewer the changed functions, the places that call them and what they call, so
it judges instead of searching. It goes through every changed function once and tries an input or an
order of steps that may break it. A second run then checks each finding against the code.

- Test files are named to the reviewer and not read for defects, unless the change is only tests.
- Findings of the lowest level (a log line, a label, a convenience) are not posted. The report lists
  them under *Too small to report*. Turn them on with **Settings > Claude Code > Report small
  findings** or `claude.report_small: true`.

## Models, thinking and cost

With the Claude Code backend, **Settings > Models** decides for reviews, the check, audits and the
wiki. Every review page shows the models that really ran and what each step used. The check follows
the review model until you choose another one. A small model is cheap for indexing, but as a reviewer
it misses most serious defects and as a checker it lets wrong ones through.

## Large pull requests

One pass takes up to 200 files. What is left over is queued as another pass by itself, up to five
passes per commit. A single file above the size limit is never sent; it is listed as not reviewed.

## Wiki and audit

Start them under **Wiki** and **Audits**, with a budget. Jobs run one at a time beside the reviews
and resume after a usage limit without repeating finished parts. The budget is checked between model
calls, so a job can pass it slightly. Both read one commit of the branch you name, so a wiki can
follow an integration branch.

Every ten minutes the server compares that branch with its index, without a model. Pages whose source
changed are marked stale; generating the wiki again rewrites only those.

**Repositories > a repository > Code map** shows that index: modules and how they use each other, entry
points and languages. **Index code only** builds or updates it without a model; a large repository
takes a minute or two.

The **Setup** tab says what the index, new wikis and audits read:

- **Branch**, also in the list of repositories. Without a choice it is the default branch.
- **Version**: follow the newest commit of the branch, or stay on a tag or commit.
- **Files to leave out**, one pattern per line as in `.gitignore` (without `!`). `legacy/` is every
  folder of that name, `/docs/archive/` one folder, `**/*.gen.ts` a kind of file.
- Whether the model describes test files too.

**Estimate** counts files, tests and model calls from the file list and shows the largest folders, so
you can leave some out before paying for them. Index again after a change. Reviews always read the pull
request's own commit, with every file. The code map follows its branch every ten minutes; summaries wait
for **Update Index**.

**Update Index** and **Full Re-index** build the same map first and then ask a model what each source
file is for. The model gets a digest (the start of the file, its definitions and what it uses), up to
twelve files per call, and no tests or generated files. Update asks only about files that changed. The
answers help to plan the wiki and are shown to audits and coding agents as long as the file is
unchanged. On platforms other than GitHub there is no map, so the model reads the files themselves.

`review.impact_context` (on by default) uses the same code index to tell the reviewer where changed
functions are used outside the diff. Set it to `false` in the deployment config to compare.

## Coding agents

Commands run inside the server container. `status` exits with 0 when the newest known commit is
fully reviewed and nothing is open, 1 when findings are open, and 2 when it is not fully reviewed:

```bash
docker compose exec server mira pr status 42 --repo owner/name
docker compose exec server mira pr close 42 <finding> --repo owner/name --as fixed --note "why"
docker compose exec server mira pr review 42 --repo owner/name
```

`--as` is `fixed` or `accepted` when the finding is right, `wrong` or `trivial` when it is not worth
a change. The last two also feed the Evaluation page.

The finding stays closed for the whole repository, not only for that pull request.

The same is available as an MCP server over stdio, together with `open_findings`, the wiki, code
search and callers. `file_context` answers in one call what an agent should know before it changes
some files: who uses them, which checked statements hold for them, and which findings are open or
were turned down. The server opens no port and calls no model by itself; `request_review` queues a
review:

```bash
claude mcp add perspecular -- docker compose -f /path/to/compose.yaml exec -T server mira mcp
```

Whoever can run this command can read all findings and wikis on the server.

## Address ranges

The two compose networks use `10.213.0.0/24` and `10.213.1.0/24`. If that collides with a network
of yours, set `MIRA_SUBNET_RUNNER` and `MIRA_SUBNET_DB` in `.env`.

## Review limits

By default one review takes up to 200 files (`filter.max_files`), 1,000,000 characters of diff
(`review.max_diff_size`) and 150,000 characters for one file (`review.max_file_size`), which
covers a pull request of about 140 files and 8,000 changed lines. A large diff is split into
chunks, one Claude run each, so it costs more usage. Skipped files are listed with the reason,
the review is marked incomplete, and `review-rest` reviews them.

The turn limit (`claude.review_max_turns`) counts Claude's replies in one run. A reply may hold
several tool calls, so the number of tool calls can be higher than the limit.

## Costs and usage

**Reviews** shows tokens and a cost estimate, per job and for the last 24 hours, 7 days and 30 days. In subscription
mode the estimate is what the CLI reports, not a bill. With an API key, the Anthropic Console is the
authority on what you pay.

## Updating

```bash
git pull
docker compose up -d --build
```

The CLI version is pinned and does not update itself. To change it, edit `CLAUDE_CODE_VERSION` in
`Dockerfile.runner`, then `docker compose up -d --build runner`, and check
`docker compose exec runner claude --version`. The restrictions on the CLI were written for the
pinned version; review them when you change it. Base images are pinned by digest in both Dockerfiles.

## Backup

Reviews, settings and indexes are in Postgres:

```bash
docker compose exec postgres pg_dump -U mira -f /tmp/mira.sql mira
docker compose cp postgres:/tmp/mira.sql mira-backup.sql
```

Also keep `.env` and the private key. The CLI login is not worth backing up; log in again.

To restore into an empty installation:

```bash
docker compose up -d postgres
docker compose cp mira-backup.sql postgres:/tmp/mira.sql
docker compose exec postgres psql -U mira -d mira -f /tmp/mira.sql
docker compose up -d
```

## Removal

```bash
docker compose exec runner claude auth logout
docker compose down -v        # deletes the database, indexes and login
```

Then uninstall and delete the GitHub App, and delete `.env` and `secrets/`.

## Troubleshooting

Logs: `docker compose logs server` and `docker compose logs runner`.

| The dashboard shows | Do this |
| --- | --- |
| Claude Code is not logged in | Step 4. In API key mode, check `ANTHROPIC_API_KEY`. |
| Claude Code is not available / The Claude runner is unreachable | `docker compose ps`; check the runner log. `MIRA_RUNNER_SECRET` must be at least 16 characters. After editing `.env`, run `docker compose up -d`. |
| Claude is paused on the usage limit | Wait, or press **Resume now**. |
| No GitHub account is set for the Claude subscription | Step 6. |
| Only pull requests and commands of the configured GitHub account are served | Expected in subscription mode for other authors. Use API key mode for them. |
| The Claude runner and the server use different auth modes | Set `MIRA_CLAUDE_AUTH` once in `.env` and `docker compose up -d`. |
| The repository checkout could not be opened | Server and runner must share the `checkouts` volume; do not replace it in one service only. |
| The repository checkout could not be prepared | See the job details: Contents permission, a force-pushed commit, or a full disk. |
| Claude Code timed out / reached its turn limit | Raise the timeout or turn limit under Settings > Claude Code, or split the pull request. |
| The configured model is not available | Pick sonnet, opus or haiku. |
| The Claude credit or spend limit is used up | Add credit or raise the limit. |
| The change is too large for Claude | Split the pull request. |
| Claude Code stopped with an error | Check the runner log. If the runner was killed for memory, raise `MIRA_RUNNER_MEMORY`. |
| Polling needs GitHub App credentials | Set `MIRA_GITHUB_APP_ID` and the key file. |
| Last poll: with an error | The message below it: 401 means a wrong App ID or key; a connection error means no network. |
| Last poll: 0 repositories | Install the App on a repository and wait one polling interval. |
| The server does not start: `PermissionError` on `/run/secrets/github_app_key` | See the Linux note in step 1. |

## Security model

What is separated:

- Pull request text and code are untrusted input to a model.
- The runner gets the runner secret, the auth mode, the concurrency and, only if you set it, the API
  key. It has no GitHub key, database URL or webhook secret, and it cannot reach Postgres.
- The runner has a read-only root file system, read-only checkouts, no Linux capabilities,
  `no-new-privileges`, and process and memory limits.
- The CLI gets no shell, edit or web tools. Its file tools are limited to the checkout, and are also
  denied its own config directory and `/proc`.
- Findings pass a second check, and outgoing text passes a secret redactor.

Limits you should know:

- **Not verified with a live model yet**, including that the CLI enforces the deny rules.
- The CLI and its login are in the same container under the same user. The restrictions on reading
  the login are enforced by the CLI itself, not by the operating system.
- The runner has unrestricted internet access, because the CLI needs the Claude API. It can also
  reach the server's port and your network. Add an egress filter if that matters to you.
- The posted comment is a way out for anything the model can read. The redactor does not catch
  everything. Prefer private repositories and pull requests you trust.
- The server holds the GitHub key and the database password, and receives everything in `.env`
  except `ANTHROPIC_API_KEY`.
- Anyone who can run Docker on this machine can read the volumes, including the CLI login.
