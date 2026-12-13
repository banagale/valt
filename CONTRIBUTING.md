# Contributing

Open pull requests against `main`. For anything larger than a small fix,
open an issue first so we can agree on the approach. Keep commits atomic
and use conventional prefixes such as `feat:`, `fix:`, `docs:`,
`refactor:` and `test:`.

Start with [AGENTS.md](AGENTS.md) for the architecture, design principles,
development setup and checks. Report security issues as described in
[SECURITY.md](SECURITY.md), not in a public issue.

By contributing, you agree that your contribution is licensed under the
project's [license](LICENSE.md), FSL-1.1-MIT.

## Keep the sync protocol generic

Valt serves any tool. The `kind` field is an open string and tool-specific
data goes in `metadata`. Do not add tool-specific types, fields or endpoints
to the core API.

## Content hygiene

Tests, fixtures, docs, comments and sample output use abstract placeholder
data only. Do not commit real names, email addresses, organization or product
names, hostnames, URLs, local paths, API keys or task IDs from your own work.
Use neutral stand-ins such as `user@example.test`, `valt.example.com`,
`example/repo` and `vlt_example_0000`.
