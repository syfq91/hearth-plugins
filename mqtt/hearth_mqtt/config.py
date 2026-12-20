from __future__ import annotations

import re
import uuid

from pydantic import BaseModel, Field, field_validator

_TOPIC_SEGMENT_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_PROCESS_CLIENT_SUFFIX = uuid.uuid4().hex[:8]


def clean_topic(value: str, fallback: str) -> str:
    cleaned = "/".join(
        part
        for part in value.strip().split("/")
        if part and "#" not in part and "+" not in part and "\x00" not in part
    )
    return cleaned or fallback


def sanitize_object_id(value: str) -> str:
    cleaned = _TOPIC_SEGMENT_RE.sub("_", value).strip("_").lower()
    return cleaned or "hearth"


class MqttConfig(BaseModel):
    broker_host: str = Field(default="")
    broker_port: int = Field(default=1883, ge=1, le=65535)
    use_tls: bool = Field(default=False)
    tls_insecure: bool = Field(default=False)
    username: str = Field(default="")
    password: str = Field(default="")
    client_id: str = Field(default="hearth")
    base_topic: str = Field(default="hearth")
    retain_states: bool = Field(default=True)
    qos: int = Field(default=1, ge=0, le=1)
    ha_discovery_enabled: bool = Field(default=True)
    ha_discovery_prefix: str = Field(default="homeassistant")
    device_name: str = Field(default="Hearth")
    enable_commands: bool = Field(default=True)
    progress_interval_seconds: int = Field(default=15, ge=0, le=300)
    poll_interval_seconds: int = Field(default=60, ge=10, le=3600)

    @field_validator("broker_host", "username", "client_id", "device_name", mode="before")
    @classmethod
    def _strip_str(cls, v: object) -> str:
        return str(v).strip() if v is not None else ""

    @field_validator("base_topic", mode="before")
    @classmethod
    def _clean_base_topic(cls, v: object) -> str:
        return clean_topic(str(v or ""), "hearth")

    @field_validator("ha_discovery_prefix", mode="before")
    @classmethod
    def _clean_ha_prefix(cls, v: object) -> str:
        return clean_topic(str(v or ""), "homeassistant")

    @property
    def availability_topic(self) -> str:
        return f"{self.base_topic}/status"

    @property
    def process_client_id(self) -> str:
        base = self.client_id or "hearth"
        return f"{base}-{_PROCESS_CLIENT_SUFFIX}"

    @property
    def is_configured(self) -> bool:
        return bool(self.broker_host)
