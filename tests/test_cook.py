"""Cook estimator: rise, stall, ETA, and session lifecycle."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fireboard_exporter.config import get_settings
from fireboard_exporter.cook import CookEstimator
from fireboard_exporter.models import ChannelReading, PollResult, SessionInfo

_START = datetime(2026, 3, 20, 18, 0, tzinfo=timezone.utc)


def _reading(
    temp_f: float,
    *,
    label: str = "Brisket",
    channel: int = 1,
    observed_at: datetime | None = None,
) -> ChannelReading:
    return ChannelReading(
        device_uuid="device-1",
        device_title="Backyard FB2",
        channel=channel,
        channel_label=label,
        temp_c=(temp_f - 32.0) * 5.0 / 9.0,
        temp_f=temp_f,
        observed_at=observed_at,
    )


def _result(
    readings: list[ChannelReading],
    *,
    started_at: datetime | None = _START,
    sessions: bool = True,
) -> PollResult:
    session_list = (
        [SessionInfo(session_id="42", session_title="Saturday brisket", started_at=started_at)]
        if sessions
        else []
    )
    return PollResult(success=True, channels=readings, sessions=session_list)


def _feed(
    estimator: CookEstimator,
    temps: list[float],
    *,
    label: str = "Brisket",
    channel: int = 1,
    step_seconds: int = 60,
) -> PollResult:
    result = _result([])
    for index, temp_f in enumerate(temps):
        observed = _START + timedelta(seconds=index * step_seconds)
        result = _result(
            [_reading(temp_f, label=label, channel=channel, observed_at=observed)]
        )
        estimator.apply(result, now=observed)
    return result


def test_label_targets(grafana_env: None) -> None:
    estimator = CookEstimator(get_settings())
    breast = _feed(estimator, [120.0] * 10, label="Turkey Breast")
    assert breast.estimates[0].target_f == 165.0

    thigh = _feed(estimator, [120.0] * 10, label="Turkey Thigh", channel=2)
    assert thigh.estimates[0].target_f == 175.0

    brisket = _feed(estimator, [120.0] * 10, label="Brisket", channel=3)
    assert brisket.estimates[0].target_f == 203.0


def test_steady_climb_eta(grafana_env: None) -> None:
    estimator = CookEstimator(get_settings())
    # +1°F per minute → 60°F/hour. After 10 samples meat is at 159°F, target 203.
    temps = [150.0 + index for index in range(10)]
    result = _feed(estimator, temps, label="Brisket")
    estimate = result.estimates[0]
    assert estimate.rise_f_per_hour is not None
    assert abs(estimate.rise_f_per_hour - 60.0) < 0.5
    assert estimate.stall is False
    assert estimate.eta_minutes is not None
    assert abs(estimate.eta_minutes - 44.0) < 1.0
    assert result.elapsed_seconds is not None
    assert result.elapsed_seconds == 9 * 60


def test_stall_suppresses_eta(grafana_env: None, monkeypatch) -> None:
    monkeypatch.setenv("COOK_STALL_HOLD_SECONDS", "120")
    get_settings.cache_clear()
    estimator = CookEstimator(get_settings())
    # Flat 160°F for 16 minutes: in stall band, rise ~0, hold exceeded.
    temps = [160.0] * 16
    result = _feed(estimator, temps, label="Pork Butt")
    estimate = result.estimates[0]
    assert estimate.stall is True
    assert estimate.stall_seconds >= 120
    assert estimate.eta_minutes is None


def test_chamber_skips_eta_and_stall(grafana_env: None) -> None:
    estimator = CookEstimator(get_settings())
    temps = [250.0 + index * 0.1 for index in range(12)]
    result = _feed(estimator, temps, label="Chamber")
    estimate = result.estimates[0]
    assert estimate.target_f is None
    assert estimate.eta_minutes is None
    assert estimate.stall is False
    assert estimate.rise_f_per_hour is not None


def test_unused_channel_skips_eta(grafana_env: None) -> None:
    estimator = CookEstimator(get_settings())
    result = _feed(estimator, [65.0] * 12, label="Channel 4")
    estimate = result.estimates[0]
    assert estimate.eta_minutes is None
    assert estimate.target_f == 203.0


def test_session_end_clears_state(grafana_env: None) -> None:
    estimator = CookEstimator(get_settings())
    _feed(estimator, [150.0 + index for index in range(10)])
    ended = _result([_reading(160.0)], sessions=False)
    estimator.apply(ended, now=_START + timedelta(minutes=11))
    assert ended.estimates == []
    assert ended.elapsed_seconds is None

    restarted = _feed(estimator, [150.0])
    assert restarted.estimates[0].rise_f_per_hour is None
    assert restarted.estimates[0].eta_minutes is None
