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

## How the code is built

- **Python decides.** Anything with a condition worth testing is Python: choosing a version or a VMID, checking
  ownership, the stages of an update, what to undo. Bash only starts programs, and Ansible only applies the state that
  it is given.
- **What is outside sits behind an interface.** Ansible, Docker, Proxmox and SSH, and downloads each have one small
  Python class that does the calls and nothing else. Code that decides receives it as an argument, so a test can pass a fake.
- **Entry points stay thin.** A file in `bin/` reads its arguments and calls modules that can be imported.
- **One purpose per file**, named for it. Split a file that has gained a second one.

## What finished means

- Each requirement of the issue has a test that fails without it, in the cheapest tier that can show it. What only the
  lab can show is left to the `Lab` issue, and the report says so.
- A failure partway leaves the earlier state or a clear way back, and the test shows which.
- `bash gate/test.sh` passes, and takes about as long as before.
- The docs nearest the change say what is true now, and nothing unused is left behind.

## The live lab

A Proxmox cluster is there for `Lab` issues to prove their work on while they build it. Create guests, break them and
rebuild them. The gate's fakes test what our code decides; the issue's own checks run on the real lab, never on a fake.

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

`bash gate/test.sh` runs the gate, and CI runs the same. It needs Python 3.13 or newer with its `venv` module, Git and
`zstd`; no Docker, Ansible, root or lab. The first run downloads the engine's pinned Ansible to `~/.cache/labrack-gate`,
and later ones need no network until a pin in `ansible/` changes. Tests use made-up values only. Read
[`gate/README.md`](gate/README.md) before writing a test: it says which tier a test goes in, how fakes work and how to
run one file. Evidence for one issue that later work doesn't need is a [proof](gate/proofs/README.md).

A new clone outside Sinew needs the hook and the pattern file set once:

```bash
git config core.hooksPath .githooks
git config labrack.redactFile <path to the private pattern file>
```
