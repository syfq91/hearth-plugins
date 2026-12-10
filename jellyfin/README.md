# Jellyfin Compatibility Plugin

Plugin ID: `org.hearth.plugins.jellyfin`

Exposes Hearth libraries, playback, artwork, and user state through an API that
Jellyfin clients understand. Capability: `api.router`. The plugin mounts its
routes at the application root, alongside `/api/v1`, so existing Jellyfin and
Emby clients can point at the Hearth server address without a prefix.

## Client setup

Point a Jellyfin client at the Hearth server URL and sign in with a Hearth
account. The plugin implements Jellyfin's `POST /Users/AuthenticateByName` flow
and accepts the `X-Emby-Authorization` / `X-Emby-Token` headers clients send.

Session tokens are JWTs scoped to the `hearth-jellyfin` audience and signed with
Hearth's installation key. They are not stored in plugin files, so they survive
restarts and plugin relocation. Changing Hearth's installation key or a user's
token version invalidates them.

## Client compatibility

This plugin exposes the Jellyfin API only. It does not serve the Jellyfin web
client (`jellyfin-web`). Clients that render their own login UI and call the API
directly can sign in to Hearth. Findroid (`dev.jdtech.jellyfin`) is one verified
example. Jellyfin Android TV (`org.jellyfin.androidtv`) is a native client and
works through the same API, including direct playback: its player sends no
credentials on direct-stream requests (matching a real Jellyfin server), which
the `allow_unauthenticated_streams` setting accommodates.

The official Jellyfin Android app (`org.jellyfin.mobile`, 2.x) is a WebView
wrapper around the server's web client. It loads the server root, then expects
a `main.<hash>.bundle.js` bundle to signal that the web client is ready. Hearth
serves its own dashboard at that path, so the app never reaches its login form
and reports "Connection cannot be established" after its startup timeout. The
same failure occurs with other clients that require a server-hosted Jellyfin web
client. Serving `jellyfin-web` from the server is required for those clients.

## Configuration

An administrator can change these values in the Plugins page or through
`PUT /api/v1/plugins/org.hearth.plugins.jellyfin/config`.

| Setting | Default | Description |
| :--- | :--- | :--- |
| `server_name` | `Hearth` | Name returned by `/System/Info/Public` |
| `advertised_version` | `12.4.0` | Version string advertised to clients |
| `advertised_server_url` | (empty) | Public base URL advertised to clients. Set this behind a reverse proxy when the address derived from the request is wrong (for example internal host or plain `http`). Empty uses the request URL. |
| `token_ttl_days` | `30` | Lifetime of Jellyfin session tokens (1–365 days) |
| `allow_transcoding` | `true` | Permit HLS transcoded streams |
| `allow_unauthenticated_images` | `true` | Allow artwork without a token; some clients require this |
| `allow_unauthenticated_streams` | `true` | Allow direct-play streams without a token, as a real Jellyfin server does; Jellyfin Android TV depends on this. Set `false` to require a token on every stream |
| `expose_public_users` | `false` | List accounts on `/Users/Public` |

Configuration is read on every request through the plugin manager, so changes
take effect without reloading the plugin.

## Endpoint groups

| Path | Purpose |
| :--- | :--- |
| `/System/Info`, `/System/Ping`, `/Branding/*`, `/QuickConnect/Enabled` | Server discovery |
| `/Users/AuthenticateByName`, `/Sessions/Logout`, `/Users/{id}` | Authentication and accounts |
| `/UserViews`, `/Items`, `/Items/Latest`, `/Items/Resume` | Library browsing and search |
| `/Shows/*`, `/Movies/*`, `/Artists`, `/Genres`, `/Search/Hints` | Type-specific browsing |
| `/Items/{id}/Images/*` | Artwork |
| `/Items/{id}/PlaybackInfo`, `/Videos/{id}/stream`, `/Audio/{id}/stream` | Playback |
| `/Videos/{id}/master.m3u8` | HLS manifests |
| `/Videos/{id}/.../Subtitles/.../Stream.vtt` | Subtitle streaming |

All endpoints use Hearth's own access checks: library grants, content ratings,
user state, and path validation. Login attempts use Hearth's shared rate
limiter.

## Implementation notes

The helper package is `hearth_jellyfin`. It contains the router, Jellyfin-style
DTO mapper, authentication helpers, and the shared configuration model. Keeping
the config model in one package matters: Hearth loads the entrypoint under a
synthetic module name, so defining the config class in `plugin.py` would create
a second class object and make configuration checks fail.

This plugin calls internal Hearth services (`app.services.transcode.*`,
`app.services.subtitles`, `app.services.playback_state`, and others). Tests in
this repository run against a Hearth checkout to catch signature drift.

See the [repository README](../README.md) for installation and test commands.
