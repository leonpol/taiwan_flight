"""Telegram Bot push notification & auto-chat-ID discovery module."""

from __future__ import annotations

import html
import json
import logging
import os
from pathlib import Path
from typing import Any

import requests

from airports import ISRAELI_CARRIERS
from config import DEFAULT_CONFIG, TELEGRAM_CREDENTIALS_FILE, SearchConfig
from providers.google_flights import build_google_flights_url, build_skyscanner_url

log = logging.getLogger("flight-agent.notifier")


def load_telegram_credentials(cred_file: Path = TELEGRAM_CREDENTIALS_FILE) -> tuple[str, str]:
    """Load (bot_token, chat_id) from env vars or local gitignored credentials file."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if token and chat_id:
        return token, chat_id

    if cred_file.exists():
        try:
            saved = json.loads(cred_file.read_text(encoding="utf-8"))
            token = token or str(saved.get("bot_token", "")).strip()
            chat_id = chat_id or str(saved.get("chat_id", "")).strip()
        except Exception as exc:
            log.warning("Could not read %s: %s", cred_file, exc)

    return token, chat_id


def save_telegram_credentials(
    bot_token: str,
    chat_id: str,
    cred_file: Path = TELEGRAM_CREDENTIALS_FILE,
) -> None:
    payload = json.dumps({"bot_token": bot_token.strip(), "chat_id": str(chat_id).strip()}, indent=2)
    cred_file.write_text(payload, encoding="utf-8")
    os.chmod(cred_file, 0o600)


def discover_chat_id(bot_token: str, timeout: int = 15) -> tuple[str | None, str]:
    """Discover the user's numeric chat_id via getUpdates after they send /start to their bot."""
    url = f"https://api.telegram.org/bot{bot_token.strip()}/getUpdates"
    resp = requests.get(url, timeout=timeout)
    data = resp.json()
    if not data.get("ok"):
        return None, f"Telegram API error: {data.get('description', 'invalid token')}"

    results = data.get("result") or []
    for upd in reversed(results):
        msg = upd.get("message") or upd.get("edited_message") or upd.get("my_chat_member") or {}
        chat = msg.get("chat") or {}
        if chat.get("id") is not None:
            username = chat.get("username") or chat.get("first_name") or "Telegram user"
            return str(chat["id"]), f"Matched chat with {username} (chat_id={chat['id']})"

    return None, "No messages found yet — open your bot in Telegram and tap Start (or send 'hi'), then retry."


def classify_alert_reasons(snapshot: dict[str, Any], cfg: SearchConfig = DEFAULT_CONFIG) -> list[str]:
    """Determine whether this run triggered high-priority deal alerts."""
    reasons: list[str] = []
    summary = snapshot.get("summary") or {}
    min_strict = summary.get("min_strict_price_usd")
    if min_strict is None:
        return reasons

    if min_strict <= cfg.alert_target_usd:
        reasons.append(f"Target price hit (${min_strict} ≤ ${cfg.alert_target_usd})")

    trend = snapshot.get("daily_trend") or []
    prior_mins = [
        int(pt["min_strict_price_usd"])
        for pt in trend[:-1]
        if pt.get("min_strict_price_usd") is not None
    ]
    if prior_mins:
        historical_low = min(prior_mins)
        if min_strict < historical_low:
            reasons.append(f"New all-time low (${min_strict}, down ${historical_low - min_strict} vs prior low ${historical_low})")

    strict_matches = snapshot.get("strict_matches") or []
    biggest_drop = min(
        (int(m["price_delta_usd"]) for m in strict_matches if m.get("price_delta_usd") is not None),
        default=0,
    )
    if biggest_drop <= -cfg.alert_min_drop_usd:
        reasons.append(f"Fare dropped ${-biggest_drop} since previous check")

    return reasons


# Telegram Bot API rejects a single sendMessage with ENTITIES_TOO_LONG when
# the combined text + link entity URLs exceed ~10KB (Kiwi booking tokens are ~1.5KB each).
TELEGRAM_MAX_HTML_CHARS = 7500


def _format_eva_direct_lines(
    eva_direct: list[dict[str, Any]],
    cfg: SearchConfig,
    *,
    include_booking_links: bool = True,
) -> list[str]:
    lines: list[str] = []
    for idx, it in enumerate(eva_direct[:3], 1):
        out_seg = it["outbound"]["segments"][0]
        in_seg = it["inbound"]["segments"][0]
        out_flt = f"{out_seg.get('carrier_code', '')}{out_seg.get('flight_number', '')}"
        in_flt = f"{in_seg.get('carrier_code', '')}{in_seg.get('flight_number', '')}"
        out_chain = f"{out_seg['origin_code']}→{out_seg['dest_code']}"
        in_chain = f"{in_seg['origin_code']}→{in_seg['dest_code']}"
        delta = it.get("price_delta_usd")
        delta_txt = f" ({'+' if delta > 0 else ''}${delta})" if delta else ""

        gf_url = it.get("google_flights_url") or build_google_flights_url(
            out_date=it["outbound_date"],
            in_date=it["inbound_date"],
            out_dest=out_seg["dest_code"],
            in_orig=in_seg["origin_code"],
            origin=out_seg["origin_code"],
            return_dest=in_seg["dest_code"],
            max_stops=0,
            airlines=[cfg.eva_carrier_code],
        )
        link_parts: list[str] = []
        burl = it.get("booking_url") or ""
        if include_booking_links and burl and not burl.startswith("https://www.google.com/travel/flights"):
            link_parts.append(f'<a href="{html.escape(burl, quote=True)}">Book</a>')
        if gf_url:
            link_parts.append(f'<a href="{html.escape(gf_url, quote=True)}">Google Flights</a>')
        links_str = " · ".join(link_parts)

        lines.append(
            f"<b>{idx}. ${it['price_usd']}{html.escape(delta_txt)}</b> · {html.escape(it['outbound_date'])} → {html.escape(it['inbound_date'])}\n"
            f"  <code>{html.escape(out_chain)}</code> ({html.escape(out_flt)}) / "
            f"<code>{html.escape(in_chain)}</code> ({html.escape(in_flt)})"
            + (f" — {links_str}" if links_str else "")
        )
    return lines


def format_eva_direct_telegram_message(
    snapshot: dict[str, Any],
    cfg: SearchConfig = DEFAULT_CONFIG,
    *,
    include_booking_links: bool = True,
) -> str:
    """Build a standalone HTML Telegram message for direct EVA Air Europe <-> TPE fares."""
    s = snapshot.get("summary") or {}
    eva_direct = snapshot.get("eva_europe_direct") or []
    min_eva_eu = s.get("min_eva_europe_direct_price_usd")
    eva_count = s.get("eva_europe_direct_count", len(eva_direct))
    lines = [
        f"✈️ <b>EVA Air Direct (Europe ↔ TPE) — {html.escape(snapshot.get('run_date', ''))}</b>",
        f"\n<b>Summary:</b> {eva_count} nonstop options (Best: <b>${min_eva_eu if min_eva_eu else '—'}</b>)",
        "",
    ]
    lines.extend(_format_eva_direct_lines(eva_direct, cfg, include_booking_links=include_booking_links))
    return "\n".join(lines)


def _pick_top_israeli_asia(items: list[dict[str, Any]], limit: int = 3) -> list[dict[str, Any]]:
    """Pick top fares while ensuring distinct carrier/destination combos surface alongside cheapest overall."""
    if len(items) <= limit:
        return items
    picked: list[dict[str, Any]] = []
    picked_ids: set[int] = set()
    seen_buckets: set[tuple[str, str]] = set()
    for idx, it in enumerate(items):
        seg = it["outbound"]["segments"][0]
        bucket = (str(seg.get("carrier_code", "")).upper(), str(seg.get("dest_code", "")).upper())
        if bucket not in seen_buckets:
            seen_buckets.add(bucket)
            picked.append(it)
            picked_ids.add(idx)
            if len(picked) >= limit:
                return picked
    for idx, it in enumerate(items):
        if idx not in picked_ids:
            picked.append(it)
            if len(picked) >= limit:
                break
    return picked


def _format_israeli_asia_lines(
    israeli_flights: list[dict[str, Any]],
    cfg: SearchConfig,
    *,
    include_booking_links: bool = True,
) -> list[str]:
    lines: list[str] = []
    for idx, it in enumerate(_pick_top_israeli_asia(israeli_flights, limit=3), 1):
        out_seg = it["outbound"]["segments"][0]
        in_seg = it["inbound"]["segments"][0]
        out_c = str(out_seg.get("carrier_code", "")).upper()
        in_c = str(in_seg.get("carrier_code", "")).upper()
        carrier_label = ISRAELI_CARRIERS.get(out_c, out_c)
        out_flt = f"{out_c}{out_seg.get('flight_number', '')}"
        in_flt = f"{in_c}{in_seg.get('flight_number', '')}"
        out_chain = f"{out_seg['origin_code']}→{out_seg['dest_code']}"
        in_chain = f"{in_seg['origin_code']}→{in_seg['dest_code']}"
        delta = it.get("price_delta_usd")
        delta_txt = f" ({'+' if delta > 0 else ''}${delta})" if delta else ""

        gf_url = it.get("google_flights_url") or build_google_flights_url(
            out_date=it["outbound_date"],
            in_date=it["inbound_date"],
            out_dest=out_seg["dest_code"],
            in_orig=in_seg["origin_code"],
            origin=out_seg["origin_code"],
            return_dest=in_seg["dest_code"],
            max_stops=0,
            airlines=sorted({c for c in (out_c, in_c) if c}) or None,
        )
        sky_url = it.get("skyscanner_url") or build_skyscanner_url(
            out_date=it["outbound_date"],
            in_date=it["inbound_date"],
            dest=out_seg["dest_code"],
            origin=out_seg["origin_code"],
            direct_only=True,
        )
        link_parts: list[str] = []
        burl = it.get("booking_url") or ""
        if include_booking_links and burl and not burl.startswith("https://www.google.com/travel/flights"):
            link_parts.append(f'<a href="{html.escape(burl, quote=True)}">Kiwi</a>')
        if gf_url:
            link_parts.append(f'<a href="{html.escape(gf_url, quote=True)}">Google Flights</a>')
        if sky_url:
            link_parts.append(f'<a href="{html.escape(sky_url, quote=True)}">Skyscanner</a>')
        links_str = " · ".join(link_parts)

        lines.append(
            f"<b>{idx}. ${it['price_usd']}{html.escape(delta_txt)}</b> ({html.escape(carrier_label)}) · {html.escape(it['outbound_date'])} → {html.escape(it['inbound_date'])}\n"
            f"  <code>{html.escape(out_chain)}</code> ({html.escape(out_flt)}) / "
            f"<code>{html.escape(in_chain)}</code> ({html.escape(in_flt)})"
            + (f" — {links_str}" if links_str else "")
        )
    return lines


def format_israeli_asia_telegram_message(
    snapshot: dict[str, Any],
    cfg: SearchConfig = DEFAULT_CONFIG,
    *,
    include_booking_links: bool = True,
) -> str:
    """Build a standalone HTML Telegram message for Israeli carriers TLV <-> BKK / HKG / India."""
    s = snapshot.get("summary") or {}
    il_flights = snapshot.get("israeli_asia_flights") or []
    min_il = s.get("min_israeli_asia_price_usd")
    il_count = s.get("israeli_asia_count", len(il_flights))
    dests_found = sorted({it["outbound"]["segments"][0]["dest_code"] for it in il_flights})
    dest_note = f"Active: {', '.join(dests_found)}" if dests_found else "No fares published yet"
    lines = [
        f"🇮🇱 <b>Israeli Carriers: TLV ↔ BKK / HKG / India — {html.escape(snapshot.get('run_date', ''))}</b>",
        f"\n<b>Summary:</b> {il_count} nonstop options (Best: <b>${min_il if min_il else '—'}</b>) · {html.escape(dest_note)}",
        "<i>Carriers checked: El Al (LY), Arkia (IZ), Israir (6H) via Google Flights &amp; Kiwi</i>",
        "",
    ]
    lines.extend(_format_israeli_asia_lines(il_flights, cfg, include_booking_links=include_booking_links))
    lines.append(
        '\n<i>Direct check: <a href="https://www.elal.com/eng/israel">El Al</a> · '
        '<a href="https://www.ista.co.il/flights/">ISTA</a> · '
        '<a href="https://www.arkia.co.il/en/">Arkia</a> · '
        '<a href="https://www.israirairlines.com/">Israir</a></i>'
    )
    return "\n".join(lines)


def format_telegram_message(
    snapshot: dict[str, Any],
    alert_reasons: list[str],
    cfg: SearchConfig = DEFAULT_CONFIG,
    is_test: bool = False,
    *,
    include_eva_direct: bool = True,
    include_israeli_asia: bool = True,
    include_booking_links: bool = True,
) -> str:
    """Build a crisp HTML-formatted Telegram message with direct booking links."""
    s = snapshot.get("summary") or {}
    strict = snapshot.get("strict_matches") or []

    if is_test:
        header = "✅ <b>TLV ↔ Taiwan Flight Agent Connected!</b>"
    elif alert_reasons:
        header = "🔥 <b>TLV ↔ Taiwan Flight Deal Alert!</b>"
    else:
        header = f"✈️ <b>TLV ↔ Taiwan Daily Fare Check ({html.escape(snapshot.get('run_date', ''))})</b>"

    lines = [header]
    if alert_reasons:
        for r in alert_reasons:
            lines.append(f"• <b>{html.escape(r)}</b>")

    min_strict = s.get("min_strict_price_usd")
    min_ideal = s.get("min_ideal_price_usd")
    min_eva_eu = s.get("min_eva_europe_direct_price_usd")
    min_il_asia = s.get("min_israeli_asia_price_usd")
    eva_summary = f" | EVA EU→TPE: <b>${min_eva_eu}</b>" if min_eva_eu else ""
    il_summary = f" | IL→Asia: <b>${min_il_asia}</b>" if min_il_asia else ""
    lines.append(
        f"\n<b>Summary:</b> {s.get('strict_total_count', 0)} strict matches "
        f"(Best: <b>${min_strict if min_strict else '—'}</b> | Ideal 2–4h: <b>${min_ideal if min_ideal else '—'}</b>{eva_summary}{il_summary})"
    )

    for idx, it in enumerate(strict[:3], 1):
        out_chain = "→".join(
            [it["outbound"]["segments"][0]["origin_code"]]
            + [sg["dest_code"] for sg in it["outbound"]["segments"]]
        )
        in_chain = "→".join(
            [it["inbound"]["segments"][0]["origin_code"]]
            + [sg["dest_code"] for sg in it["inbound"]["segments"]]
        )
        out_lv = ", ".join(f"{lv['arrival_airport']} {lv['duration_hours']:.1f}h" for lv in it.get("outbound_layovers", []))
        in_lv = ", ".join(f"{lv['arrival_airport']} {lv['duration_hours']:.1f}h" for lv in it.get("inbound_layovers", []))
        delta = it.get("price_delta_usd")
        delta_txt = f" ({'+' if delta > 0 else ''}${delta})" if delta else ""

        gf_url = it.get("google_flights_url") or build_google_flights_url(
            out_date=it["outbound_date"],
            in_date=it["inbound_date"],
            out_dest=it["taiwan_arrival_airport"],
            in_orig=it["taiwan_departure_airport"],
            origin=it["outbound"]["segments"][0]["origin_code"],
            return_dest=it["inbound"]["segments"][-1]["dest_code"],
        )
        link_parts: list[str] = []
        if include_booking_links and it.get("booking_url"):
            link_parts.append(f'<a href="{html.escape(it["booking_url"], quote=True)}">Book</a>')
        if gf_url:
            link_parts.append(f'<a href="{html.escape(gf_url, quote=True)}">Google Flights</a>')
        links_str = " · ".join(link_parts)

        badges_str = html.escape(", ".join(it.get("badges", [])[:2]))
        lines.append(
            f"\n<b>{idx}. ${it['price_usd']}{html.escape(delta_txt)}</b> · {html.escape(it['outbound_date'])} → {html.escape(it['inbound_date'])}\n"
            f"  Out: <code>{html.escape(out_chain)}</code> ({html.escape(out_lv or 'direct')})\n"
            f"  Ret: <code>{html.escape(in_chain)}</code> ({html.escape(in_lv or 'direct')})\n"
            f"  <i>{badges_str}</i>" + (f" — {links_str}" if links_str else "")
        )

    eva_direct = snapshot.get("eva_europe_direct") or []
    if include_eva_direct and eva_direct:
        lines.append("\n<b>EVA Air Direct (Europe ↔ TPE):</b>")
        lines.extend(_format_eva_direct_lines(eva_direct, cfg, include_booking_links=include_booking_links))

    il_asia = snapshot.get("israeli_asia_flights") or []
    if include_israeli_asia and il_asia:
        lines.append("\n<b>Israeli Carriers (TLV ↔ BKK / HKG / India):</b>")
        lines.extend(_format_israeli_asia_lines(il_asia, cfg, include_booking_links=include_booking_links))

    gf_horizon = ((snapshot.get("providers") or {}).get("google_flights") or {}).get("google_flights_return_unlocks_on")
    if gf_horizon:
        lines.append(f"\n<i>Daily schedule: 06:15 Asia/Jerusalem · GF 330d window opens {html.escape(gf_horizon)}</i>")

    return "\n".join(lines)


def _post_telegram_html(token: str, chat_id: str, text: str, fallback_text: str) -> tuple[bool, str | None]:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload_text = text if len(text) <= TELEGRAM_MAX_HTML_CHARS else fallback_text
    resp = requests.post(
        url,
        json={
            "chat_id": chat_id,
            "text": payload_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=15,
    )
    body = resp.json()
    if body.get("ok"):
        return True, None
    err_desc = str(body.get("description", "unknown Telegram error"))
    if "ENTITIES_TOO_LONG" in err_desc and payload_text != fallback_text:
        resp2 = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": fallback_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        body2 = resp2.json()
        if body2.get("ok"):
            return True, None
        err_desc = str(body2.get("description", err_desc))
    return False, err_desc


def send_telegram_notification(
    snapshot: dict[str, Any],
    cfg: SearchConfig = DEFAULT_CONFIG,
    *,
    force: bool = False,
    is_test: bool = False,
    cred_file: Path = TELEGRAM_CREDENTIALS_FILE,
) -> dict[str, Any]:
    """Send Telegram notification if configured and triggered (or forced)."""
    token, chat_id = load_telegram_credentials(cred_file)
    if not token:
        return {"sent": False, "reason": "telegram_not_configured"}

    if not chat_id:
        discovered_id, msg = discover_chat_id(token)
        if not discovered_id:
            return {"sent": False, "reason": msg}
        chat_id = discovered_id
        save_telegram_credentials(token, chat_id, cred_file)

    reasons = classify_alert_reasons(snapshot, cfg)
    should_send = force or is_test or bool(reasons) or cfg.telegram_daily_digest
    if not should_send:
        return {"sent": False, "reason": "no_deal_trigger_today"}

    combined = format_telegram_message(snapshot, reasons, cfg, is_test=is_test)
    eva_direct = snapshot.get("eva_europe_direct") or []
    il_asia = snapshot.get("israeli_asia_flights") or []

    # Split into per-track messages when long Kiwi booking tokens push combined HTML over Telegram's entity budget
    messages_to_send: list[tuple[str, str]] = []
    if (eva_direct or il_asia) and len(combined) > TELEGRAM_MAX_HTML_CHARS:
        messages_to_send.append(
            (
                format_telegram_message(
                    snapshot,
                    reasons,
                    cfg,
                    is_test=is_test,
                    include_eva_direct=False,
                    include_israeli_asia=False,
                ),
                format_telegram_message(
                    snapshot,
                    reasons,
                    cfg,
                    is_test=is_test,
                    include_eva_direct=False,
                    include_israeli_asia=False,
                    include_booking_links=False,
                ),
            )
        )
        if eva_direct:
            messages_to_send.append(
                (
                    format_eva_direct_telegram_message(snapshot, cfg, include_booking_links=True),
                    format_eva_direct_telegram_message(snapshot, cfg, include_booking_links=False),
                )
            )
        if il_asia:
            messages_to_send.append(
                (
                    format_israeli_asia_telegram_message(snapshot, cfg, include_booking_links=True),
                    format_israeli_asia_telegram_message(snapshot, cfg, include_booking_links=False),
                )
            )
    else:
        messages_to_send.append(
            (
                combined,
                format_telegram_message(snapshot, reasons, cfg, is_test=is_test, include_booking_links=False),
            )
        )

    sent_count = 0
    for primary_text, fallback_text in messages_to_send:
        ok, err_desc = _post_telegram_html(token, chat_id, primary_text, fallback_text)
        if not ok:
            log.error("Telegram sendMessage failed: %s", err_desc)
            return {"sent": sent_count > 0, "messages_sent": sent_count, "reason": err_desc}
        sent_count += 1

    log.info(
        "Telegram notification sent to chat_id=%s (messages=%d, deal_alerts=%d)",
        chat_id,
        sent_count,
        len(reasons),
    )
    return {"sent": True, "messages_sent": sent_count, "chat_id": chat_id, "alert_reasons": reasons}
