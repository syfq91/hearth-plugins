# Feasibility Study: Moving the Jellyfin Compatibility Plugin

**Source:** `hearth/plugins/jellyfin` in the Hearth repository
**Target:** `jellyfin/` in this repository
**Date:** 2026-11-29

## 1. Verdict

Feasible. The move is mechanical and closely matches the Simkl migration. No
Hearth core code needs to change. Estimated effort: half to one developer day,
including tests and documentation.

One latent defect should be fixed during the move: plugin configuration is
currently read through a second copy of the config class, so administrator
settings are silently ignored. Details in section 4.3.

## 2. What moves

| Item | Size | Notes |
| :--- | ---: | :--- |
| `plugin.json` | 67 lines | Manifest, no required config fields — plugin is active by default |
| `plugin.py` | 64 lines | `ApiAdapterPlugin` entrypoint |
| `auth.py` | 194 lines | Jellyfin token mint/validate and user resolution |
| `mapper.py` | 548 lines | ORM-to-DTO mapping |
| `router.py` | 1526 lines | ~90 Jellyfin-compatible endpoints |
| `__init__.py` | 5 lines | Re-exports `JellyfinConfig`, `JellyfinPlugin` |
| `tests/unit/test_jellyfin_plugin.py` | 225 lines | 4 tests |
| `tests/integration/test_jellyfin_api.py` | 304 lines | 2 tests |

Total: 2337 lines of plugin code, 529 lines of tests.

## 3. Coupling audit

### 3.1 Plugin contract — safe

`plugin.py` uses `app.core.plugins.base.ApiAdapterPlugin`, `PluginContext`, and
`PluginManifest`. The router is discovered and mounted by Hearth exactly as the
Simkl and OPDS routers are. Plugin routes have no path prefix, so they stay at
`/System/Info/Public`, `/Items`, `/Users/...` after the move. Hearth's own API
lives under `/api/v1`, so there is no route collision.

### 3.2 Server APIs — safe in practice

The plugin imports `app.core.config`, `app.core.deps`, `app.core.errors`,
`app.core.ids`, `app.core.locks`, `app.core.passwords`, `app.core.secrets`,
`app.core.tokens`, `app.db.base`, `app.db.models`, and `app.db.session`. These
are the same categories Simkl already uses from this repository. Hearth stays
on `sys.path`, so imports resolve unchanged.

### 3.3 Internal services — the main maintenance risk

The plugin reaches into internals that have no plugin-facing contract:

- `app.api.v1.stream.stream_media_file`
- `app.services.media.probe`, `app.services.playback_state`,
  `app.services.subtitles`, `app.services.ratings`, `app.services.libraries`
- `app.services.transcode.capabilities`, `.decision`, `.profile`, `.session`
- `app.core.locks.LoopAwareLock` for a module-level `_STATE_LOCK`

These are not blocked by the move, but a signature change in any of them breaks
the external plugin until it is updated here. Pin `min_hearth_version` and keep
the test suite in this repository pointed at a Hearth checkout so drift is
caught before release.

### 3.4 Runtime state — safe

Configuration is resolved at request time through
`request.app.state.plugin_manager` (`router.py:117-125`). The plugin manager,
session factory, keys, and login limiter all live on FastAPI app state. The
transcode session manager is obtained through `get_session_manager(settings)`,
which Hearth starts before plugin discovery. None of this depends on the plugin
directory being inside the Hearth checkout.

### 3.5 Reverse coupling — none

No Hearth core module imports the Jellyfin plugin. Remaining references are
tests, documentation, one `CHANGELOG.md` entry, and a comment in
`app/services/transcode/builder.py` that mentions Jellyfin behavior. Deleting
the built-in directory therefore needs no core edits.

## 4. Required changes

### 4.1 Layout and imports

Use the same pattern as the other plugins in this repository:

```text
jellyfin/
  README.md
  plugin.json
  plugin.py                  # entrypoint
  hearth_jellyfin/
    __init__.py
    auth.py
    config.py                # see 4.3
    mapper.py
    router.py
```

Replace every `from plugins.jellyfin.<module> import` with
`from hearth_jellyfin.<module> import` in `plugin.py`, `auth.py`, `mapper.py`,
`router.py`, and the unit tests. Make the outer `jellyfin/__init__.py` a plain
docstring; re-exporting classes from a package that Hearth also loads under a
synthetic module name creates duplicate module objects.

### 4.2 Tests

- Move both test files into `tests/unit/` and `tests/integration/`.
- Change unit-test imports to `hearth_jellyfin.*`.
- Add `REPO_ROOT / "jellyfin"` to `PLUGIN_DIRS` in `tests/conftest.py`.
- The integration test asserts the plugin appears in `/api/v1/plugins` and
  checks disable/enable behavior. Both still work with the external plugin.

### 4.3 Fix the config class identity bug

`plugin.py` defines `JellyfinConfig`. Hearth loads that file through
`importlib.util.spec_from_file_location` under the synthetic name
`hearth_plugin_org_hearth_plugins_jellyfin_plugin`. The router lazily imports
`JellyfinConfig` from `plugins.jellyfin.plugin`, which is a different module
object. Verified in the current checkout:

```text
same config class: False
same plugin class: False
```

`_get_config()` then checks `isinstance(plugin.config, JellyfinConfig)` against
the wrong class and falls back to defaults. Administrator settings — server
name, advertised version, token TTL, transcoding, anonymous images, public
users — are therefore ignored.

Fix by moving `JellyfinConfig` into `hearth_jellyfin/config.py` and importing
that single class from both `plugin.py` and `router.py`. Add a regression test
that changes `server_name` through the plugin config API and asserts
`/System/Info/Public` reports the new value.

### 4.4 Documentation

In Hearth: `README.md`, `docs/guides/plugins.md` (two places), and
`docs/development/architecture.md` describe Jellyfin as built-in. Update those
wording references. Leave `CHANGELOG.md` as a historical record.

In this repository: add `jellyfin/README.md` with client setup, config table,
token behavior, and endpoint notes, matching the Simkl and OPDS READMEs.

### 4.5 Removal from Hearth

Delete `plugins/jellyfin/` and the two test files. No core file changes. This
mirrors the Simkl removal commit exactly.

## 5. Risks and mitigations

| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| Jellyfin clients stop working on installs that do not install this repository | High for those users | Release note and installation docs; plugin is opt-in through `HEARTH_PLUGINS_DIR` |
| Internal `app.services.*` API drift | Plugin breaks against newer Hearth | Keep tests here running against a Hearth checkout; bump `min_hearth_version` when a contract changes |
| Config identity fix changes behavior | Settings start taking effect where they previously did not | Regression test on `/System/Info/Public` and token TTL |
| Token continuity across move | None expected | Jellyfin tokens are signed with `keys.jwt`, not stored in plugin files; they survive restart and relocation |
| Transcode session state | In-memory sessions reset on restart | Same as any plugin reload; document expected behavior |
| Large router surface | More code to maintain here | Move tests with the plugin; no rewriting of endpoint logic |

## 6. Validation plan

1. Run this repository's full pytest suite with the Jellyfin plugin included.
2. Confirm `/System/Info/Public`, `/Users/AuthenticateByName`, `/UserViews`,
   `/Items`, and `/Videos/{id}/stream` respond through the external plugin.
3. Confirm disable/enable hides and restores Jellyfin routes.
4. Confirm an admin config change is visible in `/System/Info/Public`.
5. Run Hearth's remaining plugin tests after deleting the built-in directory.

## 7. Effort estimate

| Task | Estimate |
| :--- | ---: |
| Copy files, rename helper package and imports | 1–2 h |
| Centralize config class and add regression test | 1–2 h |
| Move and adapt tests, extend conftest | 1 h |
| Documentation in both repositories | 1 h |
| Verification runs | 1 h |
| **Total** | **0.5–1 day** |
