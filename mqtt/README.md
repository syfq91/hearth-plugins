# Hearth MQTT & Home Assistant Plugin

Publishes Hearth playback state, library telemetry, and server events to an MQTT broker with automatic Home Assistant MQTT Discovery.

## Features

- **Zero external dependencies**: Uses a built-in `asyncio` MQTT 3.1.1 client (TCP/TLS, username/password, LWT availability, QoS 0/1, retained messages, and auto-reconnect).
- **Home Assistant Auto-Discovery**: Automatically registers a **Hearth Media Server** device with:
  - `sensor` entities: `Active Streams`, `Now Playing`, `Movies`, `Series`, `Episodes`, `Tracks`, `Books`, `Total Media Items`, `Last Scan`
  - `binary_sensor`: `Library Scanning`
  - `button` entities (when `enable_commands` is enabled): `Scan All Libraries` and per-library scan buttons
  - Listens to `<ha_discovery_prefix>/status` (`online`) to re-publish discovery payloads when Home Assistant restarts.
- **Real-time events**: Publishes `playback.active`, `playback.paused`, `playback.stopped`, `scan.completed`, `scan.failed`, `media.added`, and `job.failed` to `<base_topic>/events/<event_type>`, plus optional throttled `playback.progress` updates.

## Configuration

Configure `org.hearth.plugins.mqtt` in the Hearth dashboard or via `PUT /api/v1/plugins/org.hearth.plugins.mqtt/config`:

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `broker_host` | string | *(required)* | MQTT broker hostname or IP |
| `broker_port` | integer | `1883` | MQTT broker port |
| `use_tls` | boolean | `false` | Enable TLS |
| `tls_insecure` | boolean | `false` | Skip TLS certificate verification |
| `username` | string | `""` | Broker username |
| `password` | string | `""` | Broker password |
| `client_id` | string | `"hearth"` | Base MQTT client ID |
| `base_topic` | string | `"hearth"` | Root MQTT topic prefix |
| `retain_states` | boolean | `true` | Retain state/telemetry topics |
| `qos` | `0 \| 1` | `1` | MQTT QoS level |
| `ha_discovery_enabled` | boolean | `true` | Publish HA discovery configs |
| `ha_discovery_prefix` | string | `"homeassistant"` | HA discovery topic prefix |
| `device_name` | string | `"Hearth"` | Device name in Home Assistant |
| `enable_commands` | boolean | `true` | Expose HA scan button entities |
| `progress_interval_seconds` | integer | `15` | Live progress throttle (`0` disables) |
| `poll_interval_seconds` | integer | `60` | Library telemetry poll interval |

## Admin Endpoints

- `GET /api/v1/mqtt/status` — Current broker connection and session status
- `POST /api/v1/mqtt/rediscover` — Re-publish Home Assistant discovery configs and state
