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

After a successful login the plugin sets a signed `hearth_opds_session` cookie.
Clients that keep cookies then stop re-sending Basic credentials on every cover
or download request, and do not prompt again when a subrequest omits the header.
The cookie is `HttpOnly`, `SameSite=Strict`, scoped to `/opds`, and signed with
Hearth's JWT key. A password change bumps `token_version` and revokes it. Set
`session_cookie_days` to `0` to disable it. Clients without a cookie jar still
authenticate with Basic on each request.

When Hearth sits behind a reverse proxy, set `public_url` in plugin settings to
the exact external URL the reader uses. Feed links then use that origin for
every href, including `self`, `next` and `previous`. When
`HEARTH_TRUST_PROXY_HEADERS` is on, the plugin also honors
`X-Forwarded-Proto` and `X-Forwarded-Host`.

## Endpoints

| Path | Purpose |
| :--- | :--- |
| `/opds` | Navigation feed |
| `/opds/books` | Acquisition feed (`page`, `pageSize`, `sort`, `letter`, `favorite`, plus `library_id`, `author_id`, `series_id`) |
| `/opds/books/letters`, `/opds/books/letter/{letter}` | Alphabetical index and books by initial (`00` for all) |
| `/opds/genres`, `/opds/genres/{genreId}` | Genre navigation and genre book feed |
| `/opds/folders`, `/opds/folders/{folderId}` | Library/directory navigation and folder book feed |
| `/opds/search?q={searchTerms}` | Search feed; `/opds/search/{terms}` also works |
| `/opds/osd` | OpenSearch description |
| `/opds/cover/{id}`, `/opds/thumbnail/{id}` | Cover images |
| `/opds/download/{id}?format=epub` | Book file with HTTP Range support |
| `/opds/stream/{id}?page={pageNumber}&width={maxWidth}` | OPDS-PSE page images |
| `/opds/progression/{id}` | OPDS Progression GET/PUT |
| `/opds/authentication.json` | OPDS Authentication Document |
| `/opds/optimized` | Optimized navigation feed (when enabled) |
| `/opds/optimized/books`, `/opds/optimized/search`, `/opds/optimized/osd` | Optimized acquisition, search, OpenSearch |
| `/opds/optimized/books/letter/{letter}`, `/opds/optimized/genres`, `/opds/optimized/folders` | Optimized navigation variants |
| `/opds/optimized/download/{id}` | EPUB with oversized images downscaled |
| `/opds/optimized/cover/{id}`, `/opds/optimized/thumbnail/{id}`, `/opds/optimized/stream/{id}`, `/opds/optimized/progression/{id}` | Same operations under the optimized prefix |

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

## Optimized EPUB catalog

When `enable_optimized_epub` is on, a second catalog lives at `/opds/optimized`.
It mirrors the root catalog's navigation, including genres and folders, and
keeps its links under that prefix. Point an OPDS reader directly at
`/opds/optimized`; the root feed does not advertise it.

EPUB entries in the optimized catalog advertise an acquisition link to
`/opds/optimized/download/{id}`. Non-EPUB books keep the normal download link.
On first download the plugin repacks the EPUB with raster images whose long edge
exceeds `optimized_max_image_size` downscaled. Entry names, image formats and
archive structure are preserved, so internal references and reading progress
still work. The original file is never modified.

The repacked copy is cached under `<data_dir>/cache/opds-optimized`. The cache key
includes book id, source size and mtime, max image size, quality and a format
version; changing settings produces a new variant. The cache holds up to 256
entries. An EPUB with DRM, a fixed layout, a missing `mimetype` entry, or no
oversized images is served unchanged from its original path. All optimized
endpoints return `404` when the feature is disabled.

## Configuration

| Setting | Default | Description |
| :--- | :--- | :--- |
| `feed_page_size` | `50` | Entries per acquisition feed page (1–500) |
| `thumbnail_width` | `240` | Cover thumbnail width in px (50–1000) |
| `enable_page_streaming` | `true` | Expose PSE links and the stream endpoint |
| `enable_progression` | `true` | Expose progression links and endpoints |
| `max_page_width` | `2000` | Upper bound for streamed page width (50–4096) |
| `public_url` | `""` | External base URL for every feed link behind a proxy |
| `session_cookie_days` | `7` | Signed OPDS session cookie lifetime in days; `0` disables it (0–365) |
| `enable_optimized_epub` | `false` | Enable the `/opds/optimized` catalog and EPUB downscaling |
| `optimized_max_image_size` | `1600` | Long-edge limit for downscaled EPUB images (1–4096) |
| `optimized_image_quality` | `82` | Encoding quality for downscaled EPUB images (1–89) |

Page streaming and progression are on by default. Turning one off removes its
feed links and makes its endpoints return `404`. The optimized catalog is off
by default.

See the [repository README](../README.md) for installation and test commands.
