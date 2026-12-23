"""InfluxDB v2 sink."""

from __future__ import annotations

from datetime import datetime, timezone

import structlog
from influxdb_client import InfluxDBClient, Point
from influxdb_client.client.write_api import SYNCHRONOUS

from fireboard_exporter.config import Settings
from fireboard_exporter.models import PollResult

logger = structlog.get_logger(__name__)


class InfluxSink:
    """Write FireBoard readings to InfluxDB v2."""

    name = "influx"

    def __init__(self, settings: Settings, client: InfluxDBClient | None = None) -> None:
        self._settings = settings
        self._owns_client = client is None
        self._client = client or InfluxDBClient(
            url=settings.influx_url or "",
            token=settings.influx_token or "",
            org=settings.influx_org or "",
        )
        self._write_api = self._client.write_api(write_options=SYNCHRONOUS)
        self._bucket = settings.influx_bucket or ""
        self._org = settings.influx_org or ""

    async def write(self, result: PollResult) -> None:
        if not result.success:
            return

        now = datetime.now(tz=timezone.utc)
        points: list[Point] = []
        # Probe temps are session-scoped — skip when no open cook session.
        if result.sessions:
            estimates = {
                (estimate.device_uuid, estimate.channel): estimate
                for estimate in result.estimates
            }
            for reading in result.channels:
                ts = reading.observed_at or now
                # Tags are series identity — keep only stable probe slot fields.
                # Mutable display names go in fields so renames do not fork series.
                point = (
                    Point("fireboard_temperature")
                    .tag("device_uuid", reading.device_uuid)
                    .tag("channel", str(reading.channel))
                    .field("device_title", reading.device_title)
                    .field("channel_label", reading.channel_label)
                    .field("temp_c", reading.temp_c)
                    .field("temp_f", reading.temp_f)
                    .time(ts)
                )
                estimate = estimates.get((reading.device_uuid, reading.channel))
                if estimate is not None:
                    point = point.field("stall", 1 if estimate.stall else 0).field(
                        "stall_seconds", estimate.stall_seconds
                    )
                    if estimate.rise_f_per_hour is not None:
                        point = point.field("rise_f_per_hour", estimate.rise_f_per_hour)
                    if estimate.eta_minutes is not None:
                        point = point.field("eta_minutes", estimate.eta_minutes)
                    if estimate.target_f is not None:
                        point = point.field("target_f", estimate.target_f)
                points.append(point)


        for device in result.devices:
            if device.last_templog is None:
                continue
            points.append(
                Point("fireboard_device")
                .tag("device_uuid", device.device_uuid)
                .tag("device_title", device.device_title)
                .field("last_templog_unix", int(device.last_templog.timestamp()))
                .time(now)
            )

        for session in result.sessions:
            point = (
                Point("fireboard_session")
                .tag("session_id", session.session_id)
                .tag("session_title", session.session_title)
                .field("active", 1)
                .time(now)
            )
            if result.elapsed_seconds is not None:
                point = point.field("elapsed_seconds", result.elapsed_seconds)
            points.append(point)

        if not points:
            return

        try:
            self._write_api.write(bucket=self._bucket, org=self._org, record=points)
            logger.info("influx_write_ok", points=len(points))
        except Exception as exc:  # noqa: BLE001
            logger.error("influx_write_failed", error=str(exc))
            raise

    async def aclose(self) -> None:
        if self._owns_client:
            self._client.close()
