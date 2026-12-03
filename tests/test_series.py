"""Price and weather input tests, including Dutch clock changes."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.smart_heat_optimizer.series import (
    Interval,
    make_slots,
    price_intervals,
    solar_intervals,
    weather_points,
)

AMSTERDAM = ZoneInfo("Europe/Amsterdam")


@pytest.mark.parametrize(("day", "hours"), [(29, 23), (25, 25)])
@pytest.mark.parametrize("factor", [1, 4])
def test_local_day_dst(day, hours, factor):
    month = 3 if hours == 23 else 10
    now = datetime(2026, month, day, 0, tzinfo=AMSTERDAM)
    quarter = 60 // factor
    prices = price_intervals(
        {"today": list(range(hours * factor)), "tomorrow": [0.20] * (24 * factor)},
        now,
        AMSTERDAM,
        now,
    )
    assert len(prices) == (hours + 24) * factor
    assert prices[hours * factor].start.astimezone(AMSTERDAM).hour == 0
    assert prices[hours * factor - 1].end - prices[0].start == timedelta(hours=hours)
    assert all(item.end - item.start == timedelta(minutes=quarter) for item in prices)


def test_timestamped_price_units_and_stale_numeric_data():
    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    prices = price_intervals(
        {
            "unit_of_measurement": "EUR/MWh",
            "raw_today": [
                {
                    "start": now.isoformat(),
                    "end": (now + timedelta(hours=1)).isoformat(),
                    "value": -20,
                }
            ],
            "tomorrow": [90] * 24,
        },
        now,
        AMSTERDAM,
        now - timedelta(days=1),
        1.21,
        0.1,
    )
    assert len(prices) == 1
    assert prices[0].value == pytest.approx(0.0758)


def test_gap_and_partial_first_slot():
    now = datetime(2026, 12, 2, 12, 5, tzinfo=UTC)
    start = now.replace(minute=0)
    prices = (
        Interval(start, start + timedelta(minutes=30), -0.02),
        Interval(start + timedelta(minutes=45), start + timedelta(hours=1), 0.2),
    )
    solar = solar_intervals(
        {
            "forecast": [
                {
                    "start": (start + timedelta(minutes=10)).isoformat(),
                    "end": (start + timedelta(minutes=25)).isoformat(),
                    "surplus_kw": 2,
                }
            ]
        },
        now,
    )
    slots = make_slots(
        now, prices, ((start, 3.0), (start + timedelta(hours=1), 5.0)), solar, 0.6
    )
    assert len(slots) == 2
    assert slots[0].hours == pytest.approx(1 / 6)
    assert slots[0].outside == pytest.approx(10 / 3)
    assert slots[0].solar_kw == 1.0
    assert slots[1].solar_kw == pytest.approx(4 / 3)


def test_weather_fahrenheit_and_invalid_prices():
    now = datetime(2026, 12, 2, tzinfo=UTC)
    assert weather_points(
        [{"datetime": now.isoformat(), "temperature": "50"}], "°F"
    ) == ((now, 10.0),)
    assert not price_intervals({"today": [float("nan")] * 24}, now, AMSTERDAM, now)


def test_full_tariff_horizon_when_hourly_weather_ends_early():
    now = datetime(2026, 12, 2, 1, tzinfo=UTC)
    end = now + timedelta(hours=47)
    prices = (Interval(now, end, 0.20),)
    weather = tuple((now + timedelta(hours=i), 10 - i) for i in range(8))
    slots = make_slots(now, prices, weather, (), 0.65, extend_weather=True)
    assert len(slots) == 188
    assert slots[-1].start + timedelta(minutes=15) == end
    assert slots[-1].outside == 3
    assert slots[0].confidence > slots[20].confidence > slots[-1].confidence
