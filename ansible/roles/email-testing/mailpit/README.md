# Mailpit

[Mailpit](https://mailpit.axllent.org) catches the email your applications send and shows it in a web UI. It delivers
nothing, so it is safe to point a test system at it.

| Port | Setting | What it is |
| --- | --- | --- |
| 8025 | `http_port` | Web UI and API |
| 1025 | `smtp_port` | SMTP, without encryption or sign-in |

## Settings

`settings.yml` holds only what differs from the defaults. After changing it, or `secrets.yml`, run
`rack install --app mailpit`: it applies the change and keeps the installed version.

| Setting | Default | |
| --- | --- | --- |
| `http_port` | `8025` | |
| `smtp_port` | `1025` | |
| `max_messages` | `500` | The oldest messages beyond this many are deleted. `0` keeps all. |
| `label` | empty | Text shown in the web UI, to tell instances apart. |

| Secret | |
| --- | --- |
| `ui_auth` | `user:password` for the web UI and API, without spaces. Without it, anyone who can reach the port can read the mail. |

## Data

The messages are in one SQLite database, `data/mail/mailpit.db`. `rack backup` copies it while Mailpit runs, with
SQLite's own online backup.

## Tests

[`tests/mailpit.yml`](tests/mailpit.yml) has the settings that [`gate/integration/test-catalog.py`](../../../../gate/integration/test-catalog.py)
renders the Compose file with.
