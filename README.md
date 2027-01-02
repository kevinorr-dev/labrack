# Labrack

Self-hosted apps on Proxmox: `labrack` creates a guest, and the guest installs, updates, backs up and restores its
own app. Both halves work, on Proxmox 9 and with one app, [Mailpit](ansible/roles/email-testing/mailpit/). The
[catalog](https://kevinorr-dev.github.io/labrack/) gives each app's install command. To try a checkout instead, build an
archive of it and use that:

```bash
release/archive.py v0.1.0-dev.1 /tmp/labrack-dev
bin/labrack up mailpit --archive /tmp/labrack-dev/labrack-v0.1.0-dev.1.tar.gz --pve-host <pve-node>
```

## Releases

Releases are immutable: a published tag and its assets never change, and a tag name is never used again. One workflow
([`release.yml`](.github/workflows/release.yml)) makes both kinds of release:

| Release | How it is made | What it is |
| --- | --- | --- |
| `v<next>-rc.<n>` | Every push to `main` | A prerelease for testing; never offered on the catalog site |
| `vX.Y.Z` | By hand on `main` | A production release, marked Latest, followed by a catalog site deploy |

`<next>` is `v0.1.0` until there is a production release, then the next minor version after the highest one by SemVer.

To test a release candidate, run the install command from that RC's GitHub release notes (it fetches that exact RC's
`labrack` script).

To promote a tested release candidate to a production release, run `release.yml` by hand on `main`. Leaving `candidate`
empty uses the newest published RC; leaving `version` empty strips its `-rc.<n>` (give `version` for a major or patch
release):

```bash
gh workflow run release.yml --ref main
gh workflow run release.yml --ref main -f candidate=v0.1.0-rc.3 -f version=v0.1.0
```

GitHub doesn't let a workflow's token tag a commit whose `.github/workflows/` differ from those of `main`, so promote
an RC from after their last change.

If uploading a release fails, rerun the release job with the same inputs. The draft keeps its confirmed uploads, and
the retry completes missing uploads before publishing. An empty `candidate` means the newest RC at the time of the run,
so if one was published since, start a new run and give the failed run's `candidate` and `version`.

Only a production release deploys the catalog site, from the newest production release's tag. When only the site job
fails, re-run the failed job: it deploys the site without publishing a release.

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
| [`bin/labrack`](bin/labrack) | The command on a Proxmox node or a workstation: gets a release, checks it and starts `node/` |
| [`node/`](node/README.md) | What `labrack` does: guests, their Notes, and `rack` inside them |
| [`release/archive.py`](release/archive.py) | Builds the archive, the script and the `SHA256SUMS` of a release |
| [`release/publish.py`](release/publish.py) | Publishes a release: [`tags.py`](release/tags.py) names it, [`github.py`](release/github.py) calls GitHub |
| [`site/generate.py`](site/generate.py) | Writes the catalog site (`index.html` and `catalog.json`) from the newest production release |
| [`.github/workflows/`](.github/workflows/) | The gate on pull requests and the release and site workflow |
| [`bin/rack`](bin/rack) | The command inside a guest: `rack --help` lists what it does |
| [`bin/rack-engine`](bin/rack-engine) | What `rack` starts: the engine of one release |
| [`ansible/`](ansible/) | How the engine works, its playbooks, and how to add an app |
| [`ansible/roles/`](ansible/roles/) | The apps: `<category>/<role>/apps/<app>.yml` |
| [`gate/`](gate/README.md) | Tests that run on every pull request, by tier, and the proofs kept from earlier work |
| [`gate/affected.py`](gate/affected.py) | Which apps the changes between two commits affect |
| [`.sinew/redact`](.sinew/redact) | Replaces private lab values in text before it is published |
| [`.githooks/pre-push`](.githooks/pre-push) | Refuses a push whose commits hold a private lab value |
