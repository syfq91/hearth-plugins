# Hearth Plugins

External plugins for [Hearth Server](https://github.com/syfq91/hearth).

Hearth loads plugins from disk at startup. This repository holds the plugin
directories that are not bundled with the server. Each plugin runs in the
server process and uses Hearth's own `app.*` APIs for settings, database
access, authentication, and background jobs.

## Requirements

- Hearth 1.0.0 or newer
- Python 3.12 or newer
- Write access to the directory Hearth scans for plugins

## Installation

Clone this repository, then point `HEARTH_PLUGINS_DIR` at the checkout root:

```sh
git clone https://github.com/syfq91/hearth-plugins.git
cd hearth-plugins
HEARTH_PLUGINS_DIR=$PWD hearth api
```

Point the variable at the repository root, not at an individual plugin
directory. Hearth scans one level below that root for directories containing
`plugin.json`.

In Docker, mount the checkout at `/config/plugins` (the default user plugins
directory), or mount it elsewhere and set `HEARTH_PLUGINS_DIR` to that path.

After startup, open the **Plugins** page in the Hearth dashboard. A discovered
plugin is either `active`, `config_required`, `disabled`, or `failed`. Configure
it there, or with the API:

```sh
curl -X PUT http://localhost:8000/api/v1/plugins/org.hearth.plugins.opds/config \
  -H 'Authorization: Bearer <admin access token>' \
  -H 'Content-Type: application/json' \
  -d '{"config": {"enable_page_streaming": true}}'
```

Use `POST /api/v1/plugins/reload` after adding or removing plugin files without
restarting the server.

## Repository layout

```text
hearth-plugins/
  simkl/                    # Simkl plugin directory discovered by Hearth
    README.md               # Plugin-specific documentation
    plugin.json             # Manifest and configuration schema
    plugin.py               # Entrypoint class
    hearth_simkl/           # Internal helper package
  opds/                     # OPDS plugin directory discovered by Hearth
    README.md
    plugin.json
    plugin.py
    hearth_opds/            # Internal helper package
  jellyfin/                 # Jellyfin compatibility plugin
    README.md
    plugin.json
    plugin.py
    hearth_jellyfin/        # Internal helper package
  opensubsonic/             # OpenSubsonic compatibility plugin
    README.md
    plugin.json
    plugin.py
    hearth_opensubsonic/    # Internal helper package
  tests/
    unit/
    integration/
    conftest.py
  pyproject.toml
```

Hearth inserts each plugin directory into `sys.path` before importing its
entrypoint. That is why helper code lives in a uniquely named package inside
the plugin directory (`hearth_simkl`, `hearth_opds`) and is imported as a
top-level package. Server APIs are imported from `app.*`; Hearth supplies them.
No third-party runtime dependencies are bundled. Plugins use the libraries
already installed with Hearth (`fastapi`, `pydantic`, `sqlalchemy`, `httpx`,
`pillow`, and others).

## Plugins

| Plugin | ID | Capability | Description |
| :--- | :--- | :--- | :--- |
| [Simkl](simkl/README.md) | `org.hearth.plugins.simkl` | `scrobbler`, `api.router`, `task`, `scheduled` | Per-user watch-state sync and history import with Simkl. |
| [OPDS Feed](opds/README.md) | `org.hearth.plugins.opds` | `api.router` | OPDS 1.2 catalog with PSE streaming, progression sync, and an optimized EPUB catalog. |
| [Jellyfin Compatibility](jellyfin/README.md) | `org.hearth.plugins.jellyfin` | `api.router` | Jellyfin-compatible API for libraries, playback, artwork, and user state. API only; does not work with the official Jellyfin Android app, which requires a server-hosted Jellyfin web client. |
| [OpenSubsonic Compatibility](opensubsonic/README.md) | `org.hearth.plugins.opensubsonic` | `api.router` | OpenSubsonic API (`/rest/*`) for music libraries, playlists, cover art, scrobbling, and play queues. |

Configuration, endpoints, and protocol details live in each plugin's README.

## Adding a plugin

Create a directory at the repository root containing:

- `plugin.json` — unique reverse-DNS `id`, semver `version`, `entrypoint` in
  `module:ClassName` form, declared `capabilities`, and a JSON Schema for
  `config_schema`.
- `plugin.py` — a class inheriting from the matching base class in
  `app.core.plugins.base` (`MetadataPlugin`, `NotificationPlugin`,
  `ApiAdapterPlugin`, `ScrobblerPlugin`, `TaskPlugin`, or `ScheduledPlugin`).
- `README.md` — configuration, endpoints, and behavior for that plugin.
- A helper package named for the plugin, if the plugin needs internal modules.

Keep imports of internal modules absolute and unique (`from hearth_example.client
import ...`). Relative imports do not work: Hearth loads the entrypoint as a
standalone module.

## Development and tests

Tests need a Hearth checkout on `sys.path`. By default they look for a sibling
`../hearth` directory. Override that with `HEARTH_PATH` and run pytest with an
environment that has Hearth's dependencies installed:

```sh
HEARTH_PATH=/path/to/hearth /path/to/hearth/.venv/bin/python -m pytest
```

Run lint with:

```sh
/path/to/hearth/.venv/bin/ruff check .
```

The plugin manager logs discovery and lifecycle problems under
`hearth.plugins.*`. A plugin shown as `failed` in the dashboard usually has an
import error or a configuration value rejected by its `config_schema`.
