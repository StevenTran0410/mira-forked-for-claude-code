<!-- Modified by the Mira forked for Claude Code project; see NOTICE. -->
# Mira forked for Claude Code

Mira forked for Claude Code is a self-hosted AI code reviewer for pull requests. It can run reviews through the Claude Code CLI, or through any of the LLM providers inherited from Mira. You host it, and it keeps its indexes and review history in your own SQLite or Postgres database.

## Forked from Mira (https://github.com/miracodeai/mira), Apache-2.0

Forked at commit `96f89e319131a8cecf015c9fd55340ea79b3208e` (version 0.11.1). Changes made here:

- Claude Code provider, and a review engine with a second check pass over each finding
- review jobs, so that a failed or skipped review is visible instead of looking passed
- pause and resume when the usage limit is reached
- merge-conflict handling
- fix for the repository page on large repositories
- fix so that a partial index is never reported as ready
- GitHub polling, for hosts without a public webhook address
- additional dashboard pages
- Docker Compose setup
- renamed product and new mark
- upstream release, evaluation and benchmark workflows removed

This is an independent fork. It is not affiliated with, or endorsed by, the Mira authors or Anthropic. "Claude" and "Claude Code" are trademarks of Anthropic. See [NOTICE](NOTICE).

**Status: young.** It has not yet been tried with live models. Tests use a fake Claude executable. Expect problems, and do not rely on it as your only review.

## How it works

1. A pull request reaches the server by webhook or by polling.
2. The server reads the diff and, if the repository is indexed, context from the index.
3. The review engine asks a model for findings. With the Claude Code engine, a second pass checks each finding against a copy of the source, and only confirmed findings are posted.
4. The result is posted on the pull request and recorded as a review job in the dashboard.

GitHub, GitLab, Forgejo and Bitbucket Cloud are supported by the inherited engine. The Claude Code review engine supports GitHub only; on another platform it reports a failure.

## Quick start

Follow [docs/SETUP.md](docs/SETUP.md).

To review committed changes in a local checkout, without any Git hosting token:

```bash
mira review --base main
```

## Claude login and terms

- With the official CLI's own subscription login (`claude.auth_mode: subscription`, the default), Claude is used only for pull requests and commands from the account you configure as `claude.account`: your own.
- For anything else, use an API key (`claude.auth_mode: api_key`).

You are responsible for following Anthropic's terms: https://code.claude.com/docs/en/legal-and-compliance

## Security model

- Pull request content is untrusted input to a model. Findings can be wrong or manipulated; read them before acting.
- The CLI logs itself in inside its own config directory. This project never reads, stores or forwards its OAuth tokens or `.credentials.json`.
- The CLI runs with a restricted tool set, without MCP servers or repository settings, and with an allowlisted environment.
- Source is fetched as an archive, never through `git`, so repository hooks and filters do not run.
- Outgoing text passes a secret redactor. No redactor catches everything.
- Settings that control what gets executed are deployment-only; a reviewed repository's `.mira.yaml` cannot change them.

No telemetry is sent. The server contacts your Git host, your model provider, OSV.dev for vulnerability data and any webhook URL you configure. Report vulnerabilities as described in [SECURITY.md](SECURITY.md).

## Compatibility names

These keep the upstream names so existing setups and old pull request comments keep working: the Python package and import name `mira` (distribution `mira-reviewer`), the `mira` command, `MIRA_*` environment variables, `.mira.yaml`, the `mira-paused` label and the hidden HTML markers in comments.

The default mention is `@mira-fork`; a GitHub App's own name is used when it can be detected.

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
