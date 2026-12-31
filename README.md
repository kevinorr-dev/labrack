# Labrack

Self-hosted apps on Proxmox: `labrack` creates a guest, and the guest installs, updates, backs up and restores its
own app. Labrack is at its foundation stage and has nothing to install yet.

## How this repository is worked

Labrack is built autonomously. A person decides what to build and writes it as GitHub issues; LLM coding agents do the
work, from the first commit on a branch to the merge.

**Sinew** is the orchestrator that runs those agents. It is a separate private project, and its GitHub Apps are the bot
accounts seen here:

| Account | What it does |
| --- | --- |
| `sinew-spindle` | The service: starts each queued issue, tracks it, and merges what passes |
| `sinew-flexor` | The worker: does the issue's work and opens the pull request |
| `sinew-extensor` | The reviewer: a separate session that approves the work or requests changes |

1. An issue is checked and reviewed before it is queued. It holds everything its worker needs, because nobody is there
   to ask once it runs.
2. A worker takes it in a fresh session, on its own branch.
3. CI has to pass, and the reviewer has to approve the exact commit that merges.
4. Sinew squash-merges the pull request. A worker that can't go on reports the issue as blocked, and the person decides.

| Issue type | What comes out |
| --- | --- |
| `Code` | One change to this repository |
| `Lab` | Behavior proved on the live lab, with the code fixed until it passes |
| `Research` | One question answered, with evidence |
| `Run` | A known procedure carried out, such as a release |

`Goal`, `Objective` and `Defect` issues group these into larger work.

### The lab

Workers have a real Proxmox cluster to develop against. Labrack creates guests on it, installs apps, breaks them and
restores them, so a change is proved on real hosts before it merges. The cluster's addresses and names stay private.

## Where things are

| Path | What it holds |
| --- | --- |
| [`AGENTS.md`](AGENTS.md) | How to work in this repository |
| [`gate/`](gate/README.md) | Tests that run on every pull request, by tier, and the proofs kept from earlier work |
| [`.sinew/redact`](.sinew/redact) | Replaces private lab values in text before it is published |
| [`.githooks/pre-push`](.githooks/pre-push) | Refuses a push whose commits hold a private lab value |
