# labrack

Labrack installs and operates self-hosted apps on Proxmox. [`README.md`](README.md) is the map.

You are most likely a Sinew worker or reviewer. Sinew is the orchestrator that runs this repository's work from GitHub
issues, with nobody watching; [how that goes](README.md#how-this-repository-is-worked) is in the README. Your issue holds
the requirements, and this repository holds the rules and how things work now.

## Hard rules

- This repository, its issues, its pull requests and its releases are public. Never put a credential, or a value from
  `$LABRACK_LAB_DIR`, in any of them. Write a placeholder such as `<pve-node>`, or a documentation value
  (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`, `example.com`).
- Keep `.githooks/pre-push` on for every push. When it refuses one, rewrite the commits it names: a later commit that
  removes the value still publishes it.
- Labrack changes only what it owns: Proxmox guests with the exact tag `_+labrack`. Live work also stays
  within its issue's `May change`.

## The live lab

A Proxmox cluster is there for `Lab` issues to prove their work on while they build it. Create guests, break them and
rebuild them; a mock doesn't stand in for a check the lab can run.

- `$LABRACK_LAB_DIR/lab.yml` has the nodes, the networks, how to connect and what to do when a node doesn't answer.
- Other work shares the cluster. Leave every guest without the `_+labrack` tag alone, and other issues' guests too.
- Put real output that holds lab values in `$LABRACK_WORK_DIR`, and publish evidence with placeholders.

## Private lab files

| Variable | What it names |
| --- | --- |
| `LABRACK_LAB_DIR` | Lab facts (`lab.yml`). Read-only; report a wrong or missing fact, and the operator updates it. |
| `LABRACK_WORK_DIR` | Yours to write: run output, generated test credentials and notes that must stay private. Use one directory for each issue, `issue-<number>/`. |
| `LABRACK_REDACT_FILE` | The patterns `.sinew/redact` and the push hook use. Read-only. |

## Checks

`bash gate/test.sh` runs every suite, and CI runs the same. It needs Python 3.13 or newer with its `venv` module, Git
and `zstd`; no Docker, Ansible or root. Tests use made-up values only.

- The first run downloads the engine's pinned Ansible to `~/.cache/labrack-gate` (`LABRACK_GATE_CACHE` names another
  place). After that a run needs no network until a pin in `ansible/` changes.
- One suite is `python3 gate/test-update.py`, and one test of it `python3 gate/test-update.py Update.test_prompt`.
- [`gate/harness.py`](gate/harness.py) gives a test a whole guest in a temporary directory, with the real `rack` and
  Ansible. `gate/fake/` stands in for Docker and Mailpit, so real containers are for a `Lab` issue to prove.

A new clone outside Sinew needs the hook and the pattern file set once:

```bash
git config core.hooksPath .githooks
git config labrack.redactFile <path to the private pattern file>
```
