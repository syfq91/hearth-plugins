# OpenSubsonic Compatibility Plugin

Plugin ID: `org.hearth.plugins.opensubsonic`

Exposes Hearth music libraries, playlists, cover art, scrobbling, favorites,
bookmarks, and play queues over an OpenSubsonic-compatible REST API (`/rest/*`
and `/rest/*.view`). Capability: `api.router`.

## Client setup

Point an OpenSubsonic or Subsonic music client (such as Symfonium, Feishin,
Amperfy, DSub, Tempo, or Supersonic) at the Hearth server URL and sign in with a
Hearth account.

### Authentication

Because Hearth stores passwords as one-way Argon2id hashes, the plugin supports:

- Plaintext password (`p=<password>`)
- Hex-encoded password (`p=enc:<hex>`)
- OpenSubsonic API key (`apiKey=<jwt>` or `Authorization: Bearer <jwt>`)

Legacy Subsonic salted MD5 token authentication (`t` + `s`) is not supported
and returns Subsonic error code `41`. Configure your client to use plaintext/hex
password auth or API key auth.

## Supported OpenSubsonic Extensions

`getOpenSubsonicExtensions` advertises:

- `transcodeOffset` (`v1`)
- `formPost` (`v1`)
- `songLyrics` (`v1`)
- `apiKeyAuthentication` (`v1`)
- `indexBasedQueue` (`v1`)

## Configuration

| Setting | Default | Description |
| :--- | :--- | :--- |
| `server_name` | `Hearth` | Display name advertised to clients |
| `ignored_articles` | `The El La Los Las Le Les` | Leading articles ignored in artist indexes |
| `allow_transcoding` | `true` | Allow FFmpeg audio transcoding when `format`/`maxBitRate` is requested |
| `default_transcode_format` | `mp3` | Fallback format when `maxBitRate` is requested without `format` |
| `allow_unauthenticated_images` | `false` | Allow `getCoverArt` without credentials |
| `max_cover_art_size` | `2048` | Maximum pixel dimension for resized cover art |
| `token_ttl_days` | `365` | Lifetime of minted OpenSubsonic API key tokens (1–3650 days) |
