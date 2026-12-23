"""Grafana sink via Prometheus /metrics and optional remote_write."""

from __future__ import annotations

from datetime import datetime, timezone

import structlog
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from fireboard_exporter.config import Settings
from fireboard_exporter.models import PollResult
from fireboard_exporter.sinks.remote_write import RemoteSample, push_remote_write

logger = structlog.get_logger(__name__)

# Stable probe identity — mutable display names live on fireboard_channel_info.
_ChannelKey = tuple[str, str]  # (device_uuid, channel)
_InfoKey = tuple[str, str, str, str]  # (device_uuid, device_title, channel, channel_label)


class GrafanaSink:
    """Expose FireBoard readings as Prometheus metrics; optionally remote_write."""

    name = "grafana"

    def __init__(self, settings: Settings, registry: CollectorRegistry | None = None) -> None:
        self._settings = settings
        self.registry = registry or CollectorRegistry()
        self._channel_temps: dict[_ChannelKey, float] = {}
        self._channel_info_keys: set[_InfoKey] = set()
        self._channel_rise: set[_ChannelKey] = set()
        self._channel_stall: set[_ChannelKey] = set()
        self._channel_stall_seconds: set[_ChannelKey] = set()
        self._channel_eta: set[_ChannelKey] = set()
        self._channel_target: set[_ChannelKey] = set()
        self._device_last: dict[tuple[str, str], float] = {}
        self._session_keys: set[tuple[str, str]] = set()
        self._session_elapsed_keys: set[tuple[str, str]] = set()

        self.channel_temp = Gauge(
            "fireboard_channel_temperature_celsius",
            "Latest FireBoard channel temperature in Celsius",
            ["device_uuid", "channel"],
            registry=self.registry,
        )
        self.channel_info = Gauge(
            "fireboard_channel_info",
            "Current FireBoard channel display metadata (1 = present)",
            ["device_uuid", "device_title", "channel", "channel_label"],
            registry=self.registry,
        )
        self.channel_rise = Gauge(
            "fireboard_channel_rise_fahrenheit_per_hour",
            "Estimated meat/chamber temperature rise in Fahrenheit per hour",
            ["device_uuid", "channel"],
            registry=self.registry,
        )
        self.channel_stall = Gauge(
            "fireboard_channel_stall",
            "1 if a meat probe is in a stall (slow rise in the stall band)",
            ["device_uuid", "channel"],
            registry=self.registry,
        )
        self.channel_stall_seconds = Gauge(
            "fireboard_channel_stall_seconds",
            "Seconds the current stall has lasted (0 if not stalled)",
            ["device_uuid", "channel"],
            registry=self.registry,
        )
        self.channel_eta = Gauge(
            "fireboard_channel_eta_minutes",
            "Estimated minutes until the probe reaches its pull temperature",
            ["device_uuid", "channel"],
            registry=self.registry,
        )
        self.channel_target = Gauge(
            "fireboard_channel_target_fahrenheit",
            "Pull temperature target in Fahrenheit for ETA",
            ["device_uuid", "channel"],
            registry=self.registry,
        )
        self.session_elapsed = Gauge(
            "fireboard_session_elapsed_seconds",
            "Seconds since the open cook session started",
            ["session_id", "session_title"],
            registry=self.registry,
        )
        self.device_last_templog = Gauge(
            "fireboard_device_last_templog_timestamp_seconds",
            "Unix timestamp of last FireBoard device templog",
            ["device_uuid", "device_title"],
            registry=self.registry,
        )
        self.session_info = Gauge(
            "fireboard_session_info",
            "Active FireBoard cook session (1 = open)",
            ["session_id", "session_title"],
            registry=self.registry,
        )
        self.up = Gauge(
            "fireboard_up",
            "1 if the last FireBoard poll succeeded",
            registry=self.registry,
        )
        self.api_requests = Counter(
            "fireboard_api_requests_total",
            "FireBoard API requests made by the exporter",
            ["endpoint", "status"],
            registry=self.registry,
        )
        self.poll_duration = Histogram(
            "fireboard_poll_duration_seconds",
            "Duration of FireBoard poll cycles",
            registry=self.registry,
        )
        self.up.set(0)

    def observe_poll_duration(self, seconds: float) -> None:
        self.poll_duration.observe(seconds)

    def record_api_request(self, endpoint: str, status: str) -> None:
        self.api_requests.labels(endpoint=endpoint, status=status).inc()

    def metrics_payload(self) -> bytes:
        """Return Prometheus text exposition for this sink's registry."""
        return generate_latest(self.registry)

    async def write(self, result: PollResult) -> None:
        self.up.set(1 if result.success else 0)
        if result.success:
            self._apply_success_gauges(result)

        # Always remote_write when configured so counters/up ship even with no session.
        if self._settings.grafana_remote_write_configured:
            await self._remote_write()

    def _remove_keys(self, gauge: Gauge, keys: set[_ChannelKey]) -> None:
        for stale in list(keys):
            gauge.remove(*stale)
        keys.clear()

    def _sync_optional_gauge(
        self,
        gauge: Gauge,
        tracked: set[_ChannelKey],
        values: dict[_ChannelKey, float],
    ) -> None:
        for key, value in values.items():
            gauge.labels(*key).set(value)
        for stale in tracked - set(values):
            gauge.remove(*stale)
        tracked.clear()
        tracked.update(values)

    def _clear_channel_gauges(self) -> None:
        for stale in list(self._channel_temps):
            self.channel_temp.remove(*stale)
            del self._channel_temps[stale]
        for stale in list(self._channel_info_keys):
            self.channel_info.remove(*stale)
        self._channel_info_keys.clear()
        self._remove_keys(self.channel_rise, self._channel_rise)
        self._remove_keys(self.channel_stall, self._channel_stall)
        self._remove_keys(self.channel_stall_seconds, self._channel_stall_seconds)
        self._remove_keys(self.channel_eta, self._channel_eta)
        self._remove_keys(self.channel_target, self._channel_target)

    def _apply_success_gauges(self, result: PollResult) -> None:
        # Temperature series are session-scoped: no open cook session → no probe temps.
        if result.sessions:
            seen_channels: set[_ChannelKey] = set()
            seen_info: set[_InfoKey] = set()
            for reading in result.channels:
                channel = str(reading.channel)
                key: _ChannelKey = (reading.device_uuid, channel)
                info_key: _InfoKey = (
                    reading.device_uuid,
                    reading.device_title,
                    channel,
                    reading.channel_label,
                )
                seen_channels.add(key)
                seen_info.add(info_key)
                self.channel_temp.labels(*key).set(reading.temp_c)
                self._channel_temps[key] = reading.temp_c
                self.channel_info.labels(*info_key).set(1)

            for stale in set(self._channel_temps) - seen_channels:
                self.channel_temp.remove(*stale)
                del self._channel_temps[stale]
            for stale in self._channel_info_keys - seen_info:
                self.channel_info.remove(*stale)
            self._channel_info_keys = seen_info
            self._apply_estimate_gauges(result)
        else:
            self._clear_channel_gauges()

        seen_devices: set[tuple[str, str]] = set()
        for device in result.devices:
            key = (device.device_uuid, device.device_title)
            seen_devices.add(key)
            ts = device.last_templog.timestamp() if device.last_templog else 0.0
            self.device_last_templog.labels(*key).set(ts)
            self._device_last[key] = ts

        for stale in set(self._device_last) - seen_devices:
            self.device_last_templog.remove(*stale)
            del self._device_last[stale]

        seen_sessions: set[tuple[str, str]] = set()
        for session in result.sessions:
            key = (session.session_id, session.session_title)
            seen_sessions.add(key)
            self.session_info.labels(*key).set(1)
            if result.elapsed_seconds is not None:
                self.session_elapsed.labels(*key).set(result.elapsed_seconds)
                self._session_elapsed_keys.add(key)
        for stale in self._session_keys - seen_sessions:
            self.session_info.remove(*stale)
        for stale in self._session_elapsed_keys - seen_sessions:
            self.session_elapsed.remove(*stale)
        self._session_keys = seen_sessions
        self._session_elapsed_keys &= seen_sessions
        if result.elapsed_seconds is None:
            for stale in list(self._session_elapsed_keys):
                self.session_elapsed.remove(*stale)
            self._session_elapsed_keys.clear()

    def _apply_estimate_gauges(self, result: PollResult) -> None:
        rise: dict[_ChannelKey, float] = {}
        stall: dict[_ChannelKey, float] = {}
        stall_seconds: dict[_ChannelKey, float] = {}
        eta: dict[_ChannelKey, float] = {}
        target: dict[_ChannelKey, float] = {}
        for estimate in result.estimates:
            key: _ChannelKey = (estimate.device_uuid, str(estimate.channel))
            stall[key] = 1.0 if estimate.stall else 0.0
            stall_seconds[key] = estimate.stall_seconds
            if estimate.rise_f_per_hour is not None:
                rise[key] = estimate.rise_f_per_hour
            if estimate.eta_minutes is not None:
                eta[key] = estimate.eta_minutes
            if estimate.target_f is not None:
                target[key] = estimate.target_f
        self._sync_optional_gauge(self.channel_rise, self._channel_rise, rise)
        self._sync_optional_gauge(self.channel_stall, self._channel_stall, stall)
        self._sync_optional_gauge(self.channel_stall_seconds, self._channel_stall_seconds, stall_seconds)
        self._sync_optional_gauge(self.channel_eta, self._channel_eta, eta)
        self._sync_optional_gauge(self.channel_target, self._channel_target, target)

    def registry_samples(self, timestamp_ms: int | None = None) -> list[RemoteSample]:
        """Snapshot all registry samples for remote_write (gauges, counters, histograms)."""
        now_ms = timestamp_ms or int(datetime.now(tz=timezone.utc).timestamp() * 1000)
        samples: list[RemoteSample] = []
        for metric in self.registry.collect():
            for sample in metric.samples:
                # Skip Prometheus client internal created-timestamp series.
                if sample.name.endswith("_created"):
                    continue
                samples.append(
                    RemoteSample(
                        name=sample.name,
                        labels=dict(sample.labels),
                        value=float(sample.value),
                        timestamp_ms=now_ms,
                    )
                )
        return samples

    async def _remote_write(self) -> None:
        samples = self.registry_samples()
        try:
            await push_remote_write(
                url=self._settings.grafana_remote_write_url or "",
                username=self._settings.grafana_remote_write_username or "",
                token=self._settings.grafana_remote_write_token or "",
                samples=samples,
                user_agent=self._settings.fireboard_user_agent,
            )
            logger.info("grafana_remote_write_ok", samples=len(samples))
        except Exception as exc:  # noqa: BLE001
            logger.error("grafana_remote_write_failed", error=str(exc))

    async def aclose(self) -> None:
        return
