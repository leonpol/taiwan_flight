"""Unit tests for Telegram deal-alert triggers and message formatting."""

from __future__ import annotations

from config import SearchConfig
from notifier import classify_alert_reasons, format_telegram_message


def _sample_snapshot(min_price: int = 1420, delta: int | None = -95) -> dict:
    return {
        "run_date": "2026-11-19",
        "summary": {
            "strict_total_count": 4,
            "min_strict_price_usd": min_price,
            "min_ideal_price_usd": min_price,
        },
        "daily_trend": [
            {"run_date": "2026-11-18", "min_strict_price_usd": 2213},
            {"run_date": "2026-11-19", "min_strict_price_usd": min_price},
        ],
        "strict_matches": [
            {
                "price_usd": min_price,
                "price_delta_usd": delta,
                "outbound_date": "2027-10-07",
                "inbound_date": "2027-10-24",
                "taiwan_arrival_airport": "TPE",
                "taiwan_departure_airport": "TPE",
                "badges": ["Ideal 2–4h Layovers", "Single Airline Ticket"],
                "booking_url": "https://www.kiwi.com/en/booking/?direct=true",
                "outbound": {
                    "segments": [
                        {"origin_code": "TLV", "dest_code": "BKK"},
                        {"origin_code": "BKK", "dest_code": "TPE"},
                    ]
                },
                "inbound": {
                    "segments": [
                        {"origin_code": "TPE", "dest_code": "BKK"},
                        {"origin_code": "BKK", "dest_code": "TLV"},
                    ]
                },
                "outbound_layovers": [{"arrival_airport": "BKK", "duration_hours": 3.2}],
                "inbound_layovers": [{"arrival_airport": "BKK", "duration_hours": 3.2}],
            }
        ],
        "providers": {"google_flights": {"google_flights_return_unlocks_on": "2026-11-26"}},
    }


def test_classify_alert_reasons_detects_target_all_time_low_and_drop() -> None:
    cfg = SearchConfig(alert_target_usd=1500, alert_min_drop_usd=50)
    reasons = classify_alert_reasons(_sample_snapshot(1420, -95), cfg)
    assert any("Target price hit" in r for r in reasons)
    assert any("New all-time low" in r for r in reasons)
    assert any("Fare dropped $95" in r for r in reasons)


def test_format_telegram_message_renders_valid_html_and_links() -> None:
    snap = _sample_snapshot(1420, -95)
    reasons = classify_alert_reasons(snap)
    msg = format_telegram_message(snap, reasons, is_test=False)
    assert "Flight Deal Alert!" in msg
    assert "TLV→BKK→TPE" in msg
    assert "Book</a>" in msg
    assert "Google Flights</a>" in msg


def test_format_telegram_message_includes_eva_europe_direct() -> None:
    snap = _sample_snapshot(1720, None)
    snap["summary"]["eva_europe_direct_count"] = 1
    snap["summary"]["min_eva_europe_direct_price_usd"] = 1158
    snap["eva_europe_direct"] = [
        {
            "price_usd": 1158,
            "price_delta_usd": -42,
            "outbound_date": "2027-10-09",
            "inbound_date": "2027-10-24",
            "taiwan_arrival_airport": "TPE",
            "taiwan_departure_airport": "TPE",
            "badges": ["EVA Air Direct", "Munich Nonstop", "Single Airline Ticket"],
            "booking_url": "https://www.kiwi.com/en/booking/?eva=true",
            "outbound": {
                "segments": [
                    {"carrier_code": "BR", "flight_number": "72", "origin_code": "MUC", "dest_code": "TPE"},
                ]
            },
            "inbound": {
                "segments": [
                    {"carrier_code": "BR", "flight_number": "71", "origin_code": "TPE", "dest_code": "MUC"},
                ]
            },
        }
    ]
    msg = format_telegram_message(snap, [], is_test=False)
    assert "EVA EU→TPE: <b>$1158</b>" in msg
    assert "EVA Air Direct (Europe ↔ TPE):" in msg
    assert "MUC→TPE" in msg
    assert "BR72" in msg
    assert "TPE→MUC" in msg
    assert "BR71" in msg


def test_send_telegram_notification_splits_when_urls_exceed_entity_budget(monkeypatch) -> None:
    from unittest.mock import MagicMock, patch
    from notifier import TELEGRAM_MAX_HTML_CHARS, send_telegram_notification

    snap = _sample_snapshot(1704, None)
    long_url = "https://www.kiwi.com/en/booking/?token=" + ("x" * 1600)
    snap["strict_matches"] = [
        {**snap["strict_matches"][0], "booking_url": long_url} for _ in range(3)
    ]
    snap["summary"]["eva_europe_direct_count"] = 3
    snap["summary"]["min_eva_europe_direct_price_usd"] = 1158
    snap["eva_europe_direct"] = [
        {
            "price_usd": 1158,
            "price_delta_usd": None,
            "outbound_date": "2027-10-09",
            "inbound_date": "2027-10-24",
            "taiwan_arrival_airport": "TPE",
            "taiwan_departure_airport": "TPE",
            "badges": ["EVA Air Direct"],
            "booking_url": long_url,
            "outbound": {"segments": [{"carrier_code": "BR", "flight_number": "72", "origin_code": "MUC", "dest_code": "TPE"}]},
            "inbound": {"segments": [{"carrier_code": "BR", "flight_number": "71", "origin_code": "TPE", "dest_code": "MUC"}]},
        }
        for _ in range(3)
    ]

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"ok": True}

    with patch("notifier.requests.post", return_value=mock_resp) as mock_post:
        res = send_telegram_notification(snap, force=True)

    assert res["sent"] is True
    assert res["messages_sent"] == 2
    assert mock_post.call_count == 2
    sent_texts = [call.kwargs["json"]["text"] for call in mock_post.call_args_list]
    assert all(len(t) <= TELEGRAM_MAX_HTML_CHARS for t in sent_texts)
    assert "TLV→BKK→TPE" in sent_texts[0]
    assert "EVA Air Direct (Europe ↔ TPE)" in sent_texts[1]


def test_format_and_split_telegram_includes_israeli_asia(monkeypatch) -> None:
    from unittest.mock import MagicMock, patch
    from notifier import (
        TELEGRAM_MAX_HTML_CHARS,
        format_israeli_asia_telegram_message,
        send_telegram_notification,
    )

    snap = _sample_snapshot(1704, None)
    long_url = "https://www.kiwi.com/en/booking/?token=" + ("x" * 1600)
    snap["strict_matches"] = [{**snap["strict_matches"][0], "booking_url": long_url} for _ in range(3)]
    snap["summary"]["eva_europe_direct_count"] = 1
    snap["summary"]["min_eva_europe_direct_price_usd"] = 1029
    snap["eva_europe_direct"] = [
        {
            "price_usd": 1029,
            "price_delta_usd": None,
            "outbound_date": "2027-10-09",
            "inbound_date": "2027-10-24",
            "taiwan_arrival_airport": "TPE",
            "taiwan_departure_airport": "TPE",
            "badges": ["EVA Air Direct"],
            "booking_url": long_url,
            "outbound": {"segments": [{"carrier_code": "BR", "flight_number": "88", "origin_code": "CDG", "dest_code": "TPE"}]},
            "inbound": {"segments": [{"carrier_code": "BR", "flight_number": "87", "origin_code": "TPE", "dest_code": "CDG"}]},
        }
    ]
    snap["summary"]["israeli_asia_count"] = 2
    snap["summary"]["min_israeli_asia_price_usd"] = 1239
    snap["israeli_asia_flights"] = [
        {
            "price_usd": 1239,
            "price_delta_usd": -60,
            "outbound_date": "2027-10-04",
            "inbound_date": "2027-10-23",
            "taiwan_arrival_airport": "BKK",
            "taiwan_departure_airport": "BKK",
            "badges": ["Arkia (IZ)", "Bangkok Nonstop", "Single Airline Ticket"],
            "booking_url": long_url,
            "outbound": {"segments": [{"carrier_code": "IZ", "flight_number": "591", "origin_code": "TLV", "dest_code": "BKK"}]},
            "inbound": {"segments": [{"carrier_code": "IZ", "flight_number": "592", "origin_code": "BKK", "dest_code": "TLV"}]},
        },
        {
            "price_usd": 1432,
            "price_delta_usd": None,
            "outbound_date": "2027-10-04",
            "inbound_date": "2027-10-23",
            "taiwan_arrival_airport": "BKK",
            "taiwan_departure_airport": "BKK",
            "badges": ["El Al (LY)", "Bangkok Nonstop", "Single Airline Ticket"],
            "booking_url": "https://www.google.com/travel/flights/search?tfs=ly",
            "outbound": {"segments": [{"carrier_code": "LY", "flight_number": "85", "origin_code": "TLV", "dest_code": "BKK"}]},
            "inbound": {"segments": [{"carrier_code": "LY", "flight_number": "82", "origin_code": "BKK", "dest_code": "TLV"}]},
        },
    ]

    standalone = format_israeli_asia_telegram_message(snap)
    assert "Israeli Carriers: TLV ↔ BKK / HKG / India" in standalone
    assert "Arkia" in standalone and "IZ591" in standalone
    assert "El Al" in standalone and "LY85" in standalone
    assert "Skyscanner</a>" in standalone
    assert "ISTA</a>" in standalone

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"ok": True}

    with patch("notifier.requests.post", return_value=mock_resp) as mock_post:
        res = send_telegram_notification(snap, force=True)

    assert res["sent"] is True
    assert res["messages_sent"] == 3
    sent_texts = [call.kwargs["json"]["text"] for call in mock_post.call_args_list]
    assert all(len(t) <= TELEGRAM_MAX_HTML_CHARS for t in sent_texts)
    assert "IL→Asia: <b>$1239</b>" in sent_texts[0]
    assert "EVA Air Direct (Europe ↔ TPE)" in sent_texts[1]
    assert "Israeli Carriers: TLV ↔ BKK / HKG / India" in sent_texts[2]
