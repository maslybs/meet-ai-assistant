import json
import re
from typing import Any
from datetime import datetime, timezone, timedelta
from .http import fetch_json
from urllib.parse import urlencode

_GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

_WEATHER_CODES_UK = {
    0: "ясно", 1: "переважно ясно", 2: "мінлива хмарність", 3: "хмарно",
    45: "туман", 48: "паморозь, туман", 51: "слабка мряка", 53: "мряка", 55: "сильна мряка",
    56: "слабка крижана мряка", 57: "сильна крижана мряка", 61: "слабкий дощ", 63: "дощ",
    65: "сильний дощ", 66: "слабкий крижаний дощ", 67: "сильний крижаний дощ",
    71: "слабкий сніг", 73: "сніг", 75: "сильний сніг", 77: "снігові зерна",
    80: "слабкі зливи", 81: "зливи", 82: "сильні зливи", 85: "слабкі снігові зливи",
    86: "сильні снігові зливи", 95: "гроза", 96: "гроза з градом", 99: "сильна гроза з градом",
}


def _weather_label(code: Any) -> str:
    try:
        return _WEATHER_CODES_UK.get(int(code), f"код погоди {code}")
    except Exception:
        return "невідомо"


async def _fetch_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    full_url = f"{url}?{urlencode(params, doseq=True)}"
    return await fetch_json(full_url, headers={"User-Agent": "VoiceAgentWeather/1.0", "Accept": "application/json"}, timeout=15)


def _normalize_location(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


async def geocode_location(location: str) -> dict[str, Any]:
    location = _normalize_location(location)
    if not location:
        raise ValueError("Потрібна назва місця, наприклад: Львів, Київ, Варшава.")
    data = await _fetch_json(_GEOCODING_URL, {"name": location, "count": 5, "language": "uk", "format": "json"})
    results = data.get("results") or []
    if not results:
        raise ValueError(f"Не знайшла місце '{location}'. Спробуй уточнити місто або країну.")
    normalized = location.casefold()
    selected = results[0]
    for item in results:
        name = str(item.get("name") or "").casefold()
        country = str(item.get("country") or "").casefold()
        admin1 = str(item.get("admin1") or "").casefold()
        if normalized in {name, f"{name}, {country}", f"{name}, {admin1}", f"{name}, {admin1}, {country}"}:
            selected = item
            break
    return selected


def _format_place(place: dict[str, Any]) -> str:
    parts = [place.get("name"), place.get("admin1"), place.get("country")]
    return ", ".join(str(part) for part in parts if part)


def _safe_index(values: Any, index: int, default: Any = None) -> Any:
    if isinstance(values, list) and 0 <= index < len(values):
        return values[index]
    return default


def _upcoming_hour_indices(data):
    # Open-Meteo returns local wall-clock times plus the corresponding UTC offset.
    local_now = datetime.now(timezone.utc) + timedelta(seconds=data.get("utc_offset_seconds", 0))
    cutoff = local_now.replace(tzinfo=None).isoformat(timespec="minutes")
    return [idx for idx, value in enumerate((data.get("hourly") or {}).get("time") or [])
            if isinstance(value, str) and value >= cutoff][:24]


async def get_weather(_: Any = None, location: str = "Львів", days: int | str = 3, when: str = "") -> str:
    """Get current weather and forecast for any place by name."""
    try:
        days_value = max(1, min(int(days), 7))
    except Exception:
        days_value = 3

    if "завтра" in when.casefold() or "tomorrow" in when.casefold():
        days_value = max(2, days_value)

    try:
        place = await geocode_location(location)
    except Exception as exc:
        return str(exc)

    try:
        data = await _fetch_json(
            _FORECAST_URL,
            {
                "latitude": place.get("latitude"),
                "longitude": place.get("longitude"),
                "timezone": "auto",
                "forecast_days": days_value,
                "current": ["temperature_2m", "apparent_temperature", "relative_humidity_2m", "precipitation", "weather_code", "wind_speed_10m", "wind_gusts_10m"],
                "hourly": ["temperature_2m", "apparent_temperature", "precipitation_probability", "precipitation", "weather_code", "wind_speed_10m"],
                "daily": ["weather_code", "temperature_2m_max", "temperature_2m_min", "precipitation_probability_max", "precipitation_sum", "wind_speed_10m_max"],
            },
        )
    except Exception as exc:
        return f"Не вдалося отримати погоду для '{location}': {exc}"

    current = data.get("current") or {}
    daily = data.get("daily") or {}
    hourly = data.get("hourly") or {}
    result: dict[str, Any] = {
        "location": {
            "query": location,
            "resolved": _format_place(place),
            "latitude": place.get("latitude"),
            "longitude": place.get("longitude"),
            "timezone": data.get("timezone"),
        },
        "current": {
            "time": current.get("time"),
            "temperature_c": current.get("temperature_2m"),
            "feels_like_c": current.get("apparent_temperature"),
            "humidity_percent": current.get("relative_humidity_2m"),
            "precipitation_mm": current.get("precipitation"),
            "condition": _weather_label(current.get("weather_code")),
            "weather_code": current.get("weather_code"),
            "wind_kmh": current.get("wind_speed_10m"),
            "gusts_kmh": current.get("wind_gusts_10m"),
        },
        "forecast_days": [],
        "next_hours": [],
        "source": "Open-Meteo",
        "instruction": "Відповідай природно українською. Для 'зараз' дай current. Для 'завтра/на тиждень' використовуй forecast_days. Не вигадуй дані поза JSON.",
    }

    for idx, date_value in enumerate((daily.get("time") or [])[:days_value]):
        result["forecast_days"].append({
            "date": date_value,
            "condition": _weather_label(_safe_index(daily.get("weather_code"), idx)),
            "weather_code": _safe_index(daily.get("weather_code"), idx),
            "temperature_max_c": _safe_index(daily.get("temperature_2m_max"), idx),
            "temperature_min_c": _safe_index(daily.get("temperature_2m_min"), idx),
            "precipitation_probability_max_percent": _safe_index(daily.get("precipitation_probability_max"), idx),
            "precipitation_sum_mm": _safe_index(daily.get("precipitation_sum"), idx),
            "wind_max_kmh": _safe_index(daily.get("wind_speed_10m_max"), idx),
        })

    for idx in _upcoming_hour_indices(data):
        time_value = (hourly.get("time") or [])[idx]
        result["next_hours"].append({
            "time": time_value,
            "temperature_c": _safe_index(hourly.get("temperature_2m"), idx),
            "feels_like_c": _safe_index(hourly.get("apparent_temperature"), idx),
            "condition": _weather_label(_safe_index(hourly.get("weather_code"), idx)),
            "precipitation_probability_percent": _safe_index(hourly.get("precipitation_probability"), idx),
            "precipitation_mm": _safe_index(hourly.get("precipitation"), idx),
            "wind_kmh": _safe_index(hourly.get("wind_speed_10m"), idx),
        })

    if when:
        result["user_when_hint"] = when
    return json.dumps(result, ensure_ascii=False)


__all__ = ["get_weather", "geocode_location"]
