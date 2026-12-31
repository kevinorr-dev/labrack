# `labrack` after its bootstrap

[`bin/labrack`](../bin/labrack) gets a release archive, checks its SHA-256 and starts the Python here with the `python3`
that the machine has. It needs only the standard library, from Python 3.9 on, and installs nothing on a node. Each file
says at its top what it is for.

## Where things run

A command has two parts. The **caller** (`caller.py`) is where it was typed: it asks questions, and keeps the files that
go to a guest or come back. The **job** (`jobs.py`) runs on the Proxmox node that has the guest. Typed on that node, both
are one process. With `--pve-host`, or when another node of the cluster has the guest, the caller copies the archive
there over SSH, which checks its SHA-256 again, and runs the job in it. Its directory on a node is
`/tmp/labrack.<random>`, which only root reads and which goes when the command ends.

In the guest, `rack` runs as the systemd unit `labrack-rack.service` (`worker.py`). It goes on without anyone watching.
The name is fixed, so systemd refuses a second worker. When it ends it records how in `/var/lib/labrack/outcome`, and
`labrack resume` reports that, follows a unit that still runs, or recovers what was cut off.

| Class | What it calls |
| --- | --- |
| `proxmox.Proxmox` | `pvesh`, `pct` and `pveam` on this node |
| `ssh.SSH` | `ssh`, to another machine that has Proxmox |

Tests replace them with the fakes in `gate/fake/`.

## What it may touch

`guests.py` lets a command go on only with a guest that has the tag `_+labrack` and not `_+lab`. `up` only creates
guests, and refuses a VMID that is taken. Until `rack` starts in a new guest, a failure destroys that guest again. From
then on it stays, and `labrack resume --vmid <id>` finishes it.

`remove` first copies a final backup to `~/.local/share/labrack/backups/` on the caller's machine and compares its
SHA-256 with that of the bundle `rack` verified. Without that nothing is removed, unless `--no-backup` was given.
`--destroy-guest` refuses while the guest has another app instance. If `rack` is missing, cleanup of a guest that
was never set up requires a successful check that `/opt/labrack` is absent. If it exists, restore the guest's
`/usr/local/bin/rack` before retrying, even with `--no-backup`.

## Settings

A flag comes before `LABRACK_<OPTION>` in the environment, and that before the same line in `labrack.env`:
`/etc/labrack/labrack.env` on a node, `~/.config/labrack/labrack.env` elsewhere. With `--pve-host`, the node's file fills
in what the caller's settings leave open. None is needed: the defaults are this node, its only active storage for
containers, `vmbr0`, DHCP and the next free VMID.

`--ip` takes `dhcp`, or `<address>/<prefix>,gw=<gateway>` with `,dns=<server>` when the guest can't reach the node's own
DNS server.

`LABRACK_GITHUB_API` and `LABRACK_DOCKER_HUB` are passed on to [`rack`](../ansible/README.md#environment).
