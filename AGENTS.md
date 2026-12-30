# labrack

Labrack installs and operates self-hosted apps on Proxmox. [`README.md`](README.md) is the map.

The design is `$LABRACK_LAB_DIR/architecture-plan.md`. Read the sections your issue touches before you build.
When the work contradicts the design, report it with the evidence.

## Hard rules

- This repository, its issues, its pull requests and its releases are public. Never put a credential, or a value from
  `$LABRACK_LAB_DIR`, in any of them. Write a placeholder such as `<pve-node>`, or a documentation value
  (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`, `example.com`).
- Keep `.githooks/pre-push` on for every push. When it refuses one, rewrite the commits it names: a later commit that
  removes the value still publishes it.
- Labrack changes only what it owns: Proxmox guests with the exact tag `_+labrack`, and what the design's ownership
  boundary lists. Live work also stays within its issue's `May change`.

## Private lab files

| Variable | What it names |
| --- | --- |
| `LABRACK_LAB_DIR` | Lab facts (`lab.yml`) and the design. Read-only; report a wrong or missing fact, and the operator updates it. |
| `LABRACK_WORK_DIR` | Yours to write: run output, generated test credentials and notes that must stay private. Use one directory for each issue, `issue-<number>/`. |
| `LABRACK_REDACT_FILE` | The patterns `.sinew/redact` and the push hook use. Read-only. |

## Checks

`bash gate/test.sh` runs every suite, and CI runs the same. It needs Python 3 and Git. Tests use made-up values only.

A new clone outside Sinew needs the hook and the pattern file set once:

```bash
git config core.hooksPath .githooks
git config labrack.redactFile <path to the private pattern file>
```
