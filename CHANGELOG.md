# Changelog

All notable changes to Valt are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.1.0] - 2026-12-19

First public release. Valt is a self-hostable sync server with a Python SDK and CLI, for command-line tools that keep their data locally.

- A FastAPI and PostgreSQL server you run with Docker Compose, with an isolated schema for each user.
- An idempotent push and pull protocol with cursors, plus full-text search across entries.
- A client SDK (`valt.client`) and a `valt` CLI for setup, scripting and debugging.
- A web dashboard for accounts and API keys.

Install the client with `uv tool install valt-sync`. The command and the Python package are both named `valt`. Run the server from a source checkout, as the README describes.

Licensed under FSL-1.1-MIT.
