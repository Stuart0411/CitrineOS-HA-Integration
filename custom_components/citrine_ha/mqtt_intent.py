"""MQTT Intent Publisher for CitrineOS EMS integration."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from homeassistant.core import HomeAssistant

from .const import EMS_INTENT_MODES

_LOGGER = logging.getLogger(__name__)


class MqttIntentPublisher:
    """Publishes structured site load-intent envelopes to CitrineOS MQTT broker."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        site_id: str = "home-site-1",
        topic_prefix: str = "citrine/ems",
        ttl_seconds: int = 60,
    ) -> None:
        self.hass = hass
        self.site_id = site_id
        self.topic_prefix = topic_prefix.strip("/")
        self.ttl_seconds = max(10, min(int(ttl_seconds), 3600))

        self.last_published_at: str | None = None
        self.publish_count: int = 0
        self.publish_failure_count: int = 0
        self.last_attempt_count: int = 0
        self.last_publish_success: bool = True
        self.last_error: str | None = None

    @property
    def intent_topic(self) -> str:
        """Construct the canonical MQTT intent topic for this site."""
        return f"{self.topic_prefix}/site/{self.site_id}/intent/current"

    def intent_topic_for_site(self, site_id: str | None = None) -> str:
        """Construct the canonical MQTT intent topic for a specific site."""
        resolved_site_id = str(site_id or self.site_id).strip() or self.site_id
        return f"{self.topic_prefix}/site/{resolved_site_id}/intent/current"

    def is_mqtt_available(self) -> bool:
        """Check if Home Assistant MQTT integration is loaded and active."""
        return self.hass.services.has_service("mqtt", "publish")

    async def async_publish_intent(
        self,
        *,
        operation_mode: str,
        reason: str,
        max_import_power_w: float,
        max_export_power_w: float,
        allocated_ev_power_w: float,
        solar_surplus_w: float,
        site_headroom_w: float,
        allocations: list[dict[str, Any]],
        intent_class: str = "optimization_setpoint",
        priority_band: int | None = None,
        sequence_number: int | None = None,
        metadata_control: dict[str, Any] | None = None,
        fallback_limit_w: float = 1380.0,
        site_id: str | None = None,
    ) -> bool:
        """
        Build and publish a dynamic intent envelope.
        Returns True if published successfully via MQTT, False otherwise.
        """
        if not self.is_mqtt_available():
            self.last_publish_success = False
            self.last_error = "MQTT integration not available in Home Assistant"
            return False

        payload = self.build_intent_payload(
            operation_mode=operation_mode,
            reason=reason,
            max_import_power_w=max_import_power_w,
            max_export_power_w=max_export_power_w,
            allocated_ev_power_w=allocated_ev_power_w,
            solar_surplus_w=solar_surplus_w,
            site_headroom_w=site_headroom_w,
            allocations=allocations,
            intent_class=intent_class,
            priority_band=priority_band,
            sequence_number=sequence_number,
            metadata_control=metadata_control,
            fallback_limit_w=fallback_limit_w,
            site_id=site_id,
        )

        resolved_site_id = str(site_id or self.site_id).strip() or self.site_id
        publish_topic = self.intent_topic_for_site(resolved_site_id)

        payload_str = json.dumps(payload)
        publish_data = {
            "topic": publish_topic,
            "payload": payload_str,
            "retain": False,
            "qos": 0,
        }

        self.last_attempt_count = 0
        last_error: Exception | None = None
        for attempt in range(1, 4):
            self.last_attempt_count = attempt
            try:
                await self.hass.services.async_call(
                    "mqtt",
                    "publish",
                    publish_data,
                    blocking=True,
                )
                self.last_published_at = str(payload.get("createdAt"))
                self.publish_count += 1
                self.last_publish_success = True
                self.last_error = None
                _LOGGER.debug(
                    "Published EMS site intent to %s (attempt=%s allocated=%.1fW stations=%d)",
                    publish_topic,
                    attempt,
                    allocated_ev_power_w,
                    len(allocations),
                )
                return True
            except Exception as err:  # noqa: BLE001
                last_error = err
                _LOGGER.warning(
                    "MQTT intent publish failed (attempt=%s/3) to %s: %s",
                    attempt,
                    publish_topic,
                    err,
                )

        self.publish_failure_count += 1
        self.last_publish_success = False
        self.last_error = str(last_error) if last_error else "Unknown MQTT publish failure"
        return False

    def build_intent_payload(
        self,
        *,
        operation_mode: str,
        reason: str,
        max_import_power_w: float,
        max_export_power_w: float,
        allocated_ev_power_w: float,
        solar_surplus_w: float,
        site_headroom_w: float,
        allocations: list[dict[str, Any]],
        intent_class: str = "optimization_setpoint",
        priority_band: int | None = None,
        sequence_number: int | None = None,
        metadata_control: dict[str, Any] | None = None,
        fallback_limit_w: float = 1380.0,
        site_id: str | None = None,
    ) -> dict[str, Any]:
        """Build a native EMS site-intent payload used by both MQTT and REST paths."""
        now = datetime.now(UTC)
        now_iso = self._format_utc(now)
        expires_iso = self._format_utc(now + timedelta(seconds=self.ttl_seconds))
        ems_mode = self._normalize_operation_mode(operation_mode)
        resolved_site_id = str(site_id or self.site_id).strip() or self.site_id
        allow_discharge = any(
            float(allocation.get("dischargeLimitW", 0) or 0) > 0
            for allocation in allocations
        )

        normalized_priority = (
            max(0, min(int(priority_band), 100)) if priority_band is not None else None
        )
        normalized_sequence = max(0, int(sequence_number)) if sequence_number is not None else 0

        control_metadata = dict(metadata_control or {})
        control_metadata.setdefault("intentClass", intent_class)
        control_metadata.setdefault("priorityBand", normalized_priority)
        control_metadata.setdefault("sequenceNumber", normalized_sequence)
        control_metadata.setdefault("authority", "ems-single-clamp")

        return {
            # Native CitrineOS EMS intent contract.
            "messageId": str(uuid4()),
            "siteId": resolved_site_id,
            "source": {
                "system": "home-assistant",
                "component": "citrine_ha",
                "instance": resolved_site_id,
            },
            "createdAt": now_iso,
            "expiresAt": expires_iso,
            "mode": ems_mode,
            "constraints": {
                "maxImportW": round(float(max_import_power_w), 1),
                "maxExportW": round(float(max_export_power_w), 1),
                "evChargeBudgetW": round(float(allocated_ev_power_w), 1),
                "evDischargeBudgetW": round(
                    sum(float(item.get("dischargeLimitW", 0) or 0) for item in allocations),
                    1,
                ),
            },
            "flags": {
                "allowDischarge": allow_discharge,
                "emergencyCurtailment": ems_mode == "Idle",
            },
            "reason": reason,
            "priorityBand": normalized_priority,
            "sequenceNumber": normalized_sequence,
            # Legacy/diagnostic fields retained for existing consumers.
            "$schema": "https://citrineos.github.io/schemas/ems/intent/v1.json",
            "schemaVersion": "1.1.0",
            "timestamp": now_iso,
            "ttlSeconds": self.ttl_seconds,
            "operationMode": operation_mode,
            "siteLimits": {
                "maxImportPowerW": round(float(max_import_power_w), 1),
                "maxExportPowerW": round(float(max_export_power_w), 1),
                "allocatedEvPowerW": round(float(allocated_ev_power_w), 1),
                "solarSurplusPowerW": round(float(solar_surplus_w), 1),
                "siteHeadroomW": round(float(site_headroom_w), 1),
            },
            "allocations": allocations,
            "safetyFallback": {
                "onTtlExpiryAction": "SafeClamp",
                "fallbackLimitW": round(float(fallback_limit_w), 1),
            },
            "metadata": {
                "source": "home-assistant-citrine_ha",
                "version": "0.3.0",
                "nativeContract": "EmsSiteIntentCreate",
                "control": control_metadata,
            },
        }

    @staticmethod
    def _normalize_operation_mode(operation_mode: str) -> str:
        """Map HA-friendly mode labels to valid CitrineOS EMS modes."""
        raw_mode = str(operation_mode or "").strip()
        if raw_mode in {"Off", "Emergency Safe"}:
            return "Idle"

        valid_modes = {str(mode) for mode in EMS_INTENT_MODES}
        if raw_mode in valid_modes:
            return raw_mode

        aliases = {
            "Solar Only": "ExternalLimits",
            "Solar + Battery": "ExternalLimits",
            "Grid Capped (Fast)": "ExternalLimits",
            "Dynamic Envelope (DOE)": "ExternalLimits",
        }
        return aliases.get(raw_mode, "ExternalLimits")

    @staticmethod
    def _format_utc(value: datetime) -> str:
        """Format UTC timestamps using the strict CitrineOS ISO-8601 contract."""
        return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
