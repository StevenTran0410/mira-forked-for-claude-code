<!-- Modified by the Mira forked for Claude Code project; see NOTICE. -->
# Data Privacy and Security

## Reporting a vulnerability

Use GitHub private vulnerability reporting: [Report a vulnerability](https://github.com/StevenTran0410/mira-forked-for-claude-code/security/advisories/new). Do not open a public issue.

Include steps to reproduce, affected versions and any suggested mitigation. This is a small independent fork: there is no response-time commitment and no bug bounty.

Problems that also exist in upstream Mira should be reported to the upstream project as well.

### In scope

- Unauthenticated access to a self-hosted instance, such as bypassing webhook signature verification or reading dashboard data without a session.
- Authenticated users acting beyond their permissions.
- Prompt injection from reviewed content that leaks data, credentials or indexed code, or makes the CLI act outside its restrictions.

### Not in scope

- Attacks that require a misconfigured setup, such as no `MIRA_WEBHOOK_SECRET`, a weak `ADMIN_PASSWORD`, or a dashboard exposed to the internet without authentication.
- Vulnerabilities in third-party dependencies that do not affect how they are used here; report those upstream.
- Attacks that need physical access to the host.

## Self-hosting

- There is no hosted service and no telemetry.
- Code is sent to the model provider you configure (the Claude Code CLI, or an API provider).
- Indexes and history are stored in your SQLite file or Postgres database.
- Webhook signatures are verified with your `MIRA_WEBHOOK_SECRET`.

### Hardening checklist

1. Set `MIRA_WEBHOOK_SECRET` (and `MIRA_RUNNER_SECRET`, if you use a separate runner) to long random values.
2. Set a strong admin password before exposing the dashboard.
3. Restrict ingress to the webhook endpoint, or use polling and expose nothing.
4. Keep private keys, API keys and `DATABASE_URL` in a secret manager; never commit them.
5. Run behind TLS; the Docker image does not terminate TLS.
6. With Postgres over a network, require TLS (`?sslmode=require`).

## CI

The workflow runs with a read-only token, uses no secrets and publishes nothing. This project publishes no packages or container images.
