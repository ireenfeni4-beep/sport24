import asyncio
import base64
import html
import json
import logging
import re
import time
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
MAIN_UPCOMING_PATH = "/enx/allupcoming/"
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

def parse_livetv_time(time_str: str) -> datetime:
    now_cet = datetime.now(CET_TZ)
    clean_str = cleanup_text(time_str)

    m_time = re.search(r'(\d{1,2}):(\d{2})', clean_str)
    if m_time:
        hour = int(m_time.group(1))
        minute = int(m_time.group(2))

        m_date = re.search(r'(\d{1,2})\s+([A-Za-z]+)', clean_str)
        if m_date:
            day = int(m_date.group(1))
            month_str = m_date.group(2)[:3].lower()
            month_map = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                         "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
            month = month_map.get(month_str, now_cet.month)
            year = now_cet.year
            try:
                dt_cet = datetime(year, month, day, hour, minute, tzinfo=CET_TZ)
                return dt_cet.astimezone(timezone.utc)
            except Exception:
                pass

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

async def fetch_wedd_tokenized_stream(client: httpx.AsyncClient, raw_stream_url: str, page_html: str, referer_url: str) -> str:
    """
    edge.wedd48c.top এর জন্য api/playlist-token কল করে ?t=...&_=... সহ পূর্ণাঙ্গ লিংক তৈরি করা
    """
    try:
        # লিঙ্ক থেকে slug বের করা (যেমন: /premium1/index.m3u8 -> premium1)
        slug_match = re.search(r'/([^/?#]+)/index\.m3u8', raw_stream_url)
        if not slug_match:
            return raw_stream_url

        slug = slug_match.group(1)
        base_host = f"{urlsplit(raw_stream_url).scheme}://{urlsplit(raw_stream_url).netloc}"

        # পেজ থেকে tk বা টোকেন প্যারামিটার খোঁজা
        tk_match = re.search(r'["\']?tk["\']?\s*[:=]\s*["\']([^"\']+)["\']', page_html)
        if not tk_match:
            tk_match = re.search(r'playlist-token\?[^"\']*tk=([^"\'&\s]+)', page_html)

        if tk_match:
            tk = tk_match.group(1)
            token_api_url = f"{base_host}/api/playlist-token?slug={slug}&tk={tk}"
            
            headers = {
                "User-Agent": STREAM_UA,
                "Referer": referer_url,
                "Origin": "https://dembed.st",
                "Accept": "application/json, text/plain, */*"
            }
            resp = await client.get(token_api_url, headers=headers, timeout=6.0)
            if resp.status_code == 200:
                data = resp.json()
                # এপিআই রেসপন্স থেকে টোকেন নেওয়া
                token_val = data.get("token") or data.get("t") or data.get("raw")
                if token_val:
                    ts = int(time.time() * 1000)
                    return f"{raw_stream_url}?t={token_val}&_={ts}"
    except Exception as e:
        log.debug(f"Wedd token fetch error: {e}")

    return raw_stream_url

def extract_all_m3u8(text: str, base_url: str = "") -> list[str]:
    """সব ধরনের টোকেনসহ m3u8 লিংক এক্সট্রাক্ট করে"""
    found = []
    if not text:
        return found
    clean_text = html.unescape(text).replace(r"\/", "/")

    # ১. azplay / টোকেনযুক্ত সরাসরি m3u8 লিংক
    for m in re.finditer(r'stream\s*:\s*["\']((?:https?:)?//[^\s"\'<>]+\.m3u8(?:\?[^\s"\'<>]*)?)["\']', clean_text, re.IGNORECASE):
        raw_url = m.group(1).strip()
        full_url = "https:" + raw_url if raw_url.startswith("//") else raw_url
        if full_url not in found:
            found.append(full_url)

    # ২. সরাসরি টোকেনযুক্ত লিংক (?cst= বা ?st= বা ?sign= সহ)
    for m in re.findall(r'((?:https?:)?//[a-zA-Z0-9_\-\.]+(?::\d+)?/[^\s"\'<>\\]*?\.m3u8(?:\?[^\s"\'<>\\]+)?)', clean_text):
        link = m.strip("\"' ")
        full_url = "https:" + link if link.startswith("//") else link
        if full_url not in found:
            found.append(full_url)

    # ৩. সোর্স কনফিগ
    for m in re.findall(r'(?:file|source|src|url)\s*[:=]\s*["\']((?:https?:)?//[^"\']+\.m3u8(?:\?[^"\']*)?)["\']', clean_text, re.IGNORECASE):
        link = m.strip("\"' ")
        full_url = "https:" + link if link.startswith("//") else link
        if full_url not in found:
            found.append(full_url)

    # ৪. টোকেন ছাড়া wedd লিঙ্ক থাকলে সাময়িকভাবে রাখা (পরবর্তীতে টোকেন যোগ হবে)
    for m in re.findall(r'((?:https?:)?//[a-zA-Z0-9_\-\.]*wedd[^\s"\'<>\\]*?\.m3u8)', clean_text):
        link = m.strip("\"' ")
        full_url = "https:" + link if link.startswith("//") else link
        if full_url not in found:
            found.append(full_url)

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

            raw_html = resp.text
            found_m3u8 = extract_all_m3u8(raw_html, base_url=str(resp.url))

            if found_m3u8:
                for link in found_m3u8:
                    # যদি wedd লিঙ্ক হয় তবে সেটির আসল টোকেন সংগ্রহ করা
                    if "wedd" in link and "?" not in link:
                        tokenized_link = await fetch_wedd_tokenized_stream(client, link, raw_html, str(resp.url))
                        streams.append(tokenized_link)
                    else:
                        streams.append(link)
                break

            # নেস্টেড আইফ্রেম খোঁজা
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

            # ১. show_webplayer(...) এর দৃশ্যমান ও হিডেন সব ব্রাউজার লিংক
            for m in re.finditer(r"show_webplayer\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]?([^,'\"\)]+)['\"]?\s*,\s*([^,'\"\)]+)\s*,\s*([^,'\"\)]+)\s*,\s*([^,'\"\)]+)\s*,\s*([^,'\"\)]+)", raw_html):
                t, c, eid, lid, ci, si = m.group(1).strip(), m.group(2).strip(), m.group(3).strip(), m.group(4).strip(), m.group(5).strip(), m.group(6).strip()
                target1 = f"{base_site}/export/webplayer.iframe.php?t={t}&c={c}&lang=en&eid={eid}&lid={lid}&ci={ci}&si={si}"
                target2 = f"{base_site}/webplayer2.php?t={t}&c={c}&lang=en&eid={eid}&lid={lid}&ci={ci}&si={si}"
                for tgt in [target1, target2]:
                    if tgt not in player_links:
                        player_links.append(tgt)

            # ২. HTML এর সব webplayer লিঙ্ক
            for href in re.findall(r'["\']([^"\']*webplayer(?:\.iframe|\d)?\.php\?[^"\']+)["\']', raw_html):
                clean_link = "https:" + href if href.startswith("//") else urljoin(str(resp.url), href)
                if clean_link not in player_links:
                    player_links.append(clean_link)

            # ৩. emb.tvp আইফ্রেম
            for emb_href in re.findall(r'["\'](//emb\.tvp\d+\.xyz/p2p/\?[^"\']+)["\']', raw_html):
                clean_emb = "https:" + emb_href
                if clean_emb not in player_links:
                    player_links.append(clean_emb)

            # সবকটি ব্রাউজার লিংক থেকে টোকেনসহ লিঙ্ক এক্সট্রাক্ট করা
            for pl_url in player_links:
                found = await resolve_webplayer_deep(client, pl_url, base_site)
                if found:
                    for u in found:
                        if u not in all_stream_urls:
                            all_stream_urls.append(u)

        except Exception as e:
            log.debug(f"Error resolving event {event_url}: {e}")

        return list(dict.fromkeys(all_stream_urls))

async def fetch_livetv_events(client: httpx.AsyncClient) -> tuple[str, list[ScrapedMatch]]:
    matches = []
    clean_base = "https://livetv.sx"
    url = f"{clean_base}{MAIN_UPCOMING_PATH}"
    
    try:
        log.info(f"Connecting to LiveTV: {url}")
        resp = await client.get(url, headers={"User-Agent": STREAM_UA}, follow_redirects=True, timeout=15.0)
        if resp.status_code == 200 and "/eventinfo/" in resp.text:
            parts = urlsplit(str(resp.url))
            active_base = f"{parts.scheme}://{parts.netloc}"
            soup = HTMLParser(resp.content)

            event_links = soup.css("a[href*='/eventinfo/']")
            seen_events = set()

            for a in event_links:
                href = a.attributes.get("href", "")
                if not href or href in seen_events:
                    continue

                full_event_url = urljoin(active_base, href)
                title = cleanup_text(a.text())

                if not title or len(title) < 3 or "more" in title.lower():
                    continue

                seen_events.add(href)

                row = a.parent
                while row and row.tag not in ("tr", "table", "div"):
                    row = row.parent

                row_text = row.text() if row else ""
                is_live = bool(a.attributes.get("class") == "live" or "live" in a.attributes.get("class", "").lower() or "LIVE" in row_text)

                sport = "Football"
                if row:
                    sport_img = row.css_first("img[src*='sports/']")
                    if sport_img:
                        sport_id = re.search(r'sports/(\d+)', sport_img.attributes.get("src", ""))
                        sport_map = {"1": "Football", "2": "Ice Hockey", "3": "Basketball", "4": "Tennis", "5": "Volleyball", "6": "Handball"}
                        if sport_id:
                            sport = sport_map.get(sport_id.group(1), "Sports")

                start_dt = parse_livetv_time(row_text)
                team_a, team_b = parse_teams(title)

                matches.append(ScrapedMatch(
                    sport=sport,
                    title=title,
                    event_url=full_event_url,
                    start_dt=start_dt,
                    is_live_site=is_live,
                    team_a_name=team_a,
                    team_b_name=team_b
                ))

            log.info(f"Successfully loaded {len(matches)} matches from {active_base}")
            return active_base, matches

    except Exception as e:
        log.error(f"Failed to fetch LiveTV: {e}")

    return clean_base, matches

async def main():
    log.info("Starting LiveTV.sx Playlist Generator...")
    async with httpx.AsyncClient(headers={"User-Agent": STREAM_UA}, follow_redirects=True) as client:
        active_base, matches = await fetch_livetv_events(client)
        if not matches:
            log.warning("No matches found from LiveTV.sx!")
            return

        live_matches = [
            m for m in matches 
            if calculate_match_status(m.start_dt, m.is_live_site, early_minutes=15) == "LIVE"
        ]

        log.info(f"Resolving MULTI-STREAMS for {len(live_matches)} LIVE matches...")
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

            event_channels = []
            idx = 1
            for m3u8_url in stream_urls:
                event_channels.append({
                    "channel_name": f"Stream #{idx}",
                    "stream_type": "HLS",
                    "url": m3u8_url,
                    "headers": {
                        "User-Agent": STREAM_UA,
                        "Referer": f"{active_base}/"
                    }
                })
                idx += 1

            teams_data = {
                "team_a": {"name": m.team_a_name, "logo": None},
                "team_b": {"name": m.team_b_name, "logo": None}
            }

            final_playlist.append({
                "title": m.title,
                "sport": m.sport,
                "sub_category": m.sport,
                "status": actual_status,
                "is_hot": (actual_status == "LIVE"),
                "slug": create_slug(m.title),
                "schedule": {
                    "timezone": "BST (UTC+6)",
                    "start_time_bst": start_time_str,
                    "end_time_bst": end_time_str,
                },
                "teams": teams_data,
                "logo": None,
                "channels": event_channels,
                "_timestamp": m.start_dt.timestamp()
            })

        priority = {"LIVE": 0, "UPCOMING": 1, "ENDED": 2}
        final_playlist.sort(key=lambda x: (priority.get(x["status"], 99), x["_timestamp"]))
        for item in final_playlist:
            item.pop("_timestamp", None)

        # ১. JSON সেভ
        JSON_OUTPUT.write_text(
            json.dumps(
                {
                    "last_updated": datetime.now(BST_TZ).strftime("%b %d, %Y, %I:%M %p"),
                    "event_count": len(final_playlist),
                    "events": {"events": final_playlist}
                },
                indent=2,
                ensure_ascii=False
            ),
            encoding="utf-8"
        )

        # ২. ক্লিন M3U সেভ
        m3u_lines = ["#EXTM3U"]
        stream_count = 0
        for ev in final_playlist:
            for ch in ev.get("channels", []):
                m3u_lines.append(f'#EXTINF:-1 group-title="{ev["sport"]}", {ev["title"]} | {ch["channel_name"]}')
                m3u_lines.append(ch["url"])
                stream_count += 1

        M3U_OUTPUT.write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")

        log.info(f"Done! Saved {len(final_playlist)} matches and {stream_count} active multi-streams in {M3U_OUTPUT.name}.")

if __name__ == "__main__":
    asyncio.run(main())
