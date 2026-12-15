"""Unit tests for Kiwi GraphQL filter construction and Google Flights SOCS cookie handling."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from config import DEFAULT_CONFIG
from providers.google_flights import (
    DEFAULT_GOOGLE_SOCS_COOKIE,
    GOOGLE_FLIGHTS_URL,
    _SocsFetchIntegration,
    _parse_gf_oneway_html,
)
from providers.kiwi_graphql import _build_kiwi_filter


def test_kiwi_filter_omits_exclude_when_stopover_countries_present() -> None:
    filt = _build_kiwi_filter(
        {"allowReturnFromDifferentCity": True},
        {"stopoverCountries": ["TH", "HK", "TR", "AE"], "stopoverTime": {"start": 2, "end": 28}},
        DEFAULT_CONFIG,
    )
    assert "excludeStopoverCountries" not in filt
    assert filt["stopoverCountries"] == ["TH", "HK"]
    assert filt["stopoverTime"] == {"start": 2, "end": 28}


def test_kiwi_filter_sets_exclude_when_no_stopover_countries() -> None:
    filt = _build_kiwi_filter(
        {"allowReturnFromDifferentCity": True},
        {"maxStopsCount": 1, "stopoverTime": {"start": 2, "end": 28}},
        DEFAULT_CONFIG,
    )
    assert "stopoverCountries" not in filt
    assert set(filt["excludeStopoverCountries"]) == set(DEFAULT_CONFIG.excluded_countries)


def test_google_flights_socs_integration_attaches_cookie() -> None:
    mock_resp = MagicMock()
    mock_resp.text = "<html>ok</html>"
    mock_client = MagicMock()
    mock_client.get.return_value = mock_resp

    fake_query = MagicMock()
    fake_query.params.return_value = {"tfs": "abc", "hl": "en", "curr": "USD"}

    with patch("providers.google_flights.Client", return_value=mock_client) as mock_cls:
        fetcher = _SocsFetchIntegration(timeout=15)
        html = fetcher.fetch_html(fake_query)

    assert html == "<html>ok</html>"
    mock_cls.assert_called_once_with(
        impersonate="chrome_145",
        impersonate_os="macos",
        referer=True,
        cookie_store=True,
        cookies={"SOCS": DEFAULT_GOOGLE_SOCS_COOKIE},
        timeout=15,
    )
    mock_client.get.assert_called_once_with(
        GOOGLE_FLIGHTS_URL,
        params={"tfs": "abc", "hl": "en", "curr": "USD"},
    )


def test_google_flights_parser_detects_consent_wall() -> None:
    consent_html = '<html><body><form action="https://consent.google.com/save"></form></body></html>'
    secs, err = _parse_gf_oneway_html(consent_html, "https://www.google.com/travel/flights", True)
    assert secs == []
    assert err == "google_consent_wall"


def test_kiwi_filter_omits_stopover_filters_for_nonstop() -> None:
    filt = _build_kiwi_filter(
        {"allowReturnFromDifferentCity": False},
        {"maxStopsCount": 0, "carriers": ["BR"]},
        DEFAULT_CONFIG,
    )
    assert filt["maxStopsCount"] == 0
    assert filt["carriers"] == ["BR"]
    assert "excludeStopoverCountries" not in filt
    assert "stopoverCountries" not in filt


def test_build_google_flights_url_supports_europe_origin_and_open_jaw() -> None:
    from providers.google_flights import build_google_flights_url

    rt_url = build_google_flights_url(
        out_date="2027-10-09",
        in_date="2027-10-24",
        out_dest="TPE",
        in_orig="TPE",
        origin="MUC",
        return_dest="MUC",
        max_stops=0,
        airlines=["BR"],
    )
    oj_url = build_google_flights_url(
        out_date="2027-10-06",
        in_date="2027-10-24",
        out_dest="TPE",
        in_orig="TPE",
        origin="MXP",
        return_dest="VIE",
        max_stops=0,
        airlines=["BR"],
    )
    assert rt_url.startswith("https://www.google.com/travel/flights/search?tfs=")
    assert oj_url.startswith("https://www.google.com/travel/flights/search?tfs=")
    assert rt_url != oj_url


def test_select_eva_rt_pairs_includes_vie_oct4_to_oct20() -> None:
    from datetime import date
    from providers.google_flights import _select_eva_rt_pairs

    pairs = _select_eva_rt_pairs(DEFAULT_CONFIG, today=date(2026, 12, 9))
    assert ("VIE", "2027-10-04", "2027-10-20") in pairs
    assert ("MUC", "2027-10-09", "2027-10-24") in pairs
    # Every selected pair stays compact for Google Flights rate limits
    assert len(pairs) <= 45


def test_query_gf_roundtrip_eva_builds_single_ticket_itinerary() -> None:
    from models import FlightSector, FlightSegment
    from providers.google_flights import _query_gf_roundtrip_eva

    out_seg = FlightSegment(
        carrier_code="BR",
        carrier_name="EVA Air",
        flight_number="66",
        operating_carrier="BR",
        origin_code="VIE",
        origin_name="Vienna",
        origin_city="Vienna",
        origin_country="AT",
        dest_code="TPE",
        dest_name="Taipei Taoyuan",
        dest_city="Taipei Taoyuan",
        dest_country="TW",
        departure_local="2027-10-04T12:30:00",
        arrival_local="2027-10-05T06:30:00",
        duration_minutes=720,
    )
    out_sec = FlightSector(segments=[out_seg], total_duration_minutes=720)

    with (
        patch("providers.google_flights.fetch_flights_html", return_value="<html></html>"),
        patch(
            "providers.google_flights._parse_gf_oneway_html",
            return_value=([(960, 1, out_sec, "https://www.google.com/travel/flights/search?tfs=rt")], None),
        ),
    ):
        _lbl, items, err = _query_gf_roundtrip_eva("VIE", "2027-10-04", "2027-10-20", DEFAULT_CONFIG)

    assert err is None
    assert len(items) == 1
    it = items[0]
    assert it.source_provider == "google_flights_eva_eu_rt"
    assert it.price_usd == 960
    assert it.pnr_count == 1
    assert it.ticket_structure == "single_ticket"
    assert it.inbound.segments[0].carrier_code == "BR"
    assert it.inbound.segments[0].flight_number == "65"
    assert it.inbound.segments[0].departure_local.startswith("2027-10-20")


def test_select_israeli_asia_rt_pairs_balances_bkk_and_probes_hkg_india() -> None:
    from datetime import date
    from providers.google_flights import _select_israeli_asia_rt_pairs

    kiwi_bkk_pairs = [
        ("BKK", "2027-10-04", "2027-10-23"),
        ("BKK", "2027-10-03", "2027-10-19"),
        ("BKK", "2027-10-06", "2027-10-20"),
    ]
    pairs = _select_israeli_asia_rt_pairs(
        DEFAULT_CONFIG,
        today=date(2026, 12, 15),
        candidate_pairs=kiwi_bkk_pairs,
    )
    assert ("BKK", "2027-10-04", "2027-10-23") in pairs
    assert any(p[0] == "HKG" for p in pairs)
    assert any(p[0] == "BOM" for p in pairs)
    assert any(p[0] == "DEL" for p in pairs)
    assert len(pairs) <= 25


def test_query_gf_roundtrip_israeli_asia_filters_to_israeli_carriers() -> None:
    from models import FlightSector, FlightSegment
    from providers.google_flights import _query_gf_roundtrip_israeli_asia

    ly_seg = FlightSegment(
        carrier_code="LY",
        carrier_name="El Al",
        flight_number="85",
        operating_carrier="LY",
        origin_code="TLV",
        origin_name="Tel Aviv",
        origin_city="Tel Aviv",
        origin_country="IL",
        dest_code="BKK",
        dest_name="Bangkok",
        dest_city="Bangkok",
        dest_country="TH",
        departure_local="2027-10-04T20:45:00",
        arrival_local="2027-10-05T12:15:00",
        duration_minutes=690,
    )
    iz_seg = FlightSegment(
        carrier_code="IZ",
        carrier_name="Arkia",
        flight_number="591",
        operating_carrier="IZ",
        origin_code="TLV",
        origin_name="Tel Aviv",
        origin_city="Tel Aviv",
        origin_country="IL",
        dest_code="BKK",
        dest_name="Bangkok",
        dest_city="Bangkok",
        dest_country="TH",
        departure_local="2027-10-04T22:00:00",
        arrival_local="2027-10-05T13:30:00",
        duration_minutes=690,
    )
    tg_seg = FlightSegment(
        carrier_code="TG",
        carrier_name="Thai Airways",
        flight_number="999",
        operating_carrier="TG",
        origin_code="TLV",
        origin_name="Tel Aviv",
        origin_city="Tel Aviv",
        origin_country="IL",
        dest_code="BKK",
        dest_name="Bangkok",
        dest_city="Bangkok",
        dest_country="TH",
        departure_local="2027-10-04T19:00:00",
        arrival_local="2027-10-05T10:30:00",
        duration_minutes=690,
    )
    parsed = [
        (1432, 1, FlightSector(segments=[ly_seg], total_duration_minutes=690), "https://www.google.com/travel/flights/search?tfs=ly"),
        (1240, 1, FlightSector(segments=[iz_seg], total_duration_minutes=690), "https://www.google.com/travel/flights/search?tfs=iz"),
        (1100, 1, FlightSector(segments=[tg_seg], total_duration_minutes=690), "https://www.google.com/travel/flights/search?tfs=tg"),
    ]

    with (
        patch("providers.google_flights.fetch_flights_html", return_value="<html></html>"),
        patch("providers.google_flights._parse_gf_oneway_html", return_value=(parsed, None)),
    ):
        _lbl, items, err = _query_gf_roundtrip_israeli_asia("BKK", "2027-10-04", "2027-10-23", DEFAULT_CONFIG)

    assert err is None
    assert len(items) == 2
    carriers = {it.outbound.segments[0].carrier_code: it for it in items}
    assert set(carriers.keys()) == {"LY", "IZ"}
    assert carriers["LY"].price_usd == 1432
    assert carriers["LY"].inbound.segments[0].carrier_code == "LY"
    assert carriers["IZ"].price_usd == 1240
    assert carriers["IZ"].inbound.segments[0].carrier_code == "IZ"


def test_build_skyscanner_and_kayak_urls() -> None:
    from providers.google_flights import build_kayak_url, build_skyscanner_url

    assert (
        build_skyscanner_url("2027-10-04", "2027-10-23", "BKK")
        == "https://www.skyscanner.co.il/transport/flights/tlv/bkk/271004/271023/?preferdirects=true"
    )
    assert (
        build_kayak_url("2027-10-04", "2027-10-23", "BOM")
        == "https://www.kayak.com/flights/TLV-BOM/2027-10-04/2027-10-23?sort=price_a&fs=stops=0"
    )
