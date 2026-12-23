"""Cook-session estimates: rise rate, stall, and ETA to pull temp."""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

from fireboard_exporter.config import Settings
from fireboard_exporter.models import ChannelEstimate, PollResult

_GENERIC_CHANNEL = re.compile(r"(?i)^(?:channel|ch)\s*\d+$")
_BREAST = re.compile(r"(?i)breast")
_THIGH = re.compile(r"(?i)thigh|drumstick")
_UNUSED_TEMP_F = 90.0
_MAX_ETA_MINUTES = 24 * 60


@dataclass
class _ProbeWindow:
    samples: deque[tuple[datetime, float]] = field(default_factory=deque)
    stall_since: datetime | None = None


class CookEstimator:
    """Track recent probe samples and derive stall / ETA metrics."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._chamber = re.compile(settings.chamber_label_regex)
        self._windows: dict[tuple[str, str], _ProbeWindow] = {}

    def reset(self) -> None:
        """Drop all rolling windows (session ended or probes gone)."""
        self._windows.clear()

    def apply(self, result: PollResult, now: datetime | None = None) -> None:
        """Fill ``result.estimates`` and ``result.elapsed_seconds`` in place."""
        observed = now or datetime.now(tz=timezone.utc)
        if not result.sessions:
            self.reset()
            result.estimates = []
            result.elapsed_seconds = None
            return

        result.elapsed_seconds = _elapsed_seconds(result, observed)
        seen: set[tuple[str, str]] = set()
        estimates: list[ChannelEstimate] = []
        for reading in result.channels:
            key = (reading.device_uuid, str(reading.channel))
            seen.add(key)
            window = self._windows.setdefault(key, _ProbeWindow())
            ts = reading.observed_at or observed
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            window.samples.append((ts, reading.temp_f))
            self._trim(window, observed)
            estimates.append(self._estimate(reading.device_uuid, reading.channel, reading.channel_label, reading.temp_f, window, observed))

        for stale in set(self._windows) - seen:
            del self._windows[stale]
        result.estimates = estimates

    def _trim(self, window: _ProbeWindow, now: datetime) -> None:
        cutoff = now.timestamp() - self._settings.cook_window_seconds
        while window.samples and window.samples[0][0].timestamp() < cutoff:
            window.samples.popleft()

    def _estimate(
        self,
        device_uuid: str,
        channel: int,
        label: str,
        temp_f: float,
        window: _ProbeWindow,
        now: datetime,
    ) -> ChannelEstimate:
        chamber = bool(self._chamber.search(label))
        rise = _rise_f_per_hour(window.samples, self._settings.cook_min_samples)
        stall = False
        stall_seconds = 0.0
        if not chamber and rise is not None:
            in_band = self._settings.cook_stall_low_f <= temp_f <= self._settings.cook_stall_high_f
            slow = rise < self._settings.cook_stall_rise_f_per_hour
            if in_band and slow:
                if window.stall_since is None:
                    window.stall_since = now
                stall_seconds = max(0.0, (now - window.stall_since).total_seconds())
                stall = stall_seconds >= self._settings.cook_stall_hold_seconds
            else:
                window.stall_since = None
        else:
            window.stall_since = None

        target_f = None if chamber else self._target_f(label)
        eta = None
        if (
            target_f is not None
            and rise is not None
            and rise > 0
            and not stall
            and not _unused_probe(label, temp_f)
            and temp_f < target_f
        ):
            minutes = (target_f - temp_f) / (rise / 60.0)
            if 0 < minutes <= _MAX_ETA_MINUTES:
                eta = minutes

        return ChannelEstimate(
            device_uuid=device_uuid,
            channel=channel,
            rise_f_per_hour=rise,
            stall=stall,
            stall_seconds=stall_seconds if stall else 0.0,
            eta_minutes=eta,
            target_f=target_f,
        )

    def _target_f(self, label: str) -> float:
        if _BREAST.search(label):
            return self._settings.cook_target_breast_f
        if _THIGH.search(label):
            return self._settings.cook_target_thigh_f
        return self._settings.cook_target_default_f


def _unused_probe(label: str, temp_f: float) -> bool:
    return bool(_GENERIC_CHANNEL.match(label.strip())) and temp_f < _UNUSED_TEMP_F


def _rise_f_per_hour(samples: deque[tuple[datetime, float]], min_samples: int) -> float | None:
    if len(samples) < min_samples:
        return None
    t0 = samples[0][0].timestamp()
    xs = [sample[0].timestamp() - t0 for sample in samples]
    ys = [sample[1] for sample in samples]
    n = float(len(samples))
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    var_x = sum((x - mean_x) ** 2 for x in xs)
    if var_x <= 0:
        return 0.0
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    return (cov / var_x) * 3600.0


def _elapsed_seconds(result: PollResult, now: datetime) -> float | None:
    starts = [session.started_at for session in result.sessions if session.started_at is not None]
    if not starts:
        return None
    started = min(starts)
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return max(0.0, (now - started).total_seconds())
