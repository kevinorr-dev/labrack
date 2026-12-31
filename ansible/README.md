# The engine

What runs inside a guest. `rack` ([`bin/rack`](../bin/rack)) finds the engine release that installed an app and starts
its `rack-engine` ([`bin/rack-engine`](../bin/rack-engine)), which only calls the Python in
`plugins/module_utils/labrack/`. That decides what to do, records it in `state.json`, and runs the playbooks here for
each step.

| Path | What it holds |
| --- | --- |
| `playbooks/` | One for each command. Each run does one step, named by `labrack_step`. |
| `tasks/` | What every app shares: Compose deploy, release lookup, backup, restore, health check |
| `roles/<category>/<role>/` | One role, for one or more apps |
| `plugins/` | The masking callback, the modules, and the engine's Python, which the modules use too (`module_utils/labrack/`) |
| `requirements.txt`, `collections/manifest.json`, `engine.json` | The pinned Ansible, collections and pip, each with its SHA-256 |

In `module_utils/labrack/`, `cli.py` finds the command, the instance and the engine. Each command has a file of its own,
and `deployment.py` and `recovery.py` are what they share: moving an instance to a version, and bringing it back.
`instance.py` and `state.py` keep `state.json`. What is outside the process sits behind four classes, which
`outside.py` puts together and every command receives, so that a test can pass fakes:

| Class | What it calls |
| --- | --- |
| `playbooks.Ansible` | `ansible-playbook`, and the runtime that it needs |
| `containers.Docker` | `docker`, to see, stop and start an app's containers |
| `fetch.Web` | HTTP, for releases, registries and downloads |
| `bundle.Zstd` | `zstd`, which bundles are compressed with |

## In the guest

| Path | What it holds |
| --- | --- |
| `/usr/local/bin/rack` | The shim. It replaces itself only with a newer one that reads every state it does. |
| `/opt/labrack/engine/<release>/` | An engine. Those that no app uses are removed after an update. |
| `/opt/labrack/runtime/<key>/` | The Ansible that engines with the same pins share, built when it is first needed |
| `/opt/labrack/apps/<app>/<instance>/` | `settings.yml`, `secrets.yml`, `state.json`, `data/`, `backups/`, and the rendered `docker-compose.yml` |
| `/var/log/labrack/<app>/<instance>/` | One log for each run, the last 30 |

## Operations

There are no lock files. A command that changes an instance first writes `pending_operation` to `state.json`: what it
is, how far it got, and which process it belongs to. It writes only when `state.json` is still what it last read, so of
two commands that start together one is refused. (While it compares and writes, it holds a kernel lock on the `apps/`
directory itself. What deletes leftovers, old backups and unused engines holds the same lock, so nothing is claimed in
between.) The next command finds one whose process is gone, and brings the instance back before it does anything else.
`rack recover` does only that.

| Update stage | What happens | When it fails or is cut off |
| --- | --- | --- |
| `preflight` | Look up the releases, check the settings, secrets and disk, download the engine and images | Dropped; nothing had changed |
| `backing_up` | Stop the app, write and verify `backups/pre-update-<time>.tar.zst` | The partial or published backup is discarded and the app started again |
| `applying` | Create the target's containers with restart policy `no` | Backup, version and engine are put back |
| `verifying` | Start them and check the app's health | The same |
| `committed` | Set the normal restart policy, record the new version | Finished, not undone |

If a full disk prevents claiming an interrupted `backing_up` operation, recovery holds the same directory lock
while it removes the unfinished output and restarts the recorded containers. If it still cannot clear the operation,
free space and run `rack recover` again. From `applying` on, the verified backup stays available for rollback.

A restore goes through the same stages except `committed`: its last deploy, with the normal restart policy, is still
part of `verifying`, so until the restore has ended a failure puts everything back.

A host directory outside the instance can have other writers. A restore puts files only into an empty one, replaces
nothing there, and records in `.old-<id>/` what it put. Files that something else added or changed stay.

When undoing a restore or discarding a published backup, `rack` moves each candidate to private storage on the
same filesystem and checks its identity there before deleting it. Recovery resumes interrupted moves. If another
writer replaced the entry, `rack` puts the replacement back. If a newer entry has taken the name too, `rack`
keeps both and prints the private path of the displaced entry (`.labrack-withdraw*`).

When putting it back fails too, the state is `recovery_failed` and the app stays stopped. `rack recover` tries again,
and `rack restore <bundle>` starts from any bundle. `rack install`, `rack restore` and `rack remove` replace a failed
recovery only when they succeed: until then `failed_before` keeps it, with its backup, and `rack recover` still works.

A bundle is a `.tar.zst` with `data/`, `settings.yml`, `secrets.yml`, `mounts/` when asked for, and `bundle.json`. It
holds the app's secrets, so treat it as one. A restore takes the version from it, but never the image's repository, nor
a Compose file or unit: those come from the engine.

## Adding an app

An app is one manifest, `roles/<category>/<role>/apps/<app>.yml`, whose file name is its ID.
[Mailpit's](roles/email-testing/mailpit/) shows every part, and `module_utils/labrack/manifest.py` checks them. A role
has:

| File | What it does |
| --- | --- |
| `tasks/docker.yml` | Write what the template refers to, then include `{{ labrack_tasks }}/compose-deploy.yml` |
| `tasks/backup.yml` | Before a backup of a running app: save what can't be copied while it is in use, and name it in `labrack_replace` |
| `tasks/restore.yml` | Check the unpacked data in `labrack_staging`, before anything is replaced |
| `templates/docker-compose.yml.j2` | The containers. Pass every value through `compose_string`, and use `labrack_restart` as the policy. |
| `tests/<app>.yml` | Settings and facts to render the template with, and what must come out |

`rack-engine` gives the playbooks these variables. It has checked them, and Ansible never treats their text as a
template.

| Variable | |
| --- | --- |
| `labrack_app`, `labrack_instance`, `labrack_project` | The names; the last is the Compose project |
| `labrack_dir`, `labrack_role`, `labrack_tasks` | The instance's directory, the role's, and `tasks/` |
| `labrack_version`, `labrack_artifacts` | The version, and for each component its image, tag and digest |
| `labrack_settings`, `labrack_ports`, `labrack_volumes`, `labrack_health` | From the manifest and `settings.yml` |
| `labrack_state`, `labrack_restart` | What `compose-deploy.yml` brings the containers to |

Secrets are not among them: a role reads `secrets.yml` itself, in a task with `no_log`.

The callback masks every value in `secrets.yml`, and every argument, environment value and loop item of a task with
`no_log`, in all later output too. It masks whole values, however short. So give a secret that is in no `secrets.yml` an
argument of its own, not a place in a longer command line, and keep ordinary values out of tasks with `no_log`.

## Compatibility between releases

An update is run by the installed engine with the new engine's playbooks. `contract` in `engine.json` numbers what they
have to agree on: the playbooks' names, steps and variables, and the `state.json` fields. A change that breaks it raises
the number, and an engine refuses to hand over to another number.

## Environment

For tests and mirrors: `LABRACK_PREFIX` puts every guest path under another directory, and `LABRACK_GITHUB_API` and
`LABRACK_DOCKER_HUB` replace the addresses that releases and images are looked up at.
