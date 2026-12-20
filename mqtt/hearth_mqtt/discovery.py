from __future__ import annotations

from typing import Any

from hearth_mqtt.config import MqttConfig, sanitize_object_id


def build_device_info(config: MqttConfig, node_id: str, sw_version: str) -> dict[str, Any]:
    identifier = (
        node_id
        if node_id == "hearth" or node_id.startswith("hearth_")
        else f"hearth_{node_id}"
    )
    return {
        "identifiers": [identifier],
        "name": config.device_name or "Hearth",
        "manufacturer": "Hearth",
        "model": "Hearth Media Server",
        "sw_version": sw_version,
    }


def build_discovery_messages(
    config: MqttConfig,
    node_id: str,
    sw_version: str,
    libraries: list[dict[str, Any]] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Build Home Assistant MQTT Discovery (topic, payload) pairs."""
    prefix = config.ha_discovery_prefix
    base = config.base_topic
    device = build_device_info(config, node_id, sw_version)
    availability = [
        {
            "topic": config.availability_topic,
            "payload_available": "online",
            "payload_not_available": "offline",
        }
    ]

    messages: list[tuple[str, dict[str, Any]]] = []

    def add(component: str, object_key: str, extra: dict[str, Any]) -> None:
        obj_id = sanitize_object_id(f"{node_id}_{object_key}")
        topic = f"{prefix}/{component}/{node_id}/{obj_id}/config"
        payload: dict[str, Any] = {
            "unique_id": obj_id,
            "object_id": obj_id,
            "device": device,
            "availability": availability,
            **extra,
        }
        messages.append((topic, payload))

    add(
        "sensor",
        "active_streams",
        {
            "name": "Active Streams",
            "state_topic": f"{base}/state",
            "value_template": "{{ value_json.active_streams }}",
            "json_attributes_topic": f"{base}/now_playing",
            "state_class": "measurement",
            "icon": "mdi:play-network",
        },
    )
    add(
        "sensor",
        "now_playing",
        {
            "name": "Now Playing",
            "state_topic": f"{base}/now_playing",
            "value_template": "{{ value_json.summary }}",
            "json_attributes_topic": f"{base}/now_playing",
            "icon": "mdi:television-play",
        },
    )

    media_sensors = (
        ("movies", "Movies", "mdi:movie"),
        ("series", "Series", "mdi:television-classic"),
        ("episodes", "Episodes", "mdi:television-box"),
        ("tracks", "Tracks", "mdi:music-note"),
        ("books", "Books", "mdi:book-open-page-variant"),
        ("total_items", "Total Media Items", "mdi:folder-multiple-image"),
    )
    for key, label, icon in media_sensors:
        extra: dict[str, Any] = {
            "name": label,
            "state_topic": f"{base}/library",
            "value_template": f"{{{{ value_json.{key} }}}}",
            "state_class": "measurement",
            "icon": icon,
        }
        if key == "total_items":
            extra["json_attributes_topic"] = f"{base}/library"
        add("sensor", key, extra)

    add(
        "binary_sensor",
        "scanning",
        {
            "name": "Library Scanning",
            "state_topic": f"{base}/state",
            "value_template": "{{ 'ON' if value_json.scanning else 'OFF' }}",
            "payload_on": "ON",
            "payload_off": "OFF",
            "device_class": "running",
            "icon": "mdi:folder-sync",
        },
    )
    add(
        "sensor",
        "last_scan",
        {
            "name": "Last Scan",
            "state_topic": f"{base}/scan",
            "value_template": "{{ value_json.finished_at }}",
            "json_attributes_topic": f"{base}/scan",
            "device_class": "timestamp",
            "icon": "mdi:history",
        },
    )

    if config.enable_commands:
        add(
            "button",
            "scan_all_libraries",
            {
                "name": "Scan All Libraries",
                "command_topic": f"{base}/command/scan_all",
                "payload_press": "PRESS",
                "icon": "mdi:refresh",
            },
        )
        for lib in libraries or []:
            lib_id = str(lib["id"])
            lib_name = str(lib["name"])
            add(
                "button",
                f"scan_{lib_id}",
                {
                    "name": f"Scan {lib_name}",
                    "command_topic": f"{base}/command/scan/{lib_id}",
                    "payload_press": "PRESS",
                    "icon": "mdi:folder-refresh",
                },
            )

    return messages
