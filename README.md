# Labrack

Self-hosted apps on Proxmox: `labrack` creates a guest, and the guest installs, updates, backs up and restores its
own app. Labrack is at its foundation stage and has nothing to install yet.

| Path | What it holds |
| --- | --- |
| [`AGENTS.md`](AGENTS.md) | How to work in this repository |
| [`gate/`](gate/) | Tests that run on every pull request: `bash gate/test.sh` |
| [`.sinew/redact`](.sinew/redact) | Replaces private lab values in text before it is published |
| [`.githooks/pre-push`](.githooks/pre-push) | Refuses a push whose commits hold a private lab value |
