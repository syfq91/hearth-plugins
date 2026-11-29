# OPDS Feed Plugin

Plugin ID: `org.hearth.plugins.opds`

Serves Hearth books and comics as OPDS 1.2 Atom feeds. It supports the OPDS
Page Streaming Extension (OPDS-PSE) for comics and PDFs, and the OPDS
Progression 1.0 draft for reading-position sync across clients.

## Connect a reader

Point an OPDS 1.x reader at `${baseUrl}/opds`.

Authentication uses HTTP Basic credentials for a Hearth account. Hearth access
tokens (`Authorization: Bearer`) work too. An unauthenticated request gets a
`401` carrying an OPDS Authentication Document, which clients use to prompt for
a username and password.

When Hearth sits behind a reverse proxy, set `public_url` in plugin settings to
the external base URL. Feed links then use that host instead of the request host.

## Endpoints

| Path | Purpose |
| :--- | :--- |
| `/opds` | Navigation feed |
| `/opds/books` | Acquisition feed (`page`, `pageSize`, `sort`, `letter`, `favorite`, plus `library_id`, `author_id`, `series_id`) |
| `/opds/search?q={searchTerms}` | Search feed; `/opds/search/{terms}` also works |
| `/opds/osd` | OpenSearch description |
| `/opds/cover/{id}`, `/opds/thumbnail/{id}` | Cover images |
| `/opds/download/{id}?format=epub` | Book file with HTTP Range support |
| `/opds/stream/{id}?page={pageNumber}&width={maxWidth}` | OPDS-PSE page images |
| `/opds/progression/{id}` | OPDS Progression GET/PUT |
| `/opds/authentication.json` | OPDS Authentication Document |

Acquisition feeds are paginated with `page` (1-based) and `pageSize`. `next` and
`previous` links are included when applicable.

## OPDS-PSE

The feed declares the `http://vaemendis.net/opds-pse/ns` namespace. Each
streamable book carries an acquisition link with:

- `rel="http://vaemendis.net/opds-pse/stream"` and `type="image/jpeg"`
- `href` containing `{pageNumber}` and `{maxWidth}` placeholders
- `pse:count` with the total page count
- `pse:lastRead` and `pse:lastReadDate` when Hearth has reading progress

Pages are numbered from `0` to `count - 1`. The endpoint returns one JPEG per
request. `width` is capped by `max_page_width` and never exceeds 4096 px.

Supported formats: `.cbz`, `.zip`, `.cbr`, and `.pdf`. Page order matches
Hearth's own comic page extraction, which sorts image entries naturally and
skips metadata files such as `ComicInfo.xml`. EPUB and other reflowable formats
get no PSE link.

## OPDS Progression

Each book entry advertises:

```xml
<link rel="http://opds-spec.org/progression"
      type="application/opds-progression+json"
      href="{baseUrl}/opds/progression/{bookId}"/>
```

`GET` returns a progression document, or a successful empty payload when the
book has never been opened. `PUT` accepts a document with `modified`,
`device`, and `progression` (0 to 1), plus optional `title` and `references`.
Responses use `Cache-Control: no-store` because positions are personal.

Documents map to Hearth's per-user `BookProgress` table: `progression` comes
from the percentage, `modified` from the update time, and `device.name` from the
reporting device. References beginning with `#` round-trip through the
`locator` field; an incoming `#page=N` reference also drives `pse:lastRead`.
Reaching 99% marks the book completed in Hearth.

A `PUT` older than the stored position returns `409` with a Problem Details
object of type `https://registry.opds.io/error#progression-date`. Other
failures use the spec's `progression-invalid-payload` and
`progression-incorrect-user` types.

## Configuration

| Setting | Default | Description |
| :--- | :--- | :--- |
| `feed_page_size` | `50` | Entries per acquisition feed page (1–500) |
| `thumbnail_width` | `240` | Cover thumbnail width in px (50–1000) |
| `enable_page_streaming` | `true` | Expose PSE links and the stream endpoint |
| `enable_progression` | `true` | Expose progression links and endpoints |
| `max_page_width` | `2000` | Upper bound for streamed page width (50–4096) |
| `public_url` | `""` | External base URL for feed links behind a proxy |

Both features are on by default. Turning one off removes its feed links and
makes its endpoints return `404`.

See the [repository README](../README.md) for installation and test commands.
