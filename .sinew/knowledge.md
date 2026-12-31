## Let a subprocess use the session's GitHub identity

**Applies to.** Read-only local probes of programs that call `gh` as a subprocess, including `site/generate.py`.
**Symptom.** `To get started with GitHub CLI, please run:  gh auth login`
**Cause.** The session wraps direct `gh` calls, while a child process resolves `gh` on PATH. A wrapper that leaves its own directory on PATH makes Sinew resolve the same wrapper when it looks for the underlying executable.
**Do.** Save the original PATH in a task-specific environment variable. Prepend a temporary executable `gh` that restores the saved PATH before running `exec sinew gh "$@"`.
**Why not code.** GitHub Actions already supplies `GH_TOKEN`, and the local probe needs the session's identity.
