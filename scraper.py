import asyncio
import html
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx
from selectolax.lexbor import LexborHTMLParser as HTMLParser

# রুট পাথ ও কনফিগারেশন
ROOT_DIR = Path(__file__).resolve().parent

BASE_URL = "https://livetv.sx"
# ১ নম্বর স্ক্রিনশটের আসল ইউআরএল (ক্যাটেগরি ১ = Football)
FOOTBALL_UPCOMING_PATH = "/enx/allupcomingsports/1/football/"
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
    is_live_site: bool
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
    """ফুটবল পেজের সময় পার্স করে (যেমন: '14 December at 17:00' বা '17:00')"""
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

def calculate_match_status(start_dt: datetime, is_live_site: bool, early_minutes: int = 15) -> str:
    if is_live_site:
        return "LIVE"

    now_utc = datetime.now(timezone.utc)
    start_utc = start_dt.astimezone(timezone.utc)
    live_start = start_utc - timedelta(minutes=early_minutes)

    if now_utc < live_start:
        return "UPCOMING"
    return "LIVE"

def is_valid_persistent_stream(url: str) -> bool:
    if not url or ".m3u8" not in url:
        return False
    # ২ মিনিটের অকেজো লিঙ্ক বাদ দেওয়া
    if "wedd" in url and ("?t=" not in url or "ttl=120" in url):
        return False
    return True

def extract_all_m3u8(text: str, base_url: str = "") -> list[str]:
    found = []
    if not text:
        return found
    clean_text = html.unescape(text).replace(r"\/", "/")

    # _p2pPlayer কনফিগের azplay লিঙ্ক
    for m in re.finditer(r'stream\s*:\s*["\']((?:https?:)?//[^\s"\'<>]+\.m3u8(?:\?[^\s"\'<>]*)?)["\']', clean_text, re.IGNORECASE):
        raw_url = m.group(1).strip()
        full_url = "https:" + raw_url if raw_url.startswith("//") else raw_url
        if is_valid_persistent_stream(full_url) and full_url not in found:
            found.append(full_url)

    # azplay টোকেনযুক্ত লিঙ্ক
    for m in re.findall(r'((?:https?:)?//[a-zA-Z0-9_\-\.]*azplay[^\s"\'<>\\]*?\.m3u8(?:\?[^\s"\'<>\\]+)?)', clean_text):
        link = m.strip("\"' ")
        full_url = "https:" + link if link.startswith("//") else link
        if is_valid_persistent_stream(full_url) and full_url not in found:
            found.append(full_url)

    # অন্যান্য দীর্ঘস্থায়ী টোকেনযুক্ত লিঙ্ক (?cst=, ?sign=, ?st=)
    for m in re.findall(r'((?:https?:)?//[a-zA-Z0-9_\-\.]+(?::\d+)?/[^\s"\'<>\\]*?\.m3u8\?[^\s"\'<>\\]+)', clean_text):
        link = m.strip("\"' ")
        full_url = "https:" + link if link.startswith("//") else link
        if is_valid_persistent_stream(full_url) and full_url not in found:
            found.append(full_url)

    # সরাসরি akamaized বা slevel ব্রডকাস্ট
    for m in re.findall(r'(https?://[a-zA-Z0-9_\-\.]*(?:akamaized|slevel)[^\s"\'<>\\]*?\.m3u8(?:\?[^\s"\'<>\\]+)?)', clean_text):
        link = m.strip("\"' ")
        if is_valid_persistent_stream(link) and link not in found:
            found.append(link)

    return found

async def resolve_webplayer_deep(client: httpx.AsyncClient, player_url: str, base_site: str) -> list[str]:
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
            headers = {
                "User-Agent": STREAM_UA,
                "Referer": referer,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
            }
            resp = await client.get(current_url, headers=headers, follow_redirects=True, timeout=10.0)
            if resp.status_code != 200:
                continue

            found_m3u8 = extract_all_m3u8(resp.text, base_url=str(resp.url))
            if found_m3u8:
                streams.extend(found_m3u8)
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

    return list(dict.fromkeys(streams))

async def resolve_event_streams(client: httpx.AsyncClient, event_url: str, base_site: str) -> list[str]:
    async with HTTP_SEMAPHORE:
        all_stream_urls = []
        try:
            headers = {"User-Agent": STREAM_UA, "Referer": f"{base_site}/"}
            resp = await client.get(event_url, headers=headers, follow_redirects=True, timeout=12.0)
            if resp.status_code != 200:
                return all_stream_urls

            raw_html = resp.text
            player_links = []

            for m in re.finditer(r"show_webplayer\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]?([^,'\"\)]+)['\"]?\s*,\s*([^,'\"\)]+)\s*,\s*([^,'\"\)]+)\s*,\s*([^,'\"\)]+)\s*,\s*([^,'\"\)]+)", raw_html):
                t, c, eid, lid, ci, si = m.group(1).strip(), m.group(2).strip(), m.group(3).strip(), m.group(4).strip(), m.group(5).strip(), m.group(6).strip()
                target1 = f"{base_site}/export/webplayer.iframe.php?t={t}&c={c}&lang=en&eid={eid}&lid={lid}&ci={ci}&si={si}"
                target2 = f"{base_site}/webplayer2.php?t={t}&c={c}&lang=en&eid={eid}&lid={lid}&ci={ci}&si={si}"
                for tgt in [target1, target2]:
                    if tgt not in player_links:
                        player_links.append(tgt)

            for href in re.findall(r'["\']([^"\']*webplayer(?:\.iframe|\d)?\.php\?[^"\']+)["\']', raw_html):
                clean_link = "https:" + href if href.startswith("//") else urljoin(str(resp.url), href)
                if clean_link not in player_links:
                    player_links.append(clean_link)

            for emb_href in re.findall(r'["\'](//emb\.tvp\d+\.xyz/p2p/\?[^"\']+)["\']', raw_html):
                clean_emb = "https:" + emb_href
                if clean_emb not in player_links:
                    player_links.append(clean_emb)

            for pl_url in player_links:
                found = await resolve_webplayer_deep(client, pl_url, base_site)
                if found:
                    for u in found:
                        if u not in all_stream_urls:
                            all_stream_urls.append(u)

        except Exception as e:
            log.debug(f"Error resolving event {event_url}: {e}")

        return list(dict.fromkeys(all_stream_urls))

async def fetch_only_football_matches(client: httpx.AsyncClient) -> tuple[str, list[ScrapedMatch]]:
    """
    ১ নম্বর স্ক্রিনশটের আসল ফুটবল পেজ (/enx/allupcomingsports/1/) থেকে
    শুধুমাত্র খাঁটি ফুটবল ম্যাচগুলো নির্ভুলভাবে স্ক্র্যাপ করা।
    """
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

                seen_events = set()
                event_links = soup.css("a[href*='/eventinfo/']")

                for a in event_links:
                    href = a.attributes.get("href", "")
                    if not href or href in seen_events:
                        continue

                    title = cleanup_text(a.text())
                    if not title or len(title) < 3 or "more" in title.lower():
                        continue

                    # প্যারেন্ট সেল (td) বের করা (শুধু নিজের সেল চেক করা, পুরো পেজ নয়)
                    td_cell = a.parent
                    while td_cell and td_cell.tag != "td" and td_cell.tag != "body":
                        td_cell = td_cell.parent

                    cell_text = td_cell.text() if td_cell and td_cell.tag == "td" else ""

                    # ====================================================
                    # সাইডবার ফিল্টার: শুধুমাত্র নিজের সেলের স্পোর্টস আইকন চেক
                    # ====================================================
                    # সাইডবারের নন-ফুটবল খেলাগুলোর (হকি=২, বাস্কেটবল=৩, স্নুকার=১৩ ইত্যাদি) আইকন চেক
                    is_non_football = False
                    if td_cell:
                        for img in td_cell.css("img[src*='sports/']"):
                            src = img.attributes.get("src", "")
                            # sports/1 ছাড়া অন্য কোনো স্পোর্টস আইডি (যেমন sports/2, sports/3) থাকলে বাদ
                            if not re.search(r'sports/1\.(?:gif|png|jpg)', src):
                                is_non_football = True
                                break
                    if is_non_football:
                        continue

                    # স্নুকার বা ডার্টস এর মতো সরাসরি নন-ফুটবল শব্দ নিজস্ব সেলে থাকলে বাদ
                    if any(bad in cell_text.lower() for bad in ["snooker", "darts", "cba", "vhl", "billiards"]):
                        continue

                    seen_events.add(href)
                    full_event_url = urljoin(active_base, href)
                    is_live = bool(a.attributes.get("class") == "live" or "live" in a.attributes.get("class", "").lower() or "LIVE" in cell_text)

                    # ক্লাব লোগো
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
                        is_live_site=is_live,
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

        # লাইভ ম্যাচগুলোর জন্য মাল্টি-স্ট্রিম লিঙ্ক সংগ্রহ
        live_matches = [
            m for m in matches 
            if calculate_match_status(m.start_dt, m.is_live_site, early_minutes=15) == "LIVE"
        ]

        log.info(f"Resolving MULTI-STREAMS for {len(live_matches)} LIVE football matches...")
        tasks = [resolve_event_streams(client, m.event_url, active_base) for m in live_matches]
        resolved_results = await asyncio.gather(*tasks)

        streams_map = {m.event_url: res for m, res in zip(live_matches, resolved_results)}

        final_playlist = []
        for m in matches:
            start_bst = m.start_dt.astimezone(BST_TZ)
            start_time_str = start_bst.strftime("%b %d, %Y, %I:%M %p")
            end_time_str = (start_bst + timedelta(hours=3)).strftime("%b %d, %Y, %I:%M %p")

            stream_urls = streams_map.get(m.event_url, [])
            actual_status = calculate_match_status(m.start_dt, m.is_live_site, early_minutes=15)

            event_channels_json = []
            event_channels_m3u = []
            idx = 1
            for m3u8_url in stream_urls:
                # JSON ফাইলে প্রতিটি স্ট্রিম লিঙ্কের পেছনে |User-Agent=... থাকবে
                json_stream_url = f"{m3u8_url}|User-Agent={STREAM_UA}"

                event_channels_json.append({
                    "channel_name": f"Stream #{idx}",
                    "stream_type": "HLS",
                    "url": json_stream_url,
                    "raw_link": json_stream_url,
                    "headers": {
                        "User-Agent": STREAM_UA,
                        "Referer": f"{active_base}/"
                    }
                })

                # M3U ফাইলের জন্য ক্লিন লিঙ্ক
                event_channels_m3u.append({
                    "channel_name": f"Stream #{idx}",
                    "url": m3u8_url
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

        # ==========================================================
        # সর্টিং: LIVE ম্যাচ সবার শীর্ষে, তারপর সময় অনুযায়ী UPCOMING
        # ==========================================================
        priority = {"LIVE": 0, "UPCOMING": 1, "ENDED": 2}
        final_playlist.sort(key=lambda x: (priority.get(x["status"], 99), x["_timestamp"]))

        # ১. JSON ফাইল সেভ (প্রতিটি লিঙ্কের পেছনে |User-Agent=... থাকবে)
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

        # ২. M3U প্লেলিস্ট সেভ (LIVE ম্যাচ সবার উপরে থাকবে)
        m3u_lines = ["#EXTM3U"]
        stream_count = 0
        for ev in final_playlist:
            for ch in ev.get("_m3u_channels", []):
                tvg_logo = ev["logo"] or ""
                m3u_lines.append(f'#EXTINF:-1 tvg-logo="{tvg_logo}" group-title="Football", {ev["title"]} | {ch["channel_name"]}')
                m3u_lines.append(ch["url"])
                stream_count += 1

        M3U_OUTPUT.write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")

        log.info(f"Done! Successfully generated {len(final_playlist)} PURE FOOTBALL matches and {stream_count} active streams in {M3U_OUTPUT.name}.")

if __name__ == "__main__":
    asyncio.run(main())
