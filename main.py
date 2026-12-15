version = "Main_V1.3.0"


import discord
from discord import app_commands
from datetime import datetime, timezone, timedelta
import asyncio
import aiohttp
import json
import os
import tempfile
from dotenv import load_dotenv
from cryptography.fernet import Fernet, InvalidToken

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN을 .env에 설정해야 합니다.")

BOT_OWNER_ID = os.getenv("BOT_OWNER_ID", "").strip()
COOKIE_ENCRYPTION_KEY = os.getenv("COOKIE_ENCRYPTION_KEY", "").strip()
try:
    COOKIE_CIPHER = Fernet(COOKIE_ENCRYPTION_KEY.encode()) if COOKIE_ENCRYPTION_KEY else None
except ValueError as e:
    raise RuntimeError("COOKIE_ENCRYPTION_KEY가 올바른 Fernet 키가 아닙니다.") from e
def read_positive_interval(name, default):
    raw_value = os.getenv(name, str(default))
    try:
        value = int(raw_value)
    except ValueError as e:
        raise RuntimeError(f"{name}은 양의 정수여야 합니다.") from e
    if value <= 0:
        raise RuntimeError(f"{name}은 양의 정수여야 합니다.")
    return value

CHECK_INTERVAL = read_positive_interval("CHECK_INTERVAL", 60)
CM_CHECK_INTERVAL = read_positive_interval("CM_CHECK_INTERVAL", 300)

CONFIG_FILE = "config.json"
STATE_FILE = "state.json"

kst = timezone(timedelta(hours=9))

# -------------------------
# JSON 로딩 및 함수
# -------------------------

def load_json(path, default):
    if not os.path.exists(path):
        save_json(path, default)
        return default

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)

        if not isinstance(data, dict):
            raise ValueError("JSON 최상위 값이 객체가 아닙니다")
        for key in default:
            if key not in data:
                data[key] = default[key]

        return data

    except Exception as e:
        print(f"{path} 로딩 실패 (기존 파일은 보존):", e)
        # 손상된 원본을 덮어쓰지 않고 별도 백업한 뒤 기본값 사용
        try:
            backup_path = path + ".corrupt"
            if not os.path.exists(backup_path):
                with open(path, "rb") as source, open(backup_path, "wb") as backup:
                    backup.write(source.read())
        except OSError as backup_error:
            print(f"{path} 백업 실패:", backup_error)
        return default

def save_json(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    fd, temp_path = tempfile.mkstemp(prefix=".json-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise

def parse_timestamp_value(value):
    if value is None:
        return None

    if isinstance(value, (int, float)):
        number = float(value)
        # 밀리초 Unix timestamp는 초 단위로 정규화
        if abs(number) >= 100_000_000_000:
            number /= 1000
        return int(number)

    if not isinstance(value, str):
        return None

    raw = value.strip()
    if not raw:
        return None

    if raw.isdigit() and len(raw) >= 10:
        number = int(raw)
        if abs(number) >= 100_000_000_000:
            number //= 1000
        return number

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y%m%d%H%M%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            return int(dt.replace(tzinfo=kst).timestamp())
        except ValueError:
            continue

    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=kst)
        else:
            dt = dt.astimezone(kst)
        return int(dt.timestamp())
    except ValueError:
        return None


def to_unix_kst(value):
    """레거시 호출명을 유지하며 공통 날짜 파서를 사용합니다."""
    return parse_timestamp_value(value)


def get_replay_created_ts(item):
    if not isinstance(item, dict):
        return None

    for key in (
        "createdDate",
        "createdAt",
        "registerDate",
        "regDate",
        "publishDate",
        "openDate",
        "videoCreatedDate",
        "createdTime",
        "date",
    ):
        created_ts = parse_timestamp_value(item.get(key))
        if created_ts is not None:
            return created_ts

    return None


def select_replay_video(replay_videos, open_ts=None, close_ts=None, after_ts=None, before_ts=None, prefer_latest=False):
    if not replay_videos:
        return None

    candidates = []
    for item in replay_videos:
        if not isinstance(item, dict):
            continue
        if item.get("videoType") != "REPLAY":
            continue

        video_id = item.get("videoNo")
        if not video_id:
            continue

        created_ts = get_replay_created_ts(item)
        if created_ts is None:
            continue

        if open_ts is not None and created_ts is not None and created_ts < open_ts - 300:
            continue
        if close_ts is not None and created_ts is not None and created_ts > close_ts + 24 * 3600:
            continue
        if after_ts is not None and created_ts < after_ts:
            continue
        if before_ts is not None and created_ts > before_ts:
            continue

        candidates.append((created_ts, item))

    if not candidates:
        return None

    if prefer_latest:
        candidates.sort(key=lambda entry: (entry[0] if entry[0] is not None else 0), reverse=True)
    elif open_ts is not None and close_ts is not None:
        candidates.sort(key=lambda entry: (
            abs((entry[0] if entry[0] is not None else close_ts) - close_ts),
            -(entry[0] if entry[0] is not None else 0)
        ))
    else:
        candidates.sort(key=lambda entry: (entry[0] if entry[0] is not None else 0))
    return candidates[0][1]


def extract_live_event_key(item, detail=None):
    if not isinstance(item, dict):
        return None

    candidates = []
    if detail and isinstance(detail, dict):
        candidates.append(detail.get("liveId"))
        live_info = detail.get("liveInfo")
        if isinstance(live_info, dict):
            candidates.append(live_info.get("liveId"))

    live_info = item.get("liveInfo")
    if isinstance(live_info, dict):
        candidates.append(live_info.get("liveId"))

    candidates.append(item.get("liveId"))

    for candidate in candidates:
        if candidate not in (None, ""):
            return str(candidate)

    return None


def build_action_view(channel_id, include_live=False, include_replay=True, replay_url=None, replay_disabled=False):
    view = discord.ui.View(timeout=None)
    if include_live:
        view.add_item(
            discord.ui.Button(
                label="방송보기",
                url=f"https://chzzk.naver.com/live/{channel_id}",
                style=discord.ButtonStyle.link
            )
        )
    if include_replay:
        replay_urls = []
        if isinstance(replay_url, list):
            replay_urls = [url for url in replay_url if url]
        elif replay_url:
            replay_urls = [replay_url]

        if replay_urls:
            for index, url in enumerate(replay_urls):
                label = "다시보기" if len(replay_urls) == 1 else f"다시보기 {index + 1}"
                view.add_item(
                    discord.ui.Button(
                        label=label,
                        url=url,
                        style=discord.ButtonStyle.link
                    )
                )
        else:
            view.add_item(
                discord.ui.Button(
                    label="다시보기",
                    url=f"https://chzzk.naver.com/{channel_id}",
                    style=discord.ButtonStyle.link,
                    disabled=replay_disabled
                )
            )
    view.add_item(
        discord.ui.Button(
            label="채널로 가기",
            url=f"https://chzzk.naver.com/{channel_id}",
            style=discord.ButtonStyle.link
        )
    )
    return view

config = load_json(CONFIG_FILE, {
    "notify_channel": None,
    "NID_AUT": None,
    "NID_SES": None
})

state = load_json(STATE_FILE, {
    "last_live": {},
    "last_title": {},
    "last_category": {},
    "last_tags": {},
    "last_live_event_id": {},
    "replay_tracking": {},
    "live_replay_links": {},
    "missing_live_checks": {},
    "community_seen_comments": []
})

default_config = {
    "notify_channel": None,
    "NID_AUT": None,
    "NID_SES": None
}

# config.json 누락된 키 자동 생성 및 타입 보정
for key, value in default_config.items():
    if key not in config:
        config[key] = value
if not isinstance(config["notify_channel"], (int, type(None))):
    config["notify_channel"] = None
if not isinstance(config["NID_AUT"], (str, type(None))):
    config["NID_AUT"] = None
if not isinstance(config["NID_SES"], (str, type(None))):
    config["NID_SES"] = None

# 저장된 쿠키는 Fernet으로 암호화된 blob에서만 읽고, 과거 평문 설정은 최초 실행 시 암호화해 이전합니다.
encrypted_cookie = config.pop("cookie_blob", None)
legacy_cookie_present = bool(config.get("NID_AUT") or config.get("NID_SES"))
if encrypted_cookie:
    if COOKIE_CIPHER is None:
        raise RuntimeError("저장된 쿠키를 읽으려면 .env에 COOKIE_ENCRYPTION_KEY를 설정해야 합니다.")
    try:
        saved_cookies = json.loads(COOKIE_CIPHER.decrypt(encrypted_cookie.encode()).decode("utf-8"))
        config["NID_AUT"] = saved_cookies.get("NID_AUT")
        config["NID_SES"] = saved_cookies.get("NID_SES")
    except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError, AttributeError) as e:
        raise RuntimeError("config.json의 암호화된 쿠키를 읽을 수 없습니다. COOKIE_ENCRYPTION_KEY를 확인하세요.") from e

def save_config():
    payload = {"notify_channel": config.get("notify_channel"), "cookie_blob": None}
    nid_aut = config.get("NID_AUT")
    nid_ses = config.get("NID_SES")
    if nid_aut or nid_ses:
        if COOKIE_CIPHER is None:
            raise RuntimeError("쿠키를 저장하려면 COOKIE_ENCRYPTION_KEY를 설정해야 합니다.")
        cookie_json = json.dumps({"NID_AUT": nid_aut, "NID_SES": nid_ses}).encode("utf-8")
        payload["cookie_blob"] = COOKIE_CIPHER.encrypt(cookie_json).decode("ascii")
    save_json(CONFIG_FILE, payload)

if legacy_cookie_present:
    if COOKIE_CIPHER is None:
        raise RuntimeError("기존 평문 쿠키를 안전하게 이전하려면 .env에 COOKIE_ENCRYPTION_KEY를 먼저 설정하세요.")
    save_config()

# state.json 누락된 키 자동 생성
for key in ["last_live", "last_title", "last_category", "last_tags", "last_live_event_id", "replay_tracking", "live_replay_links", "missing_live_checks"]:
    if key not in state or not isinstance(state[key], dict):
        state[key] = {}
if "community_seen_comments" not in state or not isinstance(state["community_seen_comments"], list):
    state["community_seen_comments"] = []

# -------------------------
# Discord
# -------------------------

intents = discord.Intents.default()


class CheeeezzkClient(discord.Client):
    async def setup_hook(self):
        global session, check_task, community_task
        if session is None or session.closed:
            session = aiohttp.ClientSession()
        try:
            await tree.sync()
        except Exception as e:
            print("명령어 동기화 실패:", repr(e))
        if check_task is None or check_task.done():
            check_task = asyncio.create_task(supervise_loop(check_loop, "라이브"))
        if community_task is None or community_task.done():
            community_task = asyncio.create_task(supervise_loop(community_loop, "커뮤니티"))

    async def close(self):
        global session
        tasks = []
        for task in (check_task, community_task):
            if task and not task.done():
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if session is not None and not session.closed:
            await session.close()
        await super().close()


client = CheeeezzkClient(intents=intents)
tree = app_commands.CommandTree(client)

async def require_bot_owner(interaction: discord.Interaction) -> bool:
    if BOT_OWNER_ID.isdigit() and interaction.user.id == int(BOT_OWNER_ID):
        return True
    await interaction.response.send_message(
        "이 명령어는 설정된 봇 소유자만 사용할 수 있습니다.",
        ephemeral=True
    )
    return False

session = None

# 중복 실행 방지용 백그라운드 작업 참조
check_task = None
community_task = None

# -------------------------
# 계정 정보 호출
# -------------------------

async def login_account_info():
    global session

    if session is None or session.closed:
        session = aiohttp.ClientSession()

    url = "https://comm-api.game.naver.com/nng_main/v1/user/getUserStatus"

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Accept": "application/json",
        "Referer": "https://chzzk.naver.com/",
        "Origin": "https://game.naver.com",
        "Cookie": f"NID_AUT={config['NID_AUT']}; NID_SES={config['NID_SES']}"
    }

    try:
        async with session.get(url, headers=headers, timeout=15) as resp:
            if resp.status != 200:
                return None

            data = await resp.json()
            if data.get("code") != 200:
                return None

            content = data.get("content", {})
            return content if isinstance(content, dict) else None
    except Exception as e:
        print("LOGIN ACCOUNT INFO ERROR:", e)
        return None

# -------------------------
# live-detail v2 호출
# -------------------------

async def fetch_live_detail(channel_id):
    global session

    if session is None or session.closed:
        session = aiohttp.ClientSession()

    url = f"https://api.chzzk.naver.com/service/v2/channels/{channel_id}/live-detail"

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Accept": "application/json",
        "Referer": "https://chzzk.naver.com/",
        "Origin": "https://chzzk.naver.com",
        "Cookie": f"NID_AUT={config['NID_AUT']}; NID_SES={config['NID_SES']}"
    }

    try:
        async with session.get(url, headers=headers, timeout=15) as resp:
            if resp.status != 200:
                return None

            data = await resp.json()
            if data.get("code") != 200:
                return None

            content = data.get("content", {})
            return content if isinstance(content, dict) else None
    except Exception as e:
        print("LIVE DETAIL ERROR:", e)
        return None

# -------------------------
# followings/live 호출
# -------------------------

async def fetch_live_followings():
    global session

    if session is None or session.closed:
        session = aiohttp.ClientSession()

    if not config["NID_AUT"] or not config["NID_SES"]:
        print("로그인 정보 없음")
        return None

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Accept": "application/json",
        "Referer": "https://chzzk.naver.com/",
        "Origin": "https://chzzk.naver.com",
        "Cookie": f"NID_AUT={config['NID_AUT']}; NID_SES={config['NID_SES']}"
    }

    url = "https://api.chzzk.naver.com/service/v1/channels/followings/live"

    try:
        async with session.get(url, headers=headers, timeout=15) as resp:

            now_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            print(f"\n----{now_time}----")
            print("LIVE API STATUS:", resp.status)

            if resp.status != 200:
                return None

            data = await resp.json()
            print("LIVE API CODE:", data.get("code"))

            if data.get("code") != 200:
                return None

            content = data.get("content")
            if not isinstance(content, dict) or not isinstance(content.get("followingList"), list):
                print("LIVE FETCH ERROR: 응답 content.followingList 형식이 예상과 다릅니다")
                return None
            return content["followingList"]

    except Exception as e:
        print("LIVE FETCH ERROR:", e)
        return None


async def fetch_community_posts():
    global session

    if session is None or session.closed:
        session = aiohttp.ClientSession()

    if not config["NID_AUT"] or not config["NID_SES"]:
        print("로그인 정보 없음")
        return None

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Accept": "application/json",
        "Referer": "https://chzzk.naver.com/",
        "Origin": "https://chzzk.naver.com",
        "Cookie": f"NID_AUT={config['NID_AUT']}; NID_SES={config['NID_SES']}"
    }

    url = "https://api.chzzk.naver.com/service/v1/home/following/channel-post"

    try:
        async with session.get(url, headers=headers, timeout=15) as resp:

            now_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            print(f"\n----{now_time}----")
            print("COMMUNITY API STATUS:", resp.status)

            if resp.status != 200:
                return None

            data = await resp.json()
            print("COMMUNITY API CODE:", data.get("code"))

            if data.get("code") != 200:
                return None

            content = data.get("content")
            # API 문서로 응답 스키마를 확정할 수 없어 키는 기존 형식을 유지하고 방어적으로만 검사
            if not isinstance(content, dict) or not isinstance(content.get("channelPosts"), list):
                print("COMMUNITY FETCH ERROR: 응답 content.channelPosts 형식이 예상과 다릅니다")
                return None
            return content["channelPosts"]

    except Exception as e:
        print("COMMUNITY FETCH ERROR:", e)
        return None


async def fetch_replay_videos(channel_id):
    global session

    if session is None or session.closed:
        session = aiohttp.ClientSession()

    if not config["NID_AUT"] or not config["NID_SES"]:
        return []

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Accept": "application/json",
        "Referer": "https://chzzk.naver.com/",
        "Origin": "https://chzzk.naver.com",
        "Cookie": f"NID_AUT={config['NID_AUT']}; NID_SES={config['NID_SES']}"
    }

    url = f"https://api.chzzk.naver.com/service/v1/channels/{channel_id}/videos?sortType=LATEST"

    try:
        async with session.get(url, headers=headers, timeout=15) as resp:
            if resp.status != 200:
                return []

            data = await resp.json()
            if data.get("code") != 200:
                return []

            content = data.get("content")
            if not isinstance(content, dict) or not isinstance(content.get("data"), list):
                print("REPLAY FETCH ERROR: 응답 content.data 형식이 예상과 다릅니다")
                return []
            return content["data"]
    except Exception as e:
        print("REPLAY FETCH ERROR:", e)
        return []

# -------------------------
# 체크 루프
# -------------------------

async def check_loop():
    await client.wait_until_ready()

    while not client.is_closed():
        loop_start = datetime.now()

        if not config.get("notify_channel"):
            await asyncio.sleep(CHECK_INTERVAL)
            continue

        live_list = await fetch_live_followings()

        if live_list is None:
            await asyncio.sleep(CHECK_INTERVAL)
            continue

        disc_channel = client.get_channel(config["notify_channel"])
        if not disc_channel:
            await asyncio.sleep(CHECK_INTERVAL)
            continue

        now_ts = int(datetime.now().timestamp())
        replay_tracking = state.get("replay_tracking", {})
        for track_key, tracker in list(replay_tracking.items()):
            expires_at = tracker.get("expires_at", 0)
            if expires_at <= now_ts:
                replay_tracking.pop(track_key, None)
                continue

            tracker_channel_id = tracker.get("channel_id")
            if not tracker_channel_id:
                replay_tracking.pop(track_key, None)
                continue

            if tracker.get("wait_until") and now_ts < tracker["wait_until"]:
                continue

            replay_videos = await fetch_replay_videos(tracker_channel_id)
            if not replay_videos:
                continue

            seen_ids = set(tracker.get("seen_video_ids", []))
            replay_urls = list(tracker.get("replay_urls", []))
            if not replay_urls and tracker.get("replay_url"):
                replay_urls = [tracker.get("replay_url")]

            if tracker.get("mid_replay_url") and tracker.get("mid_replay_url") not in replay_urls:
                replay_urls = [tracker.get("mid_replay_url")] + replay_urls

            post_end_window_end = tracker.get("close_ts") + 20 * 60 if tracker.get("close_ts") is not None else None
            matched_replay = None
            if tracker.get("close_ts") is not None:
                matched_replay = select_replay_video(
                    replay_videos,
                    after_ts=tracker.get("close_ts"),
                    before_ts=post_end_window_end,
                    prefer_latest=True
                )

            if matched_replay:
                video_id = matched_replay.get("videoNo")
                # 기존에 본 ID뿐이면 Discord 메시지를 다시 수정하지 않음
                if not video_id or video_id in seen_ids:
                    continue
                if video_id and video_id not in seen_ids:
                    replay_url = f"https://chzzk.naver.com/video/{video_id}"
                    seen_ids.add(video_id)
                    if replay_url not in replay_urls:
                        replay_urls.append(replay_url)

                target_channel = None
                target_message = None
                message_id = tracker.get("message_id")
                if message_id:
                    try:
                        target_channel = client.get_channel(tracker.get("notify_channel_id")) or disc_channel
                        if target_channel:
                            target_message = await target_channel.fetch_message(message_id)
                    except Exception as e:
                        print("REPLAY BUTTON UPDATE ERROR:", e)

                if target_message:
                    await target_message.edit(
                        view=build_action_view(tracker_channel_id, replay_url=replay_urls, replay_disabled=False)
                    )
                print(f"**{tracker_channel_id}** 다시보기 버튼 갱신: {replay_urls}")

                tracker["replay_urls"] = replay_urls
                tracker["replay_url"] = replay_urls[-1] if replay_urls else None
                tracker["seen_video_ids"] = list(seen_ids)
                replay_tracking[track_key] = tracker
                state["replay_tracking"] = replay_tracking
                save_json(STATE_FILE, state)
                continue

            if seen_ids != set(tracker.get("seen_video_ids", [])):
                tracker["seen_video_ids"] = list(seen_ids)
                replay_tracking[track_key] = tracker
                state["replay_tracking"] = replay_tracking
                save_json(STATE_FILE, state)

        # 루프 시작 전 이전 방송 중 목록 확정
        previous_live_ids = set(
            cid for cid, live in state["last_live"].items() if live
        )

        current_live_ids = set()
        invalid_live_item = False

        for item in live_list:
            if not isinstance(item, dict):
                print("LIVE ITEM INVALID: 항목이 객체가 아니어서 건너뜀")
                invalid_live_item = True
                continue
            channel_id = item.get("channelId")
            channel = item.get("channel")
            following = (channel.get("personalData") or {}).get("following") if isinstance(channel, dict) and isinstance(channel.get("personalData"), dict) else None
            if not channel_id or not isinstance(channel, dict) or not isinstance(following, dict) or "notification" not in following:
                print("LIVE ITEM INVALID: 필수 필드 누락, 항목 건너뜀")
                invalid_live_item = True
                continue
            notification = following.get("notification")

            # 알림 꺼진 스트리머는 current에만 추가하고 건너뜀
            if not notification:
                current_live_ids.add(channel_id)
                continue

            channel_name = channel.get("channelName") or "알 수 없음"
            channel_icon = channel.get("channelImageUrl")
            live_info = item.get("liveInfo", {})

            title = live_info.get("liveTitle")
            category = live_info.get("liveCategoryValue") or "없음"

            was_live = state["last_live"].get(channel_id, False)
            current_live_ids.add(channel_id)

            # =========================
            # 🟢 방송 시작
            # =========================
            if not was_live:
                detail = await fetch_live_detail(channel_id)
                event_key = extract_live_event_key(item, detail)
                tags = []
                thumbnail = None
                open_ts = None
                replay_videos = []

                if detail:
                    raw_tags = detail.get("tags")
                    tags = raw_tags if isinstance(raw_tags, list) else []
                    thumbnail = detail.get("liveImageUrl")
                    if thumbnail:
                        thumbnail = thumbnail.replace("{type}", "720")
                    open_date_str = detail.get("openDate")
                    if open_date_str:
                        open_ts = to_unix_kst(open_date_str)

                if open_ts:
                    live_replay_links = state.get("live_replay_links", {})
                    channel_replay_state = live_replay_links.get(channel_id, {})
                    channel_replay_state["open_ts"] = open_ts
                    if not channel_replay_state.get("mid_replay_url") and int(datetime.now().timestamp()) >= open_ts + 17 * 3600:
                        replay_videos = await fetch_replay_videos(channel_id)
                        if replay_videos:
                            mid_replay = select_replay_video(
                                replay_videos,
                                after_ts=open_ts + 17 * 3600,
                                prefer_latest=False
                            )
                            if mid_replay:
                                mid_replay_id = mid_replay.get("videoNo")
                                if mid_replay_id:
                                    mid_replay_url = f"https://chzzk.naver.com/video/{mid_replay_id}"
                                    channel_replay_state["mid_replay_url"] = mid_replay_url
                                    channel_replay_state["mid_replay_id"] = mid_replay_id
                                    live_replay_links[channel_id] = channel_replay_state
                                    state["live_replay_links"] = live_replay_links
                                    save_json(STATE_FILE, state)

                if event_key and state.get("last_live_event_id", {}).get(channel_id) == event_key:
                    state["last_live"][channel_id] = True
                    state["last_title"][channel_id] = title
                    state["last_category"][channel_id] = category
                    state["last_tags"][channel_id] = tags
                    state["last_live_event_id"][channel_id] = event_key
                    save_json(STATE_FILE, state)
                    continue

                embed = discord.Embed(
                    title=title,
                    url=f"https://chzzk.naver.com/live/{channel_id}",
                    description=f"**{channel_name}** 님이 라이브 중입니다!",
                    color=65441
                )
                embed.set_author(
                    name=channel_name,
                    url=f"https://chzzk.naver.com/{channel_id}",
                    icon_url=channel_icon
                )
                embed.add_field(name="카테고리", value=category, inline=True)
                if open_ts:
                    embed.add_field(name="방송 시작 시간", value=f"<t:{open_ts}:t>", inline=True)
                else:
                    embed.add_field(name="방송 시작 시간", value="시간 정보 없음", inline=True)
                if tags:
                    embed.add_field(name="태그", value=", ".join(tags), inline=False)
                if thumbnail:
                    embed.set_image(url=thumbnail)
                embed.set_footer(text="Cheeeezzk")
                embed.timestamp = discord.utils.utcnow()

                await disc_channel.send(embed=embed, view=build_action_view(channel_id, include_live=True, include_replay=False))
                print(f"**{channel_name}** 라이브 시작")

                state["last_live"][channel_id] = True
                state["last_title"][channel_id] = title
                state["last_category"][channel_id] = category
                state["last_tags"][channel_id] = tags
                if event_key:
                    state["last_live_event_id"][channel_id] = event_key
                else:
                    state["last_live_event_id"].pop(channel_id, None)
                save_json(STATE_FILE, state)
                continue

            # =========================
            # 🔵 방송 정보 변경
            # =========================
            old_title = state["last_title"].get(channel_id)
            old_category = state["last_category"].get(channel_id)
            old_tags = state["last_tags"].get(channel_id, [])

            title_changed = title != old_title
            category_changed = category != old_category

            tags = old_tags
            detail = None
            if title_changed or category_changed:
                detail = await fetch_live_detail(channel_id)
                if detail:
                    raw_tags = detail.get("tags")
                    tags = raw_tags if isinstance(raw_tags, list) else []

            # 상세 응답은 제목/카테고리 변경 때만 요청하며, 실패 후 즉시 재요청하지 않음.
            live_replay_links = state.get("live_replay_links", {})
            channel_replay_state = live_replay_links.get(channel_id, {})
            if detail and detail.get("openDate"):
                parsed_open_ts = to_unix_kst(detail.get("openDate"))
                if parsed_open_ts is not None:
                    channel_replay_state["open_ts"] = parsed_open_ts
            open_ts = channel_replay_state.get("open_ts")
            # detail API는 정보가 바뀌거나 시작 시에만 호출. 17시간 다시보기 확인은 저장된 시작 시각 사용.
            if open_ts and not channel_replay_state.get("mid_replay_url") and int(datetime.now().timestamp()) >= open_ts + 17 * 3600:
                replay_videos = await fetch_replay_videos(channel_id)
                if replay_videos:
                    mid_replay = select_replay_video(replay_videos, after_ts=open_ts + 17 * 3600, prefer_latest=False)
                    if mid_replay:
                        mid_replay_id = mid_replay.get("videoNo")
                        if mid_replay_id:
                            channel_replay_state["mid_replay_url"] = f"https://chzzk.naver.com/video/{mid_replay_id}"
                            channel_replay_state["mid_replay_id"] = mid_replay_id
            if channel_replay_state:
                live_replay_links[channel_id] = channel_replay_state
                state["live_replay_links"] = live_replay_links

            tags_changed = sorted(old_tags) != sorted(tags)

            changes = []
            if title_changed:
                changes.append(("제목", old_title, title))
            if category_changed:
                changes.append(("카테고리", old_category, category))
            if tags_changed:
                changes.append(("태그", ", ".join(old_tags), ", ".join(tags)))

            if changes:
                embed = discord.Embed(
                    title=f"{channel_name}님의 방송 정보가 변경되었습니다!",
                    url=f"https://chzzk.naver.com/live/{channel_id}",
                    color=16776960
                )
                embed.set_author(name=channel_name, icon_url=channel_icon)

                for name, old, new in changes:
                    embed.add_field(
                        name=name,
                        value=f"```\n이전:\n{old or '없음'}\n현재:\n{new or '없음'}\n```",
                        inline=False
                    )

                embed.set_footer(text="Cheeeezzk")
                embed.timestamp = discord.utils.utcnow()

                await disc_channel.send(embed=embed)
                print(f"**{channel_name}** 방송정보변경")

            state["last_live"][channel_id] = True
            state["last_title"][channel_id] = title
            state["last_category"][channel_id] = category
            state["last_tags"][channel_id] = tags

        # =========================
        # ⚫ 방송 종료
        # =========================
        missing_live_checks = state["missing_live_checks"]
        for channel_id in current_live_ids:
            missing_live_checks.pop(channel_id, None)

        ended_streams = set()
        if invalid_live_item:
            print("LIVE END CHECK SKIPPED: 응답 항목이 불완전해 종료 판정을 보류합니다")
        else:
            for channel_id in previous_live_ids - current_live_ids:
                try:
                    missing_count = int(missing_live_checks.get(channel_id, 0)) + 1
                except (TypeError, ValueError):
                    missing_count = 1
                missing_live_checks[channel_id] = missing_count
                # 두 번 연속 성공한 조회에서 빠진 경우에만 방송 종료로 처리합니다.
                if missing_count >= 2:
                    ended_streams.add(channel_id)

        for channel_id in ended_streams:
            missing_live_checks.pop(channel_id, None)
            # 각 종료 항목을 독립 초기화해 이전 채널의 지역 변수를 재사용하지 않음
            channel_name = "알 수 없음"
            channel_icon = None
            open_ts = None
            close_ts = None
            initial_replay_urls = []
            initial_replay_ids = []
            mid_replay_url = None
            end_message = None
            detail = await fetch_live_detail(channel_id)

            if detail:
                channel_name = detail.get("channel", {}).get("channelName", "알 수 없음")
                channel_icon = detail.get("channel", {}).get("channelImageUrl")
                open_date_str = detail.get("openDate")
                close_date_str = detail.get("closeDate")

                open_ts = to_unix_kst(open_date_str) if open_date_str else None
                close_ts = to_unix_kst(close_date_str) if close_date_str else None
                if open_ts is not None and close_ts is not None and close_ts >= open_ts:
                    uptime_seconds = close_ts - open_ts
                    hours, remainder = divmod(uptime_seconds, 3600)
                    minutes, seconds = divmod(remainder, 60)
                    uptime_str = f"{hours}시간 {minutes}분 {seconds}초"
                    value = f"<t:{open_ts}:t> ~ <t:{close_ts}:t>"
                else:
                    open_ts = None
                    close_ts = None
                    uptime_str = "시간 정보 없음"
                    value = "시간 정보 없음"

                embed = discord.Embed(
                    title=f"{channel_name}님의 방송이 종료되었습니다!",
                    url=f"https://chzzk.naver.com/{channel_id}",
                    description=f"**{channel_name}** 님이 라이브를 종료했습니다!",
                    color=16718891
                )
                embed.set_author(
                    name=channel_name,
                    url=f"https://chzzk.naver.com/{channel_id}",
                    icon_url=channel_icon
                )
                embed.add_field(name="방송 시간", value=value, inline=True)
                embed.add_field(name="업타임", value=uptime_str, inline=True)
                embed.set_footer(text="Cheeeezzk")
                embed.timestamp = discord.utils.utcnow()

                mid_replay_state = state.get("live_replay_links", {}).get(channel_id, {})
                mid_replay_url = mid_replay_state.get("mid_replay_url")
                if mid_replay_url:
                    initial_replay_urls.append(mid_replay_url)
                    mid_replay_id = mid_replay_state.get("mid_replay_id")
                    if mid_replay_id:
                        initial_replay_ids.append(mid_replay_id)

                replay_videos = await fetch_replay_videos(channel_id) if close_ts is not None else []
                if replay_videos and close_ts is not None:
                    end_replay = select_replay_video(
                        replay_videos,
                        after_ts=close_ts,
                        before_ts=close_ts + 20 * 60,
                        prefer_latest=True
                    )
                    if end_replay:
                        initial_replay_id = end_replay.get("videoNo")
                        if initial_replay_id and initial_replay_id not in initial_replay_ids:
                            initial_replay_ids.append(initial_replay_id)
                            initial_replay_urls.append(f"https://chzzk.naver.com/video/{initial_replay_id}")

                state.get("live_replay_links", {}).pop(channel_id, None)
                state["live_replay_links"] = state.get("live_replay_links", {})

                end_message = await disc_channel.send(
                    embed=embed,
                    view=build_action_view(channel_id, replay_url=initial_replay_urls, replay_disabled=not initial_replay_urls)
                )
                print(f"**{channel_name}** 라이브 종료")
            else:
                # 상세 API가 실패해도 채널명/시간 정보 없이 종료 알림 자체는 전달
                state.get("live_replay_links", {}).pop(channel_id, None)
                embed = discord.Embed(
                    title="알 수 없음님의 방송이 종료되었습니다!",
                    url=f"https://chzzk.naver.com/{channel_id}",
                    description="라이브가 종료되었습니다. 방송 상세 정보를 가져오지 못했습니다.",
                    color=16718891
                )
                embed.add_field(name="방송 시간", value="시간 정보 없음", inline=True)
                embed.add_field(name="업타임", value="시간 정보 없음", inline=True)
                embed.set_footer(text="Cheeeezzk")
                embed.timestamp = discord.utils.utcnow()
                end_message = await disc_channel.send(
                    embed=embed,
                    view=build_action_view(channel_id, replay_url=[], replay_disabled=True)
                )
                print(f"**{channel_id}** 라이브 종료 (상세 정보 없음)")

            state["last_live"][channel_id] = False
            state["last_live_event_id"].pop(channel_id, None)
            replay_wait_until = None
            if detail and open_date_str and close_date_str:
                try:
                    open_ts = to_unix_kst(open_date_str)
                    close_ts = to_unix_kst(close_date_str)
                    replay_wait_until = close_ts
                except Exception:
                    replay_wait_until = None

            track_key = f"{channel_id}:{int(datetime.now().timestamp())}:{open_ts or 0}"
            state["replay_tracking"][track_key] = {
                "channel_id": channel_id,
                "expires_at": int(datetime.now().timestamp()) + 20 * 60 if close_ts is not None else int(datetime.now().timestamp()),
                "seen_video_ids": initial_replay_ids,
                "message_id": end_message.id if end_message else None,
                "notify_channel_id": config["notify_channel"],
                "activated": False,
                "replay_urls": initial_replay_urls,
                "replay_url": initial_replay_urls[-1] if initial_replay_urls else None,
                "mid_replay_url": mid_replay_url,
                "wait_until": replay_wait_until,
                "open_ts": open_ts,
                "close_ts": close_ts
            }

        save_json(STATE_FILE, state)
        elapsed = (datetime.now() - loop_start).total_seconds()
        sleep_time = max(1, CHECK_INTERVAL - elapsed)
        await asyncio.sleep(sleep_time)


async def community_loop():
    await client.wait_until_ready()

    while not client.is_closed():
        if not config.get("notify_channel"):
            await asyncio.sleep(CM_CHECK_INTERVAL)
            continue

        community_posts = await fetch_community_posts()
        if community_posts is None:
            await asyncio.sleep(CM_CHECK_INTERVAL)
            continue

        disc_channel = client.get_channel(config["notify_channel"])
        if not disc_channel:
            await asyncio.sleep(CM_CHECK_INTERVAL)
            continue

        new_comments = []
        seen_in_response = set(state["community_seen_comments"])
        for item in community_posts:
            if not isinstance(item, dict):
                continue
            comment = item.get("comment", {})
            if not isinstance(comment, dict):
                continue
            comment_id = comment.get("commentId")
            if not comment_id or comment_id in seen_in_response:
                continue
            seen_in_response.add(comment_id)
            new_comments.append(item)

        if new_comments:
            for item in reversed(new_comments):
                comment = item.get("comment", {})
                user = item.get("user", {})
                comment_id = comment.get("commentId")
                content = comment.get("content", "")
                created_date = comment.get("createdDate")
                nickname = user.get("userNickname", "알 수 없음")
                profile_image = user.get("profileImageUrl")
                author_url = user.get("profileUrl") or item.get("channel", {}).get("channelUrl")
                object_id = comment.get("objectId")
                # channel_id = item.get("channel", {}).get("channelId")
                # 댓글의 첨부 이미지가 있는지 우선 검사 (attaches에 attachValue로 들어옴)
                image_url = None
                attaches = comment.get("attaches")
                if isinstance(attaches, list) and attaches:
                    first_attach = attaches[0]
                    image_url = first_attach.get("attachValue") or first_attach.get("value") or first_attach.get("url")

                # 기존 필드들로 폴백
                image_url = image_url or comment.get("imageUrl") or comment.get("image") or item.get("imageUrl") or item.get("image")

                embed = discord.Embed(
                    title=f"커뮤니티 알림 - {nickname}",
                    description=content or "(내용 없음)",
                    color=3447003
                )
                if author_url:
                    embed.set_author(name=nickname, icon_url=profile_image, url=author_url)
                else:
                    embed.set_author(name=nickname, icon_url=profile_image)
                if created_date:
                    try:
                        timestamp = to_unix_kst(created_date)
                        embed.add_field(name="작성시간", value=f"<t:{timestamp}:t>", inline=True)
                    except Exception:
                        embed.add_field(name="작성시간", value=created_date, inline=True)
                if image_url:
                    embed.set_image(url=image_url)
                if object_id:
                    embed.url = f"https://chzzk.naver.com/{object_id}/community/detail/{comment_id}"
                embed.set_footer(text="Cheeeezzk")
                embed.timestamp = discord.utils.utcnow()

                await disc_channel.send(embed=embed)
                print(f"커뮤니티 새 글 알림: {comment_id} ({nickname})")

                state["community_seen_comments"].append(comment_id)
                state["community_seen_comments"] = state["community_seen_comments"][-5000:]
                save_json(STATE_FILE, state)

            save_json(STATE_FILE, state)

        await asyncio.sleep(CM_CHECK_INTERVAL)

# -------------------------
# 명령어
# -------------------------

@tree.command(name="채널설정", description="현재 채널로 알림 채널이 설정됩니다.")
async def setchannel(interaction: discord.Interaction):
    if not await require_bot_owner(interaction):
        return
    config["notify_channel"] = interaction.channel_id
    save_config()
    await interaction.response.send_message("현재 채널 알림 채널 설정 완료", ephemeral=True)

@tree.command(name="로그인", description="네이버 쿠키값을 입력받아 로그인을 합니다.")
async def login(interaction: discord.Interaction, nid_aut: str, nid_ses: str):
    if not await require_bot_owner(interaction):
        return
    if COOKIE_CIPHER is None:
        await interaction.response.send_message(
            "쿠키 암호화 키가 설정되지 않았습니다. 봇 운영자에게 COOKIE_ENCRYPTION_KEY 설정을 요청하세요.",
            ephemeral=True
        )
        return
    await interaction.response.defer(ephemeral=True)
    config["NID_AUT"] = nid_aut.strip()
    config["NID_SES"] = nid_ses.strip()
    save_config()
    await interaction.followup.send(
        "로그인이 완료되었습니다.\n이제부터 팔로우 방송을 확인하여 알림을 보내줍니다.",
        ephemeral=True
    )

@tree.command(name="정보", description="로그인 정보와 현재 디스코드 봇의 버전을 확인합니다.")
async def info(interaction: discord.Interaction):
    if not await require_bot_owner(interaction):
        return
    await interaction.response.defer(ephemeral=True)

    # 쿠키가 아예 없는 경우
    if not config.get("NID_AUT") or not config.get("NID_SES"):
        embed = discord.Embed(
            title="Cheeeezzk 정보",
            color=16718891
        )
        embed.add_field(name="로그인 상태", value="로그인되지 않음", inline=False)
        embed.add_field(name="버전", value=version, inline=False)
        embed.set_footer(text="Cheeeezzk")
        await interaction.followup.send(embed=embed, ephemeral=True)
        return

    content = await login_account_info()

    if not content or not content.get("loggedIn"):
        embed = discord.Embed(
            title="Cheeeezzk 정보",
            color=16718891
        )
        embed.add_field(name="로그인 상태", value="로그인되지 않음\n(쿠키가 만료되었을 수 있습니다)", inline=False)
        embed.add_field(name="버전", value=version, inline=False)
        embed.set_footer(text="Cheeeezzk")
        await interaction.followup.send(embed=embed, ephemeral=True)
        return

    nickname = content.get("nickname", "알 수 없음")
    profile_image = content.get("profileImageUrl")

    embed = discord.Embed(
        title="Cheeeezzk 정보",
        color=65441
    )
    embed.add_field(name="로그인 상태", value="로그인됨", inline=False)
    embed.add_field(name="닉네임", value=nickname, inline=False)
    embed.add_field(name="버전", value=version, inline=False)
    if profile_image:
        embed.set_thumbnail(url=profile_image)
    embed.set_footer(text="Cheeeezzk")

    await interaction.followup.send(embed=embed, ephemeral=True)

@tree.command(name="로그아웃", description="현재 로그인 되어있는 계정을 로그아웃합니다.")
async def logout(interaction: discord.Interaction):
    if not await require_bot_owner(interaction):
        return
    config["NID_AUT"] = None
    config["NID_SES"] = None
    save_config()
    await interaction.response.send_message("로그아웃이 완료되었습니다.\n다시 로그인을 하기 전까지 알림이 전송되지 않습니다.", ephemeral=True)

@tree.command(name="도움말", description="명령어들의 자세한 사용법을 알려줍니다.")
async def help(interaction: discord.Interaction):
    await interaction.response.send_message("""### Cheeeezzk 디스코드 봇 명령어 사용법:
</채널설정:1483808551423049844> : 명령어를 친 채널에 알림을 보내줍니다.


</로그인:1483808551423049845> : 네이버 쿠키값을 입력받아 로그인을 합니다.
네이버 쿠키값 입력하는 방법:
1. 원하는 계정을 치지직에서 로그인한 후, F12를 눌러 개발자 도구를 엽니다.
2. 상단에 Application을 누른후, 좌측에 Cookies를 더블클릭한 후 아래에 뜨는 https:​//chzzk.naver.com 을 클릭합니다.
3. NID_AUT와 NID_SES을 /로그인 명령어에 각각 입력합니다.


</로그아웃:1483808551423049847> : /로그인 으로 입력받은 네이버 쿠키값을 초기화하여 로그아웃합니다.
다시 로그인을 하기 전까지 알림이 전송되지 않습니다.

</정보:1483808551423049846> : 로그인한 계정을 보여줍니다.

</도움말:1483808551913787392> : 지금 이 메시지를 다시 봅니다.""", ephemeral=True)

# -------------------------

async def supervise_loop(loop_factory, name):
    """루프 예외를 기록하고 지수형 지연 후 재시작합니다."""
    retry_delay = 5
    last_failure_at = None
    loop = asyncio.get_running_loop()

    while not client.is_closed():
        try:
            await loop_factory()
            if not client.is_closed():
                print(f"{name} 작업이 예기치 않게 종료되어 재시작합니다")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            now = loop.time()
            if last_failure_at is None or now - last_failure_at > 300:
                retry_delay = 5
            last_failure_at = now
            print(f"{name} 작업 오류, {retry_delay}초 후 재시작 예정:", repr(e))
        await asyncio.sleep(retry_delay)
        retry_delay = min(retry_delay * 2, 60)


@client.event
async def on_ready():
    print(f"Logged in as {client.user}")

@client.event
async def on_guild_join(guild):
    print(f"{guild} 서버에 초대됨")
    return

@client.event
async def on_guild_leave(guild):
    print(f"{guild} 서버에서 추방됨")
    return

client.run(TOKEN)
