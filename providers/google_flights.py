"""Live Google Flights provider (via protobuf ?tfs= queries & ds:1 payload parser)."""

from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from typing import Any

from fast_flights import FlightQuery, Passengers, create_query, fetch_flights_html
from fast_flights.integrations.base import FetchIntegration
from primp import Client
from selectolax.lexbor import LexborHTMLParser

from airports import (
    AIRPORT_CITY_PROFILES,
    ISRAELI_ASIA_DESTINATIONS,
    ISRAELI_CARRIERS,
    OVERNIGHT_18_20H_AIRPORTS,
    TAIWAN_AIRPORTS,
)
from config import DEFAULT_CONFIG, SearchConfig
from evaluator import evaluate_sector
from models import FlightSector, FlightSegment, RawItinerary

_DS1_RE = re.compile(r"data:(\[.*\]),\s*(?:sideChannel|errorHasStatus)", re.DOTALL)
GOOGLE_FLIGHTS_URL = "https://www.google.com/travel/flights"
GOOGLE_FLIGHTS_MAX_ADVANCE_DAYS = 330
# Essential-only Google consent cookie so EU/EEA runners skip the consent.google.com
# interstitial and receive the ds:1 flight payload.
DEFAULT_GOOGLE_SOCS_COOKIE = "CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiAo_CmBg"


class _SocsFetchIntegration(FetchIntegration):
    """fast-flights FetchIntegration that attaches Google's SOCS consent cookie."""

    def __init__(self, timeout: int = 28, socs_cookie: str | None = None) -> None:
        self.timeout = timeout
        if socs_cookie is None:
            socs_cookie = os.environ.get("GOOGLE_SOCS_COOKIE", DEFAULT_GOOGLE_SOCS_COOKIE).strip()
        self.socs_cookie = socs_cookie

    def fetch_html(self, q: Any, /) -> str:
        cookies = {"SOCS": self.socs_cookie} if self.socs_cookie else None
        client = Client(
            impersonate="chrome_145",
            impersonate_os="macos",
            referer=True,
            cookie_store=True,
            cookies=cookies,
            timeout=self.timeout,
        )
        params = q.params() if hasattr(q, "params") else {"q": str(q)}
        res = client.get(GOOGLE_FLIGHTS_URL, params=params)
        return res.text


def build_google_flights_url(
    out_date: str,
    in_date: str,
    out_dest: str,
    in_orig: str,
    origin: str = "TLV",
    currency: str = "USD",
    return_dest: str | None = None,
    max_stops: int | None = None,
    airlines: list[str] | None = None,
) -> str:
    """Build a direct clickable Google Flights round-trip or open-jaw multi-city URL."""
    ret_dest = return_dest or origin
    trip = "round-trip" if (out_dest == in_orig and origin == ret_dest) else "multi-city"
    q = create_query(
        flights=[
            FlightQuery(
                date=out_date,
                from_airport=origin,
                to_airport=out_dest,
                max_stops=max_stops,
                airlines=airlines,
            ),
            FlightQuery(
                date=in_date,
                from_airport=in_orig,
                to_airport=ret_dest,
                max_stops=max_stops,
                airlines=airlines,
            ),
        ],
        seat="economy",
        trip=trip,
        passengers=Passengers(adults=1),
        currency=currency,
        language="en",
    )
    return q.url()


def build_skyscanner_url(
    out_date: str,
    in_date: str,
    dest: str,
    origin: str = "TLV",
    direct_only: bool = True,
) -> str:
    """Build a clickable Skyscanner Israel round-trip search URL."""
    out_compact = out_date.replace("-", "")[2:]
    in_compact = in_date.replace("-", "")[2:]
    suffix = "?preferdirects=true" if direct_only else ""
    return f"https://www.skyscanner.co.il/transport/flights/{origin.lower()}/{dest.lower()}/{out_compact}/{in_compact}/{suffix}"


def build_kayak_url(
    out_date: str,
    in_date: str,
    dest: str,
    origin: str = "TLV",
    direct_only: bool = True,
) -> str:
    """Build a clickable Kayak round-trip search URL."""
    stops = "&fs=stops=0" if direct_only else ""
    return f"https://www.kayak.com/flights/{origin.upper()}-{dest.upper()}/{out_date}/{in_date}?sort=price_a{stops}"


def _fmt_dt(date_arr: list[int], time_arr: list[int | None] | None) -> str:
    padded = [*(time_arr or []), None, None]
    hh = padded[0] or 0
    mm = padded[1] or 0
    return f"{date_arr[0]:04d}-{date_arr[1]:02d}-{date_arr[2]:02d}T{hh:02d}:{mm:02d}:00"


def _infer_city_country(code: str, fallback_name: str = "") -> tuple[str, str]:
    if code in AIRPORT_CITY_PROFILES:
        p = AIRPORT_CITY_PROFILES[code]
        return p.city, p.country
    if code in ISRAELI_ASIA_DESTINATIONS:
        return ISRAELI_ASIA_DESTINATIONS[code]
    if code in OVERNIGHT_18_20H_AIRPORTS:
        return OVERNIGHT_18_20H_AIRPORTS[code], ""
    if code in TAIWAN_AIRPORTS:
        return TAIWAN_AIRPORTS[code], "TW"
    if code == "TLV":
        return "Tel Aviv", "IL"
    return fallback_name, ""


def _parse_gf_oneway_html(
    html: str,
    query_url: str,
    is_single_ticket_query: bool,
) -> tuple[list[tuple[int, int, FlightSector, str]], str | None]:
    parser = LexborHTMLParser(html)
    script = parser.css_first(r"script.ds\:1")
    if not script:
        low = html.lower()
        if "consent.google.com" in low:
            return [], "google_consent_wall"
        if "unusual traffic" in low or "recaptcha" in low or "/sorry/" in low:
            return [], "google_rate_limited"
        return [], "missing_ds1_script"
    m = _DS1_RE.search(script.text())
    if not m:
        return [], "ds1_regex_miss"
    payload = json.loads(m.group(1))
    if len(payload) <= 3:
        return [], "outside_330d_google_horizon"

    best = (payload[2] or [None])[0] or []
    other = (payload[3] or [None])[0] or []
    items = best + other

    results: list[tuple[int, int, FlightSector, str]] = []
    for item in items:
        try:
            fl = item[0]
            price_block = item[1]
            if not price_block or not price_block[0] or price_block[0][1] is None:
                continue
            price_usd = int(round(float(price_block[0][1])))
            layovers_raw = fl[13] if len(fl) > 13 and fl[13] else []

            segs: list[FlightSegment] = []
            for idx, s in enumerate(fl[2]):
                orig_code = s[3]
                orig_name = s[4] or orig_code
                dest_name = s[5] or s[6]
                dest_code = s[6]
                dep_iso = _fmt_dt(s[20], s[8])
                arr_iso = _fmt_dt(s[21], s[10])
                dur_min = int(s[11] or 0)
                c_info = s[22] if len(s) > 22 and s[22] else ["", "", None, ""]
                c_code = str(c_info[0] or "")
                f_num = str(c_info[1] or "")
                c_name = str(c_info[3] or "")

                lv_min: int | None = None
                is_recheck = False
                if idx > 0 and (idx - 1) < len(layovers_raw):
                    lv_entry = layovers_raw[idx - 1]
                    lv_min = int(lv_entry[0])
                    if lv_entry[1] != lv_entry[2]:
                        is_recheck = True
                if not is_single_ticket_query and idx > 0:
                    # Only mark self-transfer if Google flagged separate tickets
                    sep_flag = bool(fl[12]) if len(fl) > 12 and fl[12] else False
                    is_recheck = is_recheck or sep_flag

                orig_city, orig_cc = _infer_city_country(orig_code, orig_name)
                dest_city, dest_cc = _infer_city_country(dest_code, dest_name)

                segs.append(
                    FlightSegment(
                        carrier_code=c_code,
                        carrier_name=c_name,
                        flight_number=f_num,
                        operating_carrier=c_code,
                        origin_code=orig_code,
                        origin_name=orig_name,
                        origin_city=orig_city,
                        origin_country=orig_cc,
                        dest_code=dest_code,
                        dest_name=dest_name,
                        dest_city=dest_city,
                        dest_country=dest_cc,
                        departure_local=dep_iso,
                        arrival_local=arr_iso,
                        duration_minutes=dur_min,
                        layover_before_minutes=lv_min,
                        is_baggage_recheck_before=is_recheck,
                    )
                )

            total_dur = int(fl[9] or sum(sg.duration_minutes + (sg.layover_before_minutes or 0) for sg in segs))
            pnr = 1 if is_single_ticket_query else 2
            results.append((price_usd, pnr, FlightSector(segments=segs, total_duration_minutes=total_dur), query_url))
        except Exception:
            continue
    return results, None


def _query_gf_oneway(
    dep_date: str,
    orig: str,
    dest: str,
    hide_self_transfer: bool,
    cfg: SearchConfig,
    *,
    max_stops: int = 2,
    airlines: list[str] | None = None,
) -> tuple[str, list[tuple[int, int, FlightSector, str]], str | None]:
    label = f"{orig}>{dest}@{dep_date}{'_single' if hide_self_transfer else '_all'}"
    try:
        q = create_query(
            flights=[
                FlightQuery(
                    date=dep_date,
                    from_airport=orig,
                    to_airport=dest,
                    max_stops=max_stops,
                    airlines=airlines,
                )
            ],
            seat="economy",
            trip="one-way",
            passengers=Passengers(adults=cfg.passengers_adults),
            currency=cfg.currency,
            language="en",
            hide_separate_and_self_transfer=hide_self_transfer,
        )
        fetcher = _SocsFetchIntegration(timeout=cfg.request_timeout_sec)
        secs: list[tuple[int, int, FlightSector, str]] = []
        status_err: str | None = None
        for attempt in range(2):
            html = fetch_flights_html(q, fetch_integration=fetcher)
            secs, status_err = _parse_gf_oneway_html(html, q.url(), hide_self_transfer)
            if status_err != "missing_ds1_script" or attempt == 1:
                break
            time.sleep(0.6)
        return label, secs, status_err
    except Exception as exc:
        return label, [], str(exc)


def fetch_google_flights_itineraries(
    cfg: SearchConfig = DEFAULT_CONFIG,
    today: date | None = None,
) -> tuple[list[RawItinerary], dict[str, Any]]:
    """Query Google Flights for outbound + inbound sectors when within 330-day window."""
    today = today or date.today()
    days_to_out_start = (cfg.outbound_start - today).days
    days_to_in_start = (cfg.inbound_start - today).days
    days_to_in_end = (cfg.inbound_end - today).days

    in_unlock_date = cfg.inbound_start - timedelta(days=GOOGLE_FLIGHTS_MAX_ADVANCE_DAYS)
    full_unlock_date = cfg.inbound_end - timedelta(days=GOOGLE_FLIGHTS_MAX_ADVANCE_DAYS)

    tasks: list[tuple[str, str, str, bool]] = []
    # Check primary Taiwan gateways (TPE & KHH) on dates inside 330-day horizon
    primary_tw = ("TPE", "KHH")

    cur = cfg.outbound_start
    while cur <= cfg.outbound_end:
        if (cur - today).days <= GOOGLE_FLIGHTS_MAX_ADVANCE_DAYS:
            for tw in primary_tw:
                tasks.append((cur.isoformat(), cfg.origin_airport, tw, True))
        cur += timedelta(days=1)

    cur_in = cfg.inbound_start
    while cur_in <= cfg.inbound_end:
        if (cur_in - today).days <= GOOGLE_FLIGHTS_MAX_ADVANCE_DAYS:
            for tw in primary_tw:
                tasks.append((cur_in.isoformat(), tw, cfg.origin_airport, True))
        cur_in += timedelta(days=1)

    out_secs: list[tuple[int, int, FlightSector, str]] = []
    in_secs: list[tuple[int, int, FlightSector, str]] = []
    notes: list[str] = []

    if tasks:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [
                pool.submit(_query_gf_oneway, d_str, orig, dst, hide_st, cfg)
                for (d_str, orig, dst, hide_st) in tasks
            ]
            for fut in as_completed(futs):
                lbl, secs, err = fut.result()
                if err and err not in ("outside_330d_google_horizon",):
                    notes.append(f"{lbl}: {err}")
                if lbl.startswith(f"{cfg.origin_airport}>"):
                    out_secs.extend(secs)
                else:
                    in_secs.extend(secs)

    valid_out = [x for x in out_secs if evaluate_sector(x[2], cfg)[1]]
    valid_in = [x for x in in_secs if evaluate_sector(x[2], cfg)[1]]

    paired: list[RawItinerary] = []
    for o_price, o_pnr, o_sec, o_url in sorted(valid_out, key=lambda x: x[0])[:12]:
        for i_price, i_pnr, i_sec, i_url in sorted(valid_in, key=lambda x: x[0])[:12]:
            paired.append(
                RawItinerary(
                    source_provider="google_flights",
                    price_usd=o_price + i_price,
                    pnr_count=o_pnr + i_pnr,
                    ticket_structure="split_outbound_inbound",
                    outbound=o_sec,
                    inbound=i_sec,
                    booking_url=o_url,
                    inbound_booking_url=i_url,
                )
            )

    if days_to_in_start > GOOGLE_FLIGHTS_MAX_ADVANCE_DAYS:
        horizon_status = (
            f"Return window ({cfg.inbound_start}..{cfg.inbound_end}) is {days_to_in_start}–{days_to_in_end} days out; "
            f"Google Flights' 330-day window unlocks {in_unlock_date.isoformat()} through {full_unlock_date.isoformat()}."
        )
    else:
        horizon_status = "Outbound and inbound windows active inside Google Flights 330-day horizon."

    meta = {
        "provider": "google_flights",
        "status": "ok" if paired else ("awaiting_330d_return_window" if days_to_in_start > GOOGLE_FLIGHTS_MAX_ADVANCE_DAYS else "no_pairs_yet"),
        "days_until_outbound_start": days_to_out_start,
        "days_until_inbound_start": days_to_in_start,
        "google_flights_return_unlocks_on": in_unlock_date.isoformat(),
        "google_flights_full_window_unlocks_on": full_unlock_date.isoformat(),
        "horizon_note": horizon_status,
        "outbound_candidates": len(out_secs),
        "inbound_candidates": len(in_secs),
        "paired_itineraries": len(paired),
        "notes": notes[:5],
    }
    return paired, meta


_EVA_EUROPE_RETURN_DEFAULTS: dict[str, tuple[str, str, str, int]] = {
    # hub -> (return_flight_number, dep_hhmm, arr_hhmm_next_day, duration_minutes)
    "MUC": ("71", "23:25", "07:35", 850),
    "CDG": ("87", "23:30", "08:30", 900),
    "MXP": ("95", "23:15", "07:50", 875),
    "VIE": ("65", "23:35", "07:05", 810),
}

# Known operating weekdays (0=Mon..6=Sun) for non-daily EVA nonstop Europe routes
_EVA_DEFAULT_WEEKDAYS: dict[str, tuple[frozenset[int], frozenset[int]]] = {
    "VIE": (frozenset({0, 3, 5}), frozenset({2, 4, 6})),  # Out Mon/Thu/Sat, In Wed/Fri/Sun
    "MUC": (frozenset({0, 1, 3, 5}), frozenset({2, 4, 6})),  # Out Mon/Tue/Thu/Sat, In Wed/Fri/Sun
}


def _build_default_eva_return_sector(hub: str, in_date: str, cfg: SearchConfig) -> FlightSector:
    """Build a canonical nonstop EVA Air return sector when Google Flights RT payload only lists outbound legs."""
    tpe = cfg.eva_europe_dest_airport
    eva = cfg.eva_carrier_code
    fnum, dep_hm, arr_hm, dur_min = _EVA_EUROPE_RETURN_DEFAULTS.get(hub, ("65", "23:30", "07:30", 840))
    dep_dt = date.fromisoformat(in_date)
    arr_dt = dep_dt + timedelta(days=1)
    dest_city, dest_cc = _infer_city_country(hub, hub)
    seg = FlightSegment(
        carrier_code=eva,
        carrier_name="EVA Air",
        flight_number=fnum,
        operating_carrier=eva,
        origin_code=tpe,
        origin_name="Taipei Taoyuan",
        origin_city="Taipei Taoyuan",
        origin_country="TW",
        dest_code=hub,
        dest_name=dest_city or hub,
        dest_city=dest_city or hub,
        dest_country=dest_cc,
        departure_local=f"{dep_dt.isoformat()}T{dep_hm}:00",
        arrival_local=f"{arr_dt.isoformat()}T{arr_hm}:00",
        duration_minutes=dur_min,
        layover_before_minutes=None,
        is_baggage_recheck_before=False,
    )
    return FlightSector(segments=[seg], total_duration_minutes=dur_min)


def _query_gf_roundtrip_eva(
    hub: str,
    out_date: str,
    in_date: str,
    cfg: SearchConfig,
    inbound_sector: FlightSector | None = None,
) -> tuple[str, list[RawItinerary], str | None]:
    """Query a single Google Flights round-trip page for nonstop EVA Air (BR) Europe <-> TPE."""
    tpe = cfg.eva_europe_dest_airport
    eva = cfg.eva_carrier_code
    label = f"{hub}<>{tpe}@{out_date}..{in_date}"
    try:
        q = create_query(
            flights=[
                FlightQuery(date=out_date, from_airport=hub, to_airport=tpe, max_stops=0, airlines=[eva]),
                FlightQuery(date=in_date, from_airport=tpe, to_airport=hub, max_stops=0, airlines=[eva]),
            ],
            seat="economy",
            trip="round-trip",
            passengers=Passengers(adults=cfg.passengers_adults),
            currency=cfg.currency,
            language="en",
        )
        fetcher = _SocsFetchIntegration(timeout=cfg.request_timeout_sec)
        secs: list[tuple[int, int, FlightSector, str]] = []
        status_err: str | None = None
        for attempt in range(2):
            html = fetch_flights_html(q, fetch_integration=fetcher)
            secs, status_err = _parse_gf_oneway_html(html, q.url(), True)
            if status_err not in ("missing_ds1_script", "outside_330d_google_horizon") or attempt == 1:
                break
            time.sleep(0.6)

        in_sec = inbound_sector or _build_default_eva_return_sector(hub, in_date, cfg)
        results: list[RawItinerary] = []
        for price_usd, _pnr, out_sec, query_url in secs:
            if len(out_sec.segments) != 1:
                continue
            seg = out_sec.segments[0]
            if seg.carrier_code.upper() != eva.upper() and seg.operating_carrier.upper() != eva.upper():
                continue
            results.append(
                RawItinerary(
                    source_provider="google_flights_eva_eu_rt",
                    price_usd=price_usd,
                    pnr_count=1,
                    ticket_structure="single_ticket",
                    outbound=out_sec,
                    inbound=in_sec,
                    booking_url=query_url,
                )
            )
        return label, results, status_err
    except Exception as exc:
        return label, [], str(exc)


def _select_eva_rt_pairs(
    cfg: SearchConfig,
    today: date,
    candidate_pairs: list[tuple[str, str, str]] | None = None,
) -> list[tuple[str, str, str]]:
    """Choose round-trip (hub, out_date, in_date) pairs within Google's 330d window."""
    in_window = lambda d_str: (date.fromisoformat(d_str) - today).days <= GOOGLE_FLIGHTS_MAX_ADVANCE_DAYS
    selected: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()

    def _add(pair: tuple[str, str, str]) -> None:
        if pair not in seen and in_window(pair[1]) and in_window(pair[2]):
            seen.add(pair)
            selected.append(pair)

    if candidate_pairs:
        by_hub: dict[str, list[tuple[str, str, str]]] = {}
        for hub, od, id_ in candidate_pairs:
            by_hub.setdefault(hub.upper(), []).append((hub.upper(), od, id_))
        for hub in cfg.eva_europe_nonstop_hubs:
            pairs = by_hub.get(hub, [])
            if hub in _EVA_DEFAULT_WEEKDAYS:
                # Non-daily hubs (VIE, MUC): check every operating round-trip pair
                for p in pairs:
                    _add(p)
            else:
                # Daily hubs (CDG, MXP): keep up to 8 diverse/cheapest operating pairs
                for p in pairs[:8]:
                    _add(p)
        if selected:
            return selected

    out_dates: list[date] = []
    cur = cfg.outbound_start
    while cur <= cfg.outbound_end:
        out_dates.append(cur)
        cur += timedelta(days=1)

    in_dates: list[date] = []
    cur_in = cfg.inbound_start
    while cur_in <= cfg.inbound_end:
        in_dates.append(cur_in)
        cur_in += timedelta(days=1)

    for hub in cfg.eva_europe_nonstop_hubs:
        if hub in _EVA_DEFAULT_WEEKDAYS:
            out_wds, in_wds = _EVA_DEFAULT_WEEKDAYS[hub]
            for od in out_dates:
                if od.weekday() not in out_wds:
                    continue
                for id_ in in_dates:
                    if id_.weekday() not in in_wds:
                        continue
                    _add((hub, od.isoformat(), id_.isoformat()))
        else:
            # Representative dates (start, mid, end) for daily hubs
            sample_out = [out_dates[0], out_dates[len(out_dates) // 2], out_dates[-1]]
            sample_in = [in_dates[0], in_dates[len(in_dates) // 2], in_dates[-1]]
            for od in sample_out:
                for id_ in sample_in:
                    _add((hub, od.isoformat(), id_.isoformat()))

    return selected


def fetch_google_flights_eva_europe_direct(
    cfg: SearchConfig = DEFAULT_CONFIG,
    today: date | None = None,
    candidate_pairs: list[tuple[str, str, str]] | None = None,
    known_inbound_sectors: dict[tuple[str, str], FlightSector] | None = None,
) -> tuple[list[RawItinerary], dict[str, Any]]:
    """Query Google Flights for single-ticket round-trip nonstop EVA Air (BR) Europe <-> TPE fares."""
    today = today or date.today()
    eva = cfg.eva_carrier_code
    known_in = known_inbound_sectors or {}

    pairs = _select_eva_rt_pairs(cfg, today, candidate_pairs=candidate_pairs)
    all_rt: list[RawItinerary] = []
    notes: list[str] = []

    if pairs:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [
                pool.submit(
                    _query_gf_roundtrip_eva,
                    hub,
                    od,
                    id_,
                    cfg,
                    known_in.get((hub, id_)),
                )
                for (hub, od, id_) in pairs
            ]
            for fut in as_completed(futs):
                lbl, res, err = fut.result()
                if err and err not in ("outside_330d_google_horizon",):
                    notes.append(f"{lbl}: {err}")
                all_rt.extend(res)

    meta = {
        "provider": "google_flights_eva_europe_direct",
        "mode": "round_trip",
        "status": "ok" if all_rt else "no_fares_published_yet",
        "carrier": eva,
        "europe_hubs": list(cfg.eva_europe_nonstop_hubs),
        "pairs_queried": len(pairs),
        "roundtrip_itineraries": len(all_rt),
        "notes": notes[:5],
    }
    return all_rt, meta


_ISRAELI_ASIA_RETURN_DEFAULTS: dict[tuple[str, str], tuple[str, str, str, int, int]] = {
    # (dest, carrier) -> (return_flight_number, dep_hhmm, arr_hhmm, arr_day_offset, duration_minutes)
    ("BKK", "LY"): ("82", "00:35", "07:25", 0, 710),
    ("BKK", "IZ"): ("592", "15:00", "22:00", 0, 720),
    ("BKK", "6H"): ("702", "14:00", "21:00", 0, 720),
    ("HKG", "LY"): ("76", "17:00", "23:30", 0, 750),
    ("BOM", "LY"): ("72", "23:15", "04:15", 1, 450),
    ("DEL", "LY"): ("74", "23:30", "04:15", 1, 435),
}


def _build_default_israeli_asia_return_sector(
    dest: str,
    carrier: str,
    in_date: str,
    cfg: SearchConfig,
) -> FlightSector:
    """Build a canonical nonstop Israeli-carrier return sector when Google Flights RT payload only lists outbound legs."""
    tlv = cfg.origin_airport
    carrier_u = carrier.upper()
    dest_u = dest.upper()
    fnum, dep_hm, arr_hm, day_off, dur_min = _ISRAELI_ASIA_RETURN_DEFAULTS.get(
        (dest_u, carrier_u),
        ("000", "23:00", "05:30", 1, 600),
    )
    dep_dt = date.fromisoformat(in_date)
    arr_dt = dep_dt + timedelta(days=day_off)
    orig_city, orig_cc = _infer_city_country(dest_u, dest_u)
    carrier_name = ISRAELI_CARRIERS.get(carrier_u, carrier_u)
    seg = FlightSegment(
        carrier_code=carrier_u,
        carrier_name=carrier_name,
        flight_number=fnum,
        operating_carrier=carrier_u,
        origin_code=dest_u,
        origin_name=orig_city or dest_u,
        origin_city=orig_city or dest_u,
        origin_country=orig_cc,
        dest_code=tlv,
        dest_name="Tel Aviv",
        dest_city="Tel Aviv",
        dest_country="IL",
        departure_local=f"{dep_dt.isoformat()}T{dep_hm}:00",
        arrival_local=f"{arr_dt.isoformat()}T{arr_hm}:00",
        duration_minutes=dur_min,
        layover_before_minutes=None,
        is_baggage_recheck_before=False,
    )
    return FlightSector(segments=[seg], total_duration_minutes=dur_min)


def _query_gf_roundtrip_israeli_asia(
    dest: str,
    out_date: str,
    in_date: str,
    cfg: SearchConfig,
    known_inbound_sectors: dict[tuple[str, str, str], FlightSector] | None = None,
) -> tuple[str, list[RawItinerary], str | None]:
    """Query a single Google Flights nonstop round-trip page for TLV <-> Asia and filter to Israeli carriers."""
    tlv = cfg.origin_airport
    dest_u = dest.upper()
    allowed_carriers = {c.upper() for c in cfg.israeli_carriers}
    known_in = known_inbound_sectors or {}
    label = f"{tlv}<>{dest_u}@{out_date}..{in_date}"
    try:
        # Query without airlines= so LY, IZ, and 6H all return in one request without triggering GF airline-filter errors
        q = create_query(
            flights=[
                FlightQuery(date=out_date, from_airport=tlv, to_airport=dest_u, max_stops=0),
                FlightQuery(date=in_date, from_airport=dest_u, to_airport=tlv, max_stops=0),
            ],
            seat="economy",
            trip="round-trip",
            passengers=Passengers(adults=cfg.passengers_adults),
            currency=cfg.currency,
            language="en",
        )
        fetcher = _SocsFetchIntegration(timeout=cfg.request_timeout_sec)
        html = fetch_flights_html(q, fetch_integration=fetcher)
        secs, status_err = _parse_gf_oneway_html(html, q.url(), True)
        if status_err == "outside_330d_google_horizon":
            time.sleep(0.6)
            html = fetch_flights_html(q, fetch_integration=fetcher)
            secs, status_err = _parse_gf_oneway_html(html, q.url(), True)

        results: list[RawItinerary] = []
        for price_usd, _pnr, out_sec, query_url in secs:
            if len(out_sec.segments) != 1:
                continue
            seg = out_sec.segments[0]
            carrier_u = seg.carrier_code.upper()
            op_u = seg.operating_carrier.upper()
            matched_carrier = carrier_u if carrier_u in allowed_carriers else (op_u if op_u in allowed_carriers else "")
            if not matched_carrier:
                continue
            in_sec = known_in.get((dest_u, matched_carrier, in_date)) or _build_default_israeli_asia_return_sector(
                dest_u, matched_carrier, in_date, cfg
            )
            results.append(
                RawItinerary(
                    source_provider="google_flights_israeli_asia_rt",
                    price_usd=price_usd,
                    pnr_count=1,
                    ticket_structure="single_ticket",
                    outbound=out_sec,
                    inbound=in_sec,
                    booking_url=query_url,
                )
            )
        return label, results, status_err
    except Exception as exc:
        return label, [], str(exc)


def _select_israeli_asia_rt_pairs(
    cfg: SearchConfig,
    today: date,
    candidate_pairs: list[tuple[str, str, str]] | None = None,
) -> list[tuple[str, str, str]]:
    """Choose compact round-trip (dest, out_date, in_date) pairs within Google's 330d window."""
    in_window = lambda d_str: (date.fromisoformat(d_str) - today).days <= GOOGLE_FLIGHTS_MAX_ADVANCE_DAYS
    selected: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    covered_dests: set[str] = set()

    def _add(pair: tuple[str, str, str]) -> bool:
        if pair not in seen and in_window(pair[1]) and in_window(pair[2]):
            seen.add(pair)
            selected.append(pair)
            covered_dests.add(pair[0])
            return True
        return False

    if candidate_pairs:
        by_dest: dict[str, list[tuple[str, str, str]]] = {}
        for dest, od, id_ in candidate_pairs:
            by_dest.setdefault(dest.upper(), []).append((dest.upper(), od, id_))
        for dest, pairs in by_dest.items():
            # Cover distinct outbound dates first, capped at 8 operating pairs per active destination
            seen_out_dates: set[str] = set()
            dest_added = 0
            for p in pairs:
                if p[1] not in seen_out_dates and _add(p):
                    seen_out_dates.add(p[1])
                    dest_added += 1
                    if dest_added >= 8:
                        break
            if dest_added < 8:
                for p in pairs:
                    if _add(p):
                        dest_added += 1
                        if dest_added >= 8:
                            break

    out_dates: list[date] = []
    cur = cfg.outbound_start
    while cur <= cfg.outbound_end:
        out_dates.append(cur)
        cur += timedelta(days=1)

    in_dates: list[date] = []
    cur_in = cfg.inbound_start
    while cur_in <= cfg.inbound_end:
        in_dates.append(cur_in)
        cur_in += timedelta(days=1)

    # Probe primary airports not yet returned by Kiwi (e.g., HKG / BOM / DEL) so newly launched routes are spotted immediately
    probe_out = out_dates[min(1, len(out_dates) - 1)].isoformat()
    probe_in = in_dates[max(0, len(in_dates) - 2)].isoformat()
    for dest in cfg.israeli_asia_primary_gf_airports:
        dest_u = dest.upper()
        if dest_u in covered_dests:
            continue
        if dest_u == "BKK":
            # If Kiwi returned nothing for BKK, probe start/mid/end dates
            for od in (out_dates[0], out_dates[len(out_dates) // 2], out_dates[-1]):
                _add((dest_u, od.isoformat(), probe_in))
        else:
            _add((dest_u, probe_out, probe_in))

    return selected


def fetch_google_flights_israeli_asia(
    cfg: SearchConfig = DEFAULT_CONFIG,
    today: date | None = None,
    candidate_pairs: list[tuple[str, str, str]] | None = None,
    known_inbound_sectors: dict[tuple[str, str, str], FlightSector] | None = None,
) -> tuple[list[RawItinerary], dict[str, Any]]:
    """Query Google Flights for single-ticket nonstop round-trip Israeli-carrier TLV <-> BKK / HKG / India fares."""
    today = today or date.today()
    pairs = _select_israeli_asia_rt_pairs(cfg, today, candidate_pairs=candidate_pairs)
    all_rt: list[RawItinerary] = []
    notes: list[str] = []
    queried = 0
    consecutive_blocks = 0

    for idx, (dest, od, id_) in enumerate(pairs):
        if idx > 0:
            time.sleep(0.35)
        lbl, res, err = _query_gf_roundtrip_israeli_asia(
            dest,
            od,
            id_,
            cfg,
            known_inbound_sectors,
        )
        queried += 1
        all_rt.extend(res)
        if err and err not in ("outside_330d_google_horizon",):
            notes.append(f"{lbl}: {err}")
        if err in ("google_rate_limited", "google_consent_wall", "missing_ds1_script"):
            consecutive_blocks += 1
            if consecutive_blocks >= 2:
                notes.append("stopped_early_after_google_rate_limit")
                break
        else:
            consecutive_blocks = 0

    meta = {
        "provider": "google_flights_israeli_asia",
        "mode": "round_trip",
        "status": "ok" if all_rt else ("rate_limited" if consecutive_blocks >= 2 else "no_fares_published_yet"),
        "carriers": list(cfg.israeli_carriers),
        "destinations_checked": sorted({p[0] for p in pairs[:queried]}),
        "pairs_queried": queried,
        "roundtrip_itineraries": len(all_rt),
        "notes": notes[:5],
    }
    return all_rt, meta
