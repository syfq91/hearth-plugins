# Simkl Plugin

Plugin ID: `org.hearth.plugins.simkl`

Syncs Hearth watch state with Simkl per user. It pushes watched and unwatched
events to Simkl and imports Simkl history back into Hearth. Capabilities:
`scrobbler`, `api.router`, `task`, and `scheduled`.

## Administrator setup

Register an AUTH V2 application at <https://simkl.com/applications>, then set
the plugin configuration in the Hearth dashboard or through
`PUT /api/v1/plugins/org.hearth.plugins.simkl/config`.

| Setting | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `client_id` | yes | — | Client ID of the AUTH V2 app |
| `client_secret` | no | `""` | Secret for Server apps; leave empty for TV/device apps |
| `base_url` | no | `https://api.simkl.com` | Simkl API base URL |
| `timeout_seconds` | no | `10` | Outbound request timeout, 1–60 seconds |

Without `client_id`, the plugin stays in `config_required` state and exposes no
user routes.

## User flow

Users link their own Simkl account from the Profile page. The plugin uses the
Simkl device authorization flow: start a link, show the user code, then poll
until the user approves. Tokens are stored per user, never in plugin config, so
admin config endpoints and secret masking never expose them.

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/v1/simkl/status` | Whether the current user is linked |
| `POST` | `/api/v1/simkl/link/start` | Start a device link and return the PIN |
| `POST` | `/api/v1/simkl/link/complete` | Poll once; returns `pending` with an interval while waiting |
| `POST` | `/api/v1/simkl/link/cancel` | Discard a pending link |
| `DELETE` | `/api/v1/simkl/link` | Unlink and revoke the stored token |
| `GET`, `PUT` | `/api/v1/simkl/settings` | Read or update per-user mirroring settings |
| `POST` | `/api/v1/simkl/sync` | Queue a full watch-history sync |
| `POST` | `/api/v1/simkl/import` | Queue a history import |
| `POST` | `/api/v1/simkl/import/reset` | Reset import cursors and run a full import |
| `POST` | `/api/v1/simkl/import/check` | Run an import check |
| `GET` | `/api/v1/simkl/import/status` | Last import result and timestamps |

## Per-user settings

`GET`/`PUT /api/v1/simkl/settings` and the Profile page expose:

| Field | Default | Effect |
| :--- | :--- | :--- |
| `scrobble_movies` | `true` | Push movie watch events |
| `scrobble_shows` | `true` | Push series, season, and episode events |
| `sync_watched_marks` | `true` | Mirror manual watched toggles |
| `min_length_minutes` | `5` | Skip items shorter than this |
| `auto_import` | `false` | Enable scheduled history import |
| `auto_import_hours` | `24` | Minimum hours between automatic imports |

Manual season or series unmarks are not mirrored, because they would wipe a
whole show from Simkl. Playback auto-watches and manual toggles are both
carried through the durable `scrobble.plugin` job queue. HTTP 409 from Simkl is
treated as an already-recorded watch. A rejected token is cleared so the user
is asked to link again.

## History import

The plugin implements both `task` and `scheduled`. A full import reads
`/sync/all-items`; incremental runs check `/sync/activities` and use the last
`activities.all` value as a watermark. Imports only mark items played; they
never unmark an existing watch. When `auto_import` is on, the scheduler ticks
every five minutes and queues a check at the user's configured interval.

State lives in Hearth's `settings` table under these keys:

- `simkl.link.<user_id>` — pending device code
- `simkl.token.<user_id>` — access and refresh tokens
- `simkl.settings.<user_id>` — per-user mirroring settings
- `simkl.import.<user_id>` — cursors and last import result

See the [repository README](../README.md) for installation and test commands.
