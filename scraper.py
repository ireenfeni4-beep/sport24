import asyncio
import html
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit, parse_qs
from zoneinfo import ZoneInfo

import httpx
from selectolax.lexbor import LexborHTMLParser as HTMLParser

# রুট পাথ ও কনফিগারেশন
ROOT_DIR = Path(__file__).resolve().parent

BASE_URL = "https://livetv.sx"
FOOTBALL_UPCOMING_PATH = "/enx/allupcomingsports/1/"
ALT_MIRRORS = [
    "https://livetv.sx",
    "https://livetv940.me",
    "https://livetv938.me",
    "https://livetv937.me",
    "https://livetv.ru"
]

TAG = "LIVETV"

JSON_OUTPUT = ROOT_DIR / "livetv.json"
M3U_OUTPUT = ROOT_DIR / "livetv.m3u"
CACHE_DIR = ROOT_DIR / "caches"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

STREAM_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

HTTP_SEMAPHORE = asyncio.Semaphore(6)
BST_TZ = ZoneInfo("Asia/Dhaka")
CET_TZ = ZoneInfo("Europe/Berlin")

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s")
log = logging.getLogger(TAG)

@dataclass
class ScrapedMatch:
    sport: str
    title: str
    event_url: str
    start_dt: datetime
    is_live_badge: bool
    team_a_name: str
    team_b_name: str
    team_a_logo: str | None = None
    team_b_logo: str | None = None
    logo: str | None = None

def cleanup_text(text: str) -> str:
    text = text.replace('\xa0', ' ')
    text = re.sub(r'\s+', ' ', text)
    return text.strip()

def create_slug(text: str) -> str:
    return re.sub(r"[\W_]+", "-", text.lower().strip()).strip("-")

def parse_teams(title: str) -> tuple[str, str]:
    delimiters = [" – ", " - ", " vs. ", " vs "]
    for d in delimiters:
        if d in title:
            parts = title.split(d, 1)
            if len(parts) == 2:
                return parts[0].strip(), parts[1].strip()
    return title.strip(), title.strip()

def parse_livetv_football_time(time_str: str) -> datetime:
    now_cet = datetime.now(CET_TZ)
    clean_str = cleanup_text(time_str)

    m_full = re.search(r'(\d{1,2})\s+([A-Za-z]+)(?:\s+at)?\s+(\d{1,2}):(\d{2})', clean_str, re.IGNORECASE)
    if m_full:
        day = int(m_full.group(1))
        month_str = m_full.group(2)[:3].lower()
        hour = int(m_full.group(3))
        minute = int(m_full.group(4))
        month_map = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                     "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
        month = month_map.get(month_str, now_cet.month)
        year = now_cet.year
        try:
            dt_cet = datetime(year, month, day, hour, minute, tzinfo=CET_TZ)
            return dt_cet.astimezone(timezone.utc)
        except Exception:
            pass

    m_time = re.search(r'(\d{1,2}):(\d{2})', clean_str)
    if m_time:
        hour = int(m_time.group(1))
        minute = int(m_time.group(2))
        try:
            dt_cet = now_cet.replace(hour=hour, minute=minute, second=0, microsecond=0)
            return dt_cet.astimezone(timezone.utc)
        except Exception:
            pass

    return datetime.now(timezone.utc)

def calculate_match_status(start_dt: datetime, is_live_badge: bool, early_minutes: int = 15) -> str:
    if is_live_badge:
        return "LIVE"

    now_utc = datetime.now(timezone.utc)
    start_utc = start_dt.astimezone(timezone.utc)
    live_start = start_utc - timedelta(minutes=early_minutes)
    live_end = start_utc + timedelta(hours=3, minutes=30)

    if now_utc < live_start and not is_live_badge:
        return "UPCOMING"

    if live_start <= now_utc <= live_end or is_live_badge:
        return "LIVE"

    return "ENDED"

def extract_exact_azplay(text: str) -> str | None:
    """স্ক্রিনশটের সূত্র অনুযায়ী azplay m3u8 এক্সট্রাক্ট করা"""
    if not text:
        return None
    clean_text = html.unescape(text).replace(r"\/", "/")

    # pl.init(...)
    m1 = re.search(r"pl\.init\(\s*['\"]((?:https?:)?//[^\s'\"<>]+\.m3u8(?:\?[^\s'\"<>]*)?)['\"]\s*\)", clean_text)
    if m1:
        raw_url = m1.group(1).strip()
        return "https:" + raw_url if raw_url.startswith("//") else raw_url

    # window._p2pPlayer
    m2 = re.search(r'["\']stream["\']\s*:\s*["\']((?:https?:)?//[^\s\'\"<>]+\.m3u8(?:\?[^\s\'\"<>]*)?)["\']', clean_text)
    if m2:
        raw_url = m2.group(1).strip()
        return "https:" + raw_url if raw_url.startswith("//") else raw_url

    # সরাসরি azplay প্যাটার্ন
    m3 = re.search(r'((?:https?:)?//[a-zA-Z0-9_\-\.]*azplay[^\s"\'<>\\]*?\.m3u8(?:\?[^\s"\'<>\\]+)?)', clean_text)
    if m3:
        raw_url = m3.group(1).strip()
        return "https:" + raw_url if raw_url.startswith("//") else raw_url

    # যেকোনো টোকেনযুক্ত m3u8
    m4 = re.search(r'((?:https?:)?//[a-zA-Z0-9_\-\.]+(?::\d+)?/[^\s"\'<>\\]*?\.m3u8\?[^\s"\'<>\\]+)', clean_text)
    if m4:
        raw_url = m4.group(1).strip()
        return "https:" + raw_url if raw_url.startswith("//") else raw_url

    return None

async def resolve_webplayer_deep(client: httpx.AsyncClient, player_url: str, base_site: str) -> list[dict]:
    """এমবেড পেজ ও আইফ্রেম সমাধান করা"""
    streams = []
    visited = set()
    queue = [(player_url, f"{base_site}/")]

    for _ in range(5):
        if not queue:
            break
        current_url, referer = queue.pop(0)
        if current_url in visited:
            continue
        visited.add(current_url)

        try:
            # যদি সরাসরি ইউটিউব লিংক থাকে
            if "youtube.com" in current_url or "youtu.be" in current_url:
                streams.append({
                    "url": current_url,
                    "referer": f"{base_site}/",
                    "origin": base_site,
                    "is_youtube": True
                })
                break

            headers = {
                "User-Agent": STREAM_UA,
                "Referer": referer,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            }
            resp = await client.get(current_url, headers=headers, follow_redirects=True, timeout=10.0)
            if resp.status_code != 200:
                continue

            # পেজের ভেতর ইউটিউব এম্বেড থাকলে নেওয়া
            yt_match = re.search(r'["\'](https?://(?:www\.)?youtube\.com/embed/([a-zA-Z0-9_-]+)[^"\']*)["\']', resp.text)
            if yt_match:
                yt_video_id = yt_match.group(2)
                yt_full_url = f"https://www.youtube.com/watch?v={yt_video_id}"
                streams.append({
                    "url": yt_full_url,
                    "referer": f"{base_site}/",
                    "origin": base_site,
                    "is_youtube": True
                })
                break

            found_url = extract_exact_azplay(resp.text)
            if found_url and ".m3u8" in found_url:
                emb_origin = f"{urlsplit(str(resp.url)).scheme}://{urlsplit(str(resp.url)).netloc}"
                streams.append({
                    "url": found_url,
                    "referer": f"{emb_origin}/",
                    "origin": emb_origin,
                    "is_youtube": False
                })
                break

            soup = HTMLParser(resp.content)
            for iframe in soup.css("iframe"):
                src = iframe.attributes.get("src", "")
                if src and not src.startswith("javascript:") and not src.startswith("about:"):
                    inner_url = "https:" + src if src.startswith("//") else urljoin(str(resp.url), src)
                    if inner_url not in visited:
                        queue.append((inner_url, str(resp.url)))

        except Exception:
            pass

    return streams

async def resolve_event_streams(client: httpx.AsyncClient, event_url: str, base_site: str) -> list[dict]:
    """একটি ম্যাচের সবকটি ব্রডকাস্টার লিঙ্ক (ইউটিউব ও m3u8 উভয়ই) সংগ্রহ করা"""
    async with HTTP_SEMAPHORE:
        all_streams = []
        seen_urls = set()
        try:
            headers = {"User-Agent": STREAM_UA, "Referer": f"{base_site}/"}
            resp = await client.get(event_url, headers=headers, follow_redirects=True, timeout=12.0)
            if resp.status_code != 200:
                return all_streams

            raw_html = resp.text
            player_links = []

            # ১. ইউটিউব ব্রডকাস্ট ডিটেকশন (t=youtube&c=...)
            for m in re.finditer(r"show_webplayer\(\s*['\"]youtube['\"]\s*,\s*['\"]([^'\"]+)['\"]", raw_html):
                video_id = m.group(1).strip()
                yt_url = f"https://www.youtube.com/watch?v={video_id}"
                if yt_url not in seen_urls:
                    seen_urls.add(yt_url)
                    all_streams.append({
                        "url": yt_url,
                        "referer": f"{base_site}/",
                        "origin": base_site,
                        "is_youtube": True
                    })

            # ২. show_webplayer(...) এর অন্যান্য সব প্রোভাইডার (tvope, ifr ইত্যাদি)
            for m in re.finditer(r"show_webplayer\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]?([^,'\"\)]+)['\"]?\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", raw_html):
                t, c, eid, lid, ci, si = m.group(1).strip(), m.group(2).strip(), m.group(3).strip(), m.group(4).strip(), m.group(5).strip(), m.group(6).strip()
                if t.lower() == "youtube":
                    continue
                target1 = f"{base_site}/export/webplayer.iframe.php?t={t}&c={c}&lang=en&eid={eid}&lid={lid}&ci={ci}&si={si}"
                target2 = f"{base_site}/webplayer2.php?t={t}&c={c}&lang=en&eid={eid}&lid={lid}&ci={ci}&si={si}"
                for tgt in [target1, target2]:
                    if tgt not in player_links:
                        player_links.append(tgt)

            # ৩. সাধারণ webplayer লিঙ্ক
            for href in re.findall(r'href=["\']([^"\']*webplayer(?:\.iframe|\d)?\.php\?[^"\']*(?:eid|lid|c)=[0-9a-zA-Z]+[^"\']*)["\']', raw_html):
                clean_link = "https:" + href if href.startswith("//") else urljoin(str(resp.url), href)
                if clean_link not in player_links:
                    player_links.append(clean_link)

            # ৪. এমবেড পেজ রেজোলিউশন
            for pl_url in player_links:
                found = await resolve_webplayer_deep(client, pl_url, base_site)
                for item in found:
                    if item["url"] not in seen_urls:
                        seen_urls.add(item["url"])
                        all_streams.append(item)

        except Exception as e:
            log.debug(f"Error resolving event {event_url}: {e}")

        return all_streams

def is_inside_sidebar(node) -> bool:
    p = node.parent
    while p and p.tag != "body":
        w = p.attributes.get("width", "")
        if w in ("30%", "180", "200") or p.attributes.get("id") in ("upcoming", "top_events"):
            return True
        p = p.parent
    return False

async def fetch_only_football_matches(client: httpx.AsyncClient) -> tuple[str, list[ScrapedMatch]]:
    matches = []
    clean_base = "https://livetv.sx"

    for mirror in ALT_MIRRORS:
        url = f"{mirror}{FOOTBALL_UPCOMING_PATH}"
        try:
            log.info(f"Connecting to LiveTV Football: {url}")
            resp = await client.get(url, headers={"User-Agent": STREAM_UA}, follow_redirects=True, timeout=15.0)
            if resp.status_code == 200 and "/eventinfo/" in resp.text:
                parts = urlsplit(str(resp.url))
                active_base = f"{parts.scheme}://{parts.netloc}"
                soup = HTMLParser(resp.content)

                seen_slugs = set()
                event_links = soup.css("a[href*='/eventinfo/']")

                for a in event_links:
                    href = re.sub(r'\s+', '', a.attributes.get("href", ""))
                    title = cleanup_text(a.text())

                    if not href or not title or len(title) < 3 or "more" in title.lower():
                        continue

                    if is_inside_sidebar(a):
                        continue

                    if any(bad in title.lower() for bad in ["snooker", "darts", "cba", "vhl", "hockey", "billiard"]):
                        continue

                    slug = create_slug(title)
                    if slug in seen_slugs:
                        continue

                    td_cell = a.parent
                    while td_cell and td_cell.tag != "td" and td_cell.tag != "body":
                        td_cell = td_cell.parent

                    cell_text = td_cell.text() if td_cell and td_cell.tag == "td" else ""

                    # লাইভ ব্যাজ যাচাই
                    has_live_indicator = bool(
                        "LIVE |||" in cell_text or
                        "live.gif" in cell_text or
                        re.search(r'\bLIVE\s*\|+', cell_text)
                    )

                    seen_slugs.add(slug)
                    full_event_url = urljoin(active_base, href)

                    team_a_logo, team_b_logo = None, None
                    if td_cell:
                        logos = []
                        for img in td_cell.css("img[src*='club/'], img[src*='team/']"):
                            src = img.attributes.get("src", "")
                            if src:
                                full_logo = "https:" + src if src.startswith("//") else urljoin(active_base, src)
                                if full_logo not in logos:
                                    logos.append(full_logo)
                        if len(logos) >= 2:
                            team_a_logo, team_b_logo = logos[0], logos[1]
                        elif len(logos) == 1:
                            team_a_logo = logos[0]

                    start_dt = parse_livetv_football_time(cell_text)
                    team_a, team_b = parse_teams(title)
                    main_logo = team_a_logo or team_b_logo

                    matches.append(ScrapedMatch(
                        sport="Football",
                        title=title,
                        event_url=full_event_url,
                        start_dt=start_dt,
                        is_live_badge=has_live_indicator,
                        team_a_name=team_a,
                        team_b_name=team_b,
                        team_a_logo=team_a_logo,
                        team_b_logo=team_b_logo,
                        logo=main_logo
                    ))

                log.info(f"Successfully loaded {len(matches)} PURE FOOTBALL matches from {active_base}")
                if matches:
                    return active_base, matches

        except Exception as e:
            log.warning(f"Failed to fetch from {mirror}: {e}")

    return clean_base, matches

async def main():
    log.info("Starting LiveTV.sx Football Playlist Generator...")
    async with httpx.AsyncClient(headers={"User-Agent": STREAM_UA}, follow_redirects=True) as client:
        active_base, matches = await fetch_only_football_matches(client)
        if not matches:
            log.warning("No football matches found from LiveTV.sx!")
            return

        # লাইভ ম্যাচগুলোর জন্য স্ট্রিম সংগ্রহ
        live_matches = [
            m for m in matches 
            if calculate_match_status(m.start_dt, m.is_live_badge, early_minutes=15) == "LIVE"
        ]

        log.info(f"Resolving MULTI-STREAMS for {len(live_matches)} ACTUALLY LIVE football matches...")
        tasks = [resolve_event_streams(client, m.event_url, active_base) for m in live_matches]
        resolved_results = await asyncio.gather(*tasks)

        streams_map = {m.event_url: res for m, res in zip(live_matches, resolved_results)}

        final_playlist = []
        for m in matches:
            start_bst = m.start_dt.astimezone(BST_TZ)
            start_time_str = start_bst.strftime("%b %d, %Y, %I:%M %p")
            end_time_str = (start_bst + timedelta(hours=3)).strftime("%b %d, %Y, %I:%M %p")

            stream_items = streams_map.get(m.event_url, [])
            actual_status = calculate_match_status(m.start_dt, m.is_live_badge, early_minutes=15)

            event_channels_json = []
            event_channels_m3u = []
            idx = 1
            for item in stream_items:
                stream_url = item["url"]
                is_yt = item.get("is_youtube", False)

                if is_yt:
                    # ইউটিউব লাইভ লিঙ্ক ফরম্যাটিং
                    channel_name = f"YouTube Live #{idx}"
                    stream_type = "YouTube"
                    raw_link = f"{stream_url}|User-Agent={STREAM_UA}"
                else:
                    # টোকেনযুক্ত HLS / azplay লিঙ্ক
                    channel_name = f"Stream #{idx}"
                    stream_type = "HLS"
                    emb_ref = item.get("referer", f"{active_base}/")
                    emb_orig = item.get("origin", active_base)
                    raw_link = f"{stream_url}|Referer={emb_ref}&Origin={emb_orig}&User-Agent={STREAM_UA}"

                event_channels_json.append({
                    "channel_name": channel_name,
                    "stream_type": stream_type,
                    "url": raw_link,
                    "raw_link": raw_link,
                    "headers": {
                        "User-Agent": STREAM_UA
                    }
                })

                event_channels_m3u.append({
                    "channel_name": channel_name,
                    "url": stream_url,
                    "raw_link": raw_link,
                    "referer": item.get("referer", f"{active_base}/"),
                    "origin": item.get("origin", active_base),
                    "is_youtube": is_yt
                })
                idx += 1

            teams_data = {
                "team_a": {"name": m.team_a_name, "logo": m.team_a_logo},
                "team_b": {"name": m.team_b_name, "logo": m.team_b_logo}
            }

            final_playlist.append({
                "title": m.title,
                "sport": "Football",
                "sub_category": "Football",
                "status": actual_status,
                "is_hot": (actual_status == "LIVE"),
                "slug": create_slug(m.title),
                "schedule": {
                    "timezone": "BST (UTC+6)",
                    "start_time_bst": start_time_str,
                    "end_time_bst": end_time_str,
                },
                "teams": teams_data,
                "logo": m.logo,
                "channels": event_channels_json,
                "_m3u_channels": event_channels_m3u,
                "_timestamp": m.start_dt.timestamp()
            })

        priority = {"LIVE": 0, "UPCOMING": 1, "ENDED": 2}
        final_playlist.sort(key=lambda x: (priority.get(x["status"], 99), x["_timestamp"]))

        # ১. JSON ফাইল সেভ
        json_save_data = []
        for item in final_playlist:
            clean_item = dict(item)
            clean_item.pop("_m3u_channels", None)
            clean_item.pop("_timestamp", None)
            json_save_data.append(clean_item)

        JSON_OUTPUT.write_text(
            json.dumps(
                {
                    "last_updated": datetime.now(BST_TZ).strftime("%b %d, %Y, %I:%M %p"),
                    "event_count": len(final_playlist),
                    "events": {"events": json_save_data}
                },
                indent=2,
                ensure_ascii=False
            ),
            encoding="utf-8"
        )

        # ২. M3U প্লেলিস্ট সেভ
        m3u_lines = ["#EXTM3U"]
        stream_count = 0
        for ev in final_playlist:
            for ch in ev.get("_m3u_channels", []):
                tvg_logo = ev["logo"] or ""
                m3u_lines.append(f'#EXTINF:-1 tvg-logo="{tvg_logo}" group-title="Football", {ev["title"]} | {ch["channel_name"]}')
                if not ch.get("is_youtube"):
                    m3u_lines.append(f'#EXTVLCOPT:http-referrer={ch["referer"]}')
                    m3u_lines.append(f'#EXTVLCOPT:http-origin={ch["origin"]}')
                    m3u_lines.append(f'#EXTVLCOPT:http-user-agent={STREAM_UA}')
                    m3u_lines.append(ch["raw_link"])
                else:
                    m3u_lines.append(ch["url"])
                stream_count += 1

        M3U_OUTPUT.write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")

        log.info(f"Done! Successfully generated {len(final_playlist)} PURE FOOTBALL matches and {stream_count} active playable streams in {M3U_OUTPUT.name}.")

if __name__ == "__main__":
    asyncio.run(main())
