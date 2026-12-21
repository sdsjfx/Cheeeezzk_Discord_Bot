import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import json
import logging
import math
import os
import sys
import tempfile
from time import perf_counter
from uuid import uuid4

import aiohttp
import discord
from discord import app_commands
from dotenv import load_dotenv

from migration import (
    UnsupportedVersion, backup_files, migrate_legacy_state, migrate_replays,
    needs_migration, positive_int, state_digest, version_numbers,
)

VERSION = "Main_V2.0.0"
STORAGE_VERSION = ".".join(map(str, version_numbers(VERSION)))
DEFAULT_CHECK_INTERVAL = 60
DEFAULT_CM_CHECK_INTERVAL = 120
CHECK_INTERVAL = DEFAULT_CHECK_INTERVAL
CM_CHECK_INTERVAL = DEFAULT_CM_CHECK_INTERVAL

CONFIG_FILE = "config.json"
STATE_FILE = "state.json"

kst = timezone(timedelta(hours=9), "KST")
LOG_TIME_FORMAT = "%Y-%m-%d %H:%M:%S KST"


class KSTFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, kst).strftime(datefmt or LOG_TIME_FORMAT)


LOG_FORMAT = "[%(asctime)s] [%(levelname)-8s] %(name)s: %(message)s"
LOG_LEVELS = {"DEBUG": logging.DEBUG, "INFO": logging.INFO,
              "WARNING": logging.WARNING, "ERROR": logging.ERROR}


def create_logger():
    # 봇 로그는 표준 출력으로 보내고 외부 라이브러리의 로그 설정과 분리한다.
    logger = logging.Logger("Cheeeezzk", logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(KSTFormatter(LOG_FORMAT))
    logger.addHandler(handler)
    return logger


logger = create_logger()


def elapsed_ms(start):
    return round((perf_counter() - start) * 1000)


def log_label(value):
    return "".join(char for char in str(value)[:100] if char.isprintable())


# -------------------------
# JSON 로딩 및 함수
# -------------------------

def load_json(path):
    """버전과 추적 ID 유무를 판별하기 전에는 기본값을 채우지 않는다."""
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)

        if not isinstance(data, dict):
            raise ValueError("JSON 최상위 값이 객체가 아닙니다")
        return data
    except FileNotFoundError:
        return None
    except ValueError as e:
        logger.error("[저장] %s 로딩 실패 (%s)", os.path.basename(path), type(e).__name__)
        try:
            backup_path = str(path) + ".corrupt"
            if not os.path.exists(backup_path):
                with open(path, "rb") as source, open(backup_path, "wb") as backup:
                    backup.write(source.read())
        except OSError as backup_error:
            logger.error("[저장] %s 백업 실패 (%s)", os.path.basename(path), type(backup_error).__name__)
        raise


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
    if value is None or isinstance(value, bool):
        return None

    if type(value) is int and 10_000_000_000_000 <= value < 100_000_000_000_000:
        value = str(value)
    if isinstance(value, (int, float)):
        if abs(value) >= 100_000_000_000_000 or not math.isfinite(value):
            return None
        number = value
        # 밀리초 Unix timestamp는 초 단위로 정규화
        if abs(number) >= 100_000_000_000:
            number /= 1000
        return int(number)

    if not isinstance(value, str):
        return None

    raw = value.strip()
    if not raw:
        return None

    if raw.isascii() and raw.isdigit() and 10 <= len(raw) <= 13:
        number = int(raw)
        if abs(number) >= 100_000_000_000:
            number //= 1000
        return number

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y%m%d%H%M%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            return int(dt.replace(tzinfo=kst).timestamp())
        except (ValueError, OverflowError, OSError):
            continue

    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=kst)
        else:
            dt = dt.astimezone(kst)
        return int(dt.timestamp())
    except (ValueError, OverflowError, OSError):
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


def extract_live_event_key(item):
    if not isinstance(item, dict):
        return None

    live_info = item.get("liveInfo")
    nested_id = live_info.get("liveId") if isinstance(live_info, dict) else None
    for candidate in (item.get("liveId"), nested_id):
        if type(candidate) is int and candidate > 0:
            return str(candidate)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()

    return None


REPLAY_WINDOW = 20 * 60
MID_REPLAY_DELAY = 17 * 3600
TAG_CHECK_INTERVAL = 5 * 60
MAX_REPLAYS = 24  # 채널 버튼 한 자리 확보


def replay_urls(record):
    videos = as_dict(record.get("videos"))
    ids = sorted(videos, key=lambda key: (videos[key], len(key), key))
    return [f"https://chzzk.naver.com/video/{key}" for key in ids[:MAX_REPLAYS]]


def collect_replays(record, items, event_id, now_ts, *, ended):
    """방송 ID가 서로 다르면 시간 조건이 맞아도 제외한다."""
    open_ts = record.get("open_ts")
    close_ts = record.get("close_ts") if ended else None
    videos = record["videos"]
    for item in items:
        if not isinstance(item, dict) or item.get("videoType") != "REPLAY":
            continue
        number = item.get("videoNo")
        if type(number) not in (int, str):
            continue
        key = str(number).strip()
        if not key.isascii() or not key.isdigit() or not key.strip("0") or key in videos:
            continue
        video_event = extract_live_event_key(item)
        if event_id and video_event and video_event != event_id:
            continue
        created = get_replay_created_ts(item)
        if created is None or created > now_ts:
            continue
        if ended and close_ts is None:
            # 종료 시각을 모르면 같은 방송 ID가 확인된 영상만 허용한다.
            if not event_id or video_event != event_id or (open_ts and created < open_ts):
                continue
        elif close_ts is not None and created >= close_ts:
            if created > close_ts + REPLAY_WINDOW:
                continue
            if record.get("next_open_ts") and created >= record["next_open_ts"] and not (event_id and video_event):
                continue
        elif open_ts is None or created < open_ts + MID_REPLAY_DELAY:
            continue
        videos[key] = created


def build_action_view(channel_id, *, live=False, urls=()):
    view = discord.ui.View(timeout=None)
    channel_url = f"https://chzzk.naver.com/{channel_id}"
    if live:
        view.add_item(discord.ui.Button(label="방송보기", url=f"https://chzzk.naver.com/live/{channel_id}"))
    elif urls:
        for index, url in enumerate(urls[:MAX_REPLAYS], 1):
            label = "다시보기" if len(urls) == 1 else f"다시보기 {index}"
            view.add_item(discord.ui.Button(label=label, url=url))
    else:
        view.add_item(discord.ui.Button(label="다시보기", url=channel_url, disabled=True))
    view.add_item(discord.ui.Button(label="채널로 가기", url=channel_url))
    return view


def new_state(tracking_id=None):
    return {
        "storage_version": STORAGE_VERSION,
        "tracking_id": tracking_id,
        "last_live": {},
        "last_title": {},
        "last_category": {},
        "last_tags": {},
        "last_live_event_id": {},
        "replay_tracking": {},
        "live_replay_links": {},
        "community_seen_comments": [],
        "community_initialized": False,
    }


def new_config():
    return {
        "storage_version": STORAGE_VERSION,
        "notify_channel": None,
        "NID_AUT": None,
        "NID_SES": None,
        "naver_account_id": None,
        "tracking_id": None,
    }


config = new_config()
state = new_state()
pending_state_save = False


def prepare_storage():
    raw_config = load_json(CONFIG_FILE)
    raw_state = load_json(STATE_FILE)
    upgrade_config = needs_migration(raw_config, VERSION)
    upgrade_state = needs_migration(raw_state, VERSION, is_state=True)
    settings = {**new_config(), **(raw_config or {}), "storage_version": STORAGE_VERSION}
    settings["notify_channel"] = positive_int(settings["notify_channel"])
    for key in ("NID_AUT", "NID_SES", "naver_account_id", "tracking_id"):
        value = settings[key]
        settings[key] = (value.strip() or None) if isinstance(value, str) else None

    pending = settings.pop("pending_state_digest", None)
    saved = raw_state or {}
    has_cookies = bool(settings["NID_AUT"] and settings["NID_SES"])
    # 1.2.10~1.3.0은 계정 ID가 없으므로 함께 저장된 원본 두 파일만 한 쌍으로 간주한다.
    legacy_pair = (upgrade_config and upgrade_state and has_cookies
                   and "tracking_id" not in raw_config and "tracking_id" not in saved)
    if pending:
        if upgrade_state and has_cookies and state_digest(STATE_FILE) == pending:
            legacy_pair = True
        elif not settings["tracking_id"] or settings["tracking_id"] != saved.get("tracking_id"):
            raise ValueError("이전 도중 상태 파일 변경")

    if (upgrade_config or upgrade_state) and not pending:
        folder = backup_files(CONFIG_FILE, STATE_FILE)
        logger.info("[이전] 원본 백업 완료 | %s/%s", folder.parent.name, folder.name)
    if has_cookies and not settings["tracking_id"]:
        settings["tracking_id"] = uuid4().hex
    tracking_id = settings["tracking_id"]
    same_account = tracking_id and tracking_id == saved.get("tracking_id")
    history = new_state(tracking_id)
    if legacy_pair or same_account:
        for key, default in history.items():
            if key not in ("tracking_id", "storage_version") and isinstance(saved.get(key), type(default)):
                history[key] = saved[key]
        if legacy_pair:
            migrate_legacy_state(history)
    elif raw_state and (saved.get("tracking_id") or saved.get("last_live") or saved.get("community_seen_comments")):
        logger.warning("[저장] 계정 추적 ID를 연결할 수 없어 새 기록으로 시작합니다.")

    if legacy_pair and not pending:
        # 설정을 먼저 저장해 두면 중간에 전원이 꺼져도 같은 추적 ID로 재개할 수 있다.
        save_json(CONFIG_FILE, dict(settings, pending_state_digest=state_digest(STATE_FILE)))
    if upgrade_state or raw_state is None:
        save_json(STATE_FILE, history)
    if settings != raw_config:
        save_json(CONFIG_FILE, settings)
    if upgrade_config or upgrade_state or pending:
        logger.info("[이전] %s 변환 완료 | 방송 %d개, 다시보기 %d건, 확인한 글 %d건", VERSION,
                    len(history["last_live"]), len(history["replay_tracking"]), len(history["community_seen_comments"]))
    return settings, history


def initialize_storage():
    global config, state, pending_state_save
    try:
        config, state = prepare_storage()
    except UnsupportedVersion as exc:
        logger.error("[이전] %s 원본 파일을 유지합니다.", exc)
        return False
    except ValueError:
        logger.error("[저장] JSON 형식, 저장 버전 또는 이전 중 변경된 파일을 확인하세요.")
        return False
    except OSError as e:
        logger.error("[저장] 파일 읽기·백업·저장 실패 (%s) | 권한과 디스크 공간을 확인하세요.", type(e).__name__)
        return False
    pending_state_save = False
    return True


def persist_state():
    global pending_state_save
    try:
        save_json(STATE_FILE, state)
    except OSError as exc:
        pending_state_save = True
        logger.error("[저장] 알림 상태 저장 실패, 재시도 예정 (%s)", type(exc).__name__)
    else:
        if pending_state_save:
            logger.info("[저장] 알림 상태 재저장 성공")
        pending_state_save = False


@contextmanager
def handle_notification_errors(kind, item_id):
    try:
        yield
    except Exception as exc:
        hint = " 봇의 채널 권한을 확인하세요." if isinstance(exc, discord.Forbidden) else ""
        logger.error("[%s] 처리 실패 | 대상=%s 오류=%s%s", kind, log_label(item_id), type(exc).__name__, hint)


def as_dict(value):
    return value if isinstance(value, dict) else {}


def embed_text(value, limit):
    text = value if isinstance(value, str) else ""
    encoded = text.encode("utf-16-le", errors="replace")
    if len(encoded) > limit * 2:
        return encoded[:(limit - 1) * 2].decode("utf-16-le", errors="ignore") + "…"
    return text


def media_url(value):
    if (
        isinstance(value, str)
        and value.startswith(("https://", "http://"))
        and len(value) <= 2048
        and not any(char.isspace() for char in value)
    ):
        return value
    return None


# -------------------------
# Discord
# -------------------------

intents = discord.Intents.default()


class CheeeezzkClient(discord.Client):
    async def setup_hook(self):
        global check_task, community_task, replay_task
        get_chzzk_session()
        await identify_saved_account()
        try:
            synced = await tree.sync()
            logger.info("[시작] 슬래시 명령어 %d개 동기화 완료", len(synced))
            command_mentions.clear()
            command_mentions.update({cmd.name: f"</{cmd.name}:{cmd.id}>" for cmd in synced})
        except Exception as e:
            logger.error("[시작] 명령어 동기화 실패 (%s)", type(e).__name__)
        if check_task is None or check_task.done():
            check_task = asyncio.create_task(supervise_loop(check_loop, "라이브"))
        if replay_task is None or replay_task.done():
            replay_task = asyncio.create_task(supervise_loop(replay_loop, "다시보기"))
        if community_task is None or community_task.done():
            community_task = asyncio.create_task(supervise_loop(community_loop, "커뮤니티"))

    async def close(self):
        global session
        tasks = []
        for task in (check_task, community_task, replay_task):
            if task and not task.done():
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if pending_state_save:
            persist_state()
        if session is not None and not session.closed:
            await session.close()
        await super().close()
        logger.info("[종료] 작업 %d개 중지 | 미저장 상태=%s", len(tasks), "있음" if pending_state_save else "없음")


class CheeeezzkCommandTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        command = getattr(getattr(interaction, "command", None), "name", "알 수 없음")
        if interaction.guild_id is not None and isinstance(interaction.user, discord.Member):
            permissions = interaction.user.guild_permissions
            if (
                permissions.manage_channels
                or permissions.manage_guild
                or permissions.administrator
            ):
                logger.debug("[명령어] /%s 실행 허용", command)
                return True

        logger.warning("[명령어] /%s 거절 | 서버 외부 또는 역할 권한 부족", command)
        await interaction.response.send_message(
            "이 명령어는 서버에서 채널 관리하기, 서버 관리하기, 관리자 권한 중 하나가 있어야 사용할 수 있습니다.",
            ephemeral=True,
        )
        return False


client = CheeeezzkClient(intents=intents)
tree = CheeeezzkCommandTree(client)
command_mentions = {}

session = None

# 중복 실행 방지용 백그라운드 작업 참조
check_task = None
community_task = None
replay_task = None
replay_wakeup = asyncio.Event()


def get_chzzk_session():
    global session
    if session is None or session.closed:
        # 각 요청의 Cookie 헤더에 현재 자격 증명을 명시적으로 전달한다.
        session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
    return session


# -------------------------
# 치지직과 네이버 API 요청
# -------------------------

CHZZK_API = "https://api.chzzk.naver.com/service"
ACCOUNT_API = "https://comm-api.game.naver.com/nng_main/v1/user/getUserStatus"


async def fetch_content(url, nid_aut, nid_ses, *, operation):
    """유효한 content만 반환한다. 계정 조회의 HTTP 401은 미로그인으로 처리한다."""
    started = perf_counter()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Accept": "application/json",
        "Referer": "https://chzzk.naver.com/",
        "Origin": "https://game.naver.com" if url == ACCOUNT_API else "https://chzzk.naver.com",
        "Cookie": f"NID_AUT={nid_aut}; NID_SES={nid_ses}",
    }
    try:
        session = get_chzzk_session()
        async with session.get(url, headers=headers, timeout=15, allow_redirects=False) as resp:
            if resp.status == 401 and url == ACCOUNT_API:
                logger.warning("[API] %s HTTP 401 | 로그인 만료 여부 확인 필요", operation)
                return {"loggedIn": False}
            if resp.status != 200:
                logger.warning("[API] %s HTTP %s | %dms", operation, resp.status, elapsed_ms(started))
                return None
            data = await resp.json()
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError) as exc:
        logger.warning("[API] %s 실패 (%s) | %dms", operation, type(exc).__name__, elapsed_ms(started))
        return None

    if not isinstance(data, dict) or data.get("code") != 200 or not isinstance(data.get("content"), dict):
        code = as_dict(data).get("code")
        logger.warning("[API] %s 응답 오류 | code=%s", operation, code if type(code) is int else "형식 오류")
        return None
    logger.debug("[API] %s HTTP 200 | %dms", operation, elapsed_ms(started))
    return data["content"]


async def login_account_info(nid_aut, nid_ses):
    content = await fetch_content(ACCOUNT_API, nid_aut, nid_ses, operation="로그인 확인")
    if content and isinstance(content.get("loggedIn"), bool):
        return content
    return None


def account_id_from(content):
    value = content.get("userIdHash")
    return (value.strip() or None) if isinstance(value, str) else None


async def identify_saved_account():
    """가져온 쿠키가 유효할 때 계정 ID를 기록해 이후 쿠키 갱신에 대비한다."""
    settings = config
    if settings["naver_account_id"] or not (settings["NID_AUT"] and settings["NID_SES"]):
        return
    content = await login_account_info(settings["NID_AUT"], settings["NID_SES"])
    if settings is not config:
        return
    account_id = account_id_from(content) if content and content["loggedIn"] else None
    if account_id and save_bot_config(naver_account_id=account_id):
        logger.info("[로그인] 저장된 로그인 정보에 계정 식별값 연결 완료")
    else:
        logger.warning("[로그인] 계정 식별값 연결 실패 | 쿠키 변경 시 알림 기록이 초기화될 수 있습니다.")


async def fetch_live_detail(channel_id, nid_aut, nid_ses):
    return await fetch_content(f"{CHZZK_API}/v2/channels/{channel_id}/live-detail", nid_aut, nid_ses, operation="방송 상세")


async def fetch_live_followings(nid_aut, nid_ses):
    content = await fetch_content(f"{CHZZK_API}/v1/channels/followings/live", nid_aut, nid_ses, operation="방송 목록")
    if not content or not isinstance(content.get("followingList"), list):
        return None
    page = content.get("page")
    is_complete = page is None or (isinstance(page, dict) and not page.get("next"))
    return content["followingList"], is_complete


async def fetch_community_posts(nid_aut, nid_ses):
    content = await fetch_content(f"{CHZZK_API}/v1/home/following/channel-post", nid_aut, nid_ses, operation="커뮤니티")
    posts = as_dict(content).get("channelPosts")
    return posts if isinstance(posts, list) else None


async def fetch_replay_videos(channel_id, nid_aut, nid_ses):
    url = f"{CHZZK_API}/v1/channels/{channel_id}/videos?sortType=LATEST"
    content = await fetch_content(url, nid_aut, nid_ses, operation="다시보기")
    videos = as_dict(content).get("data")
    if content is not None and not isinstance(videos, list):
        logger.warning("[다시보기] 영상 목록 형식 오류")
    return videos if isinstance(videos, list) else []


# -------------------------
# 체크 루프
# -------------------------

async def check_loop():
    await client.wait_until_ready()
    missing_live_ids = set()
    previous_settings = None
    previous_status = None

    while not client.is_closed():
        loop_start = perf_counter()
        settings = config
        if settings is not previous_settings:
            missing_live_ids.clear()
            previous_settings = settings
        disc_channel = None
        if not settings["notify_channel"]:
            status = "알림 채널 미설정 | /채널설정 필요"
        elif not settings["NID_AUT"] or not settings["NID_SES"]:
            status = "저장된 로그인 정보 없음 | /로그인 필요"
        else:
            disc_channel = client.get_channel(settings["notify_channel"])
            status = "조회 시작" if disc_channel else "알림 채널을 찾을 수 없음 | 채널과 권한 확인 필요"
        if status != previous_status:
            logger.log(logging.INFO if disc_channel else logging.WARNING, "[알림] %s", status)
            previous_status = status
        if disc_channel:
            await poll_live(settings, state, disc_channel, missing_live_ids)

        elapsed = perf_counter() - loop_start
        await asyncio.sleep(max(1, CHECK_INTERVAL - elapsed))


def clear_live_tracking(state, channel_id):
    for key in ("last_live", "last_title", "last_category", "last_tags", "last_live_event_id", "live_replay_links"):
        state[key].pop(channel_id, None)


async def replay_loop():
    await client.wait_until_ready()
    while not client.is_closed():
        replay_wakeup.clear()
        settings = config
        if settings["notify_channel"] and settings["NID_AUT"] and settings["NID_SES"]:
            await poll_replays(settings, state)
        try:
            await asyncio.wait_for(replay_wakeup.wait(), timeout=max(1, CHECK_INTERVAL))
        except asyncio.TimeoutError:
            pass


async def sync_replay_buttons(settings, tracker):
    urls = replay_urls(tracker)
    for target in ("start", "end"):
        if settings is not config:
            return
        message_id = tracker.get("start_message_id" if target == "start" else "message_id")
        channel_id = tracker.get("start_channel_id" if target == "start" else "notify_channel_id")
        applied = f"{target}_urls"
        if not message_id or tracker.get(applied) == urls:
            continue
        label = "시작" if target == "start" else "종료"
        with handle_notification_errors(f"다시보기 {label} 버튼", message_id):
            channel = client.get_channel(channel_id)
            if channel is None:
                logger.warning("[다시보기] %s 알림 채널을 찾지 못함 | 채널=%s", label, channel_id)
                continue
            try:
                message = await channel.fetch_message(message_id)
                if settings is not config:
                    return
                await message.edit(view=build_action_view(tracker["channel_id"], urls=urls))
            except discord.NotFound:
                if settings is not config:
                    return
                logger.warning("[다시보기] %s 메시지 없음 | 수정 중단 | 메시지=%s", label, message_id)
                # 삭제된 메시지 때문에 다른 쪽의 갱신을 중단하지 않는다.
                tracker["start_message_id" if target == "start" else "message_id"] = None
            else:
                if settings is not config:
                    return
                tracker[applied] = urls
                logger.info("[다시보기] %s 알림 버튼 갱신 | 메시지=%s 영상=%d개", label, message_id, len(urls))
            persist_state()


def update_replay_times(record, detail):
    if not detail or detail.get("status") == "OPEN":
        return
    event_id = extract_live_event_key(detail)
    if record.get("event_id") and event_id and event_id != record["event_id"]:
        return
    opened = parse_timestamp_value(detail.get("openDate"))
    same_event = event_id and event_id == record.get("event_id")
    if record.get("open_ts") and opened and record["open_ts"] != opened and not same_event:
        return
    if record.get("next_open_ts") and not same_event:
        return
    record["open_ts"] = opened or record.get("open_ts")
    closed = parse_timestamp_value(detail.get("closeDate"))
    if closed and closed >= (record["open_ts"] or 0):
        record["close_ts"] = closed
        record["event_id"] = record.get("event_id") or event_id


async def poll_replays(settings, state):
    if pending_state_save:
        persist_state()
    cookies = settings["NID_AUT"], settings["NID_SES"]
    now = int(datetime.now().timestamp())
    cache = {}

    async def videos_for(channel_id):
        if channel_id not in cache:
            cache[channel_id] = await fetch_replay_videos(channel_id, *cookies)
        return cache[channel_id]

    tracking = state["replay_tracking"]
    entries = list(tracking.items())
    logger.debug("[다시보기] 종료 방송 %d건 추적 중", len(entries))
    # 이전 편집 실패나 재시작도 포함해 API 응답을 기다리지 않고 저장된 버튼을 먼저 적용한다.
    for key, tracker in entries:
        if settings is not config:
            return
        if not isinstance(tracker, dict):
            continue
        with handle_notification_errors("다시보기 버튼 복구", key):
            migrate_replays(tracker)
            tracker.setdefault("end_urls", replay_urls(tracker))
            await sync_replay_buttons(settings, tracker)

    for key, tracker in entries:
        if settings is not config:
            return
        with handle_notification_errors("다시보기", key):
            tracker = as_dict(tracker)
            expires = tracker.get("expires_at")
            cid = tracker.get("channel_id")
            if not cid or type(expires) not in (int, float):
                tracking.pop(key, None)
                persist_state()
                continue
            if now <= expires:
                logger.debug("[다시보기] 종료 메시지=%s | 영상=%d개 남은 시간=%d초",
                             log_label(key), len(tracker["videos"]), expires - now)
                if not tracker.get("close_ts") and not tracker.get("next_open_ts"):
                    detail = await fetch_live_detail(cid, *cookies)
                    if settings is not config:
                        return
                    update_replay_times(tracker, detail)
                    if tracker.get("close_ts"):
                        persist_state()
                if tracker.get("close_ts") or tracker.get("event_id"):
                    items = await videos_for(cid)
                    if settings is not config:
                        return
                    before = len(tracker["videos"])
                    collect_replays(tracker, items, tracker.get("event_id"), now, ended=True)
                    if len(tracker["videos"]) != before:
                        logger.info("[다시보기] 새 영상 %d개 발견 | 종료 메시지=%s", len(tracker["videos"]) - before, key)
                        persist_state()
                        await sync_replay_buttons(settings, tracker)
            else:
                urls = replay_urls(tracker)
                pending = (
                    (tracker.get("start_message_id") and tracker.get("start_urls") != urls)
                    or (tracker.get("message_id") and tracker.get("end_urls") != urls)
                )
                if not pending or now > expires + REPLAY_WINDOW:
                    logger.log(logging.WARNING if pending else logging.INFO,
                               "[다시보기] 추적 종료 | 메시지=%s 영상=%d개 미완료 편집=%s",
                               key, len(urls), "있음" if pending else "없음")
                    tracking.pop(key, None)
                    persist_state()

    for cid, record in list(state["live_replay_links"].items()):
        if settings is not config:
            return
        with handle_notification_errors("중간 다시보기", cid):
            opened = as_dict(record).get("open_ts")
            if not opened or now < opened + MID_REPLAY_DELAY:
                continue
            items = await videos_for(cid)
            if settings is not config:
                return
            if state["live_replay_links"].get(cid) is not record:
                continue
            migrate_replays(record)
            before = len(record["videos"])
            collect_replays(record, items, state["last_live_event_id"].get(cid), now, ended=False)
            if len(record["videos"]) != before:
                logger.info("[다시보기] 중간 영상 %d개 추가 | 채널=%s", len(record["videos"]) - before, cid)
                persist_state()


async def notify_end(settings, state, disc_channel, cid, detail, next_open_ts=None):
    tracker = as_dict(state["live_replay_links"].get(cid)).copy()
    migrate_replays(tracker)
    tracker.update(
        channel_id=cid,
        event_id=state["last_live_event_id"].get(cid),
        notify_channel_id=disc_channel.id,
        next_open_ts=next_open_ts,
    )
    update_replay_times(tracker, detail)
    channel = as_dict(as_dict(detail).get("channel"))
    name = embed_text(channel.get("channelName"), 200) or tracker.get("channel_name") or "알 수 없음"
    icon = media_url(channel.get("channelImageUrl")) or media_url(tracker.get("channel_icon"))
    opened, closed = tracker.get("open_ts"), tracker.get("close_ts")
    duration = period = "시간 정보 없음"
    if opened and closed:
        hours, remainder = divmod(closed - opened, 3600)
        minutes, seconds = divmod(remainder, 60)
        duration = f"{hours}시간 {minutes}분 {seconds}초"
        period = f"<t:{opened}:t> ~ <t:{closed}:t>"

    url = f"https://chzzk.naver.com/{cid}"
    embed = discord.Embed(
        title=f"{name}님의 방송이 종료되었습니다!",
        url=url,
        description=f"**{name}** 님이 라이브를 종료했습니다!",
        color=16718891,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_author(name=name, url=url, icon_url=icon)
    embed.add_field(name="방송 시간", value=period)
    embed.add_field(name="업타임", value=duration)
    embed.set_footer(text="Cheeeezzk")
    urls = replay_urls(tracker)
    message = await disc_channel.send(embed=embed, view=build_action_view(cid, urls=urls))
    if settings is not config:
        return
    tracker.update(
        message_id=message.id,
        end_urls=urls,
        expires_at=int(datetime.now().timestamp()) + REPLAY_WINDOW,
    )
    state["replay_tracking"][str(message.id)] = tracker
    clear_live_tracking(state, cid)
    persist_state()
    replay_wakeup.set()
    logger.info("[방송] %s 종료 알림 전송 | 방송 길이=%s 메시지=%s 다시보기=%d개 | %d분간 추가 확인",
                log_label(name), duration, message.id, len(urls), REPLAY_WINDOW // 60)


def build_start_embed(channel_id, channel_name, channel_icon, title, category, open_ts, tags, thumbnail):
    embed = discord.Embed(
        title=embed_text(title, 256) or None,
        url=f"https://chzzk.naver.com/live/{channel_id}",
        description=f"**{channel_name}** 님이 라이브 중입니다!",
        color=65441
    )
    embed.set_author(
        name=channel_name,
        url=f"https://chzzk.naver.com/{channel_id}",
        icon_url=channel_icon
    )
    embed.add_field(name="카테고리", value=embed_text(category, 1024), inline=True)
    if open_ts:
        embed.add_field(name="방송 시작 시간", value=f"<t:{open_ts}:t>", inline=True)
    else:
        embed.add_field(name="방송 시작 시간", value="시간 정보 없음", inline=True)
    if tags:
        embed.add_field(name="태그", value=embed_text(", ".join(tags), 1024), inline=False)
    if thumbnail:
        embed.set_image(url=thumbnail)
    embed.set_footer(text="Cheeeezzk")
    embed.timestamp = discord.utils.utcnow()
    return embed


def build_change_embed(channel_id, channel_name, channel_icon, changes):
    embed = discord.Embed(
        title=f"{channel_name}님의 방송 정보가 변경되었습니다!",
        url=f"https://chzzk.naver.com/live/{channel_id}",
        color=16776960
    )
    embed.set_author(name=channel_name, icon_url=channel_icon)

    for name, old, new in changes:
        old_text = embed_text(old, 490) or "없음"
        new_text = embed_text(new, 490) or "없음"
        embed.add_field(
            name=name,
            value=f"```\n이전:\n{old_text}\n현재:\n{new_text}\n```",
            inline=False
        )

    embed.set_footer(text="Cheeeezzk")
    embed.timestamp = discord.utils.utcnow()
    return embed


async def process_live_item(settings, state, disc_channel, item, was_live):
    channel_id = item["channelId"]
    channel = item.get("channel")
    personal_data = channel.get("personalData") if isinstance(channel, dict) else None
    following = personal_data.get("following") if isinstance(personal_data, dict) else None
    notification = following.get("notification") if isinstance(following, dict) else None
    if notification is False:
        logger.debug("[방송] %s 건너뜀 | 치지직 알림 꺼짐", log_label(channel.get("channelName")))
        if was_live:
            clear_live_tracking(state, channel_id)
            persist_state()
        return
    live_info = item.get("liveInfo")
    if notification is not True or not isinstance(live_info, dict):
        logger.debug("[방송] 채널=%s | 알림 설정 또는 방송 정보 누락", log_label(channel_id))
        return

    channel_name = embed_text(channel.get("channelName"), 200) or "알 수 없음"
    channel_icon = media_url(channel.get("channelImageUrl"))
    title = live_info.get("liveTitle")
    category = live_info.get("liveCategoryValue")
    if not isinstance(title, str):
        title = None
    if not isinstance(category, str):
        category = None
    previous_event_key = state["last_live_event_id"].get(channel_id)
    event_key = extract_live_event_key(item)
    new_event = not was_live or bool(event_key and previous_event_key and event_key != previous_event_key)
    old_title = state["last_title"].get(channel_id)
    old_category = state["last_category"].get(channel_id)
    old_tags = state["last_tags"].get(channel_id)
    old_tags = [tag for tag in old_tags if isinstance(tag, str)] if isinstance(old_tags, list) else []

    title_changed = title is not None and title != old_title
    category_changed = "liveCategoryValue" in live_info and (category or "없음") != old_category
    detail = None
    record = as_dict(state["live_replay_links"].get(channel_id))
    now = int(datetime.now().timestamp())
    last_check = parse_timestamp_value(record.get("tags_checked_at")) or 0
    check_tags = not isinstance(live_info.get("tags"), list) and now - last_check >= TAG_CHECK_INTERVAL
    if new_event or event_key is None or title_changed or category_changed or not record.get("open_ts") or check_tags:
        detail = await fetch_live_detail(channel_id, settings["NID_AUT"], settings["NID_SES"])
        if settings is not config:
            return
        detail_event_key = extract_live_event_key(detail)
        if detail and (
            detail.get("status") == "CLOSE"
            or (event_key and detail_event_key and event_key != detail_event_key)
        ):
            detail = None
        elif event_key is None and detail_event_key:
            event_key = detail_event_key
            new_event = not was_live or bool(previous_event_key and event_key != previous_event_key)

    if title is None and not new_event:
        title = old_title
    if "liveCategoryValue" not in live_info and not new_event:
        category = old_category
    category = category or "없음"

    raw_tags = as_dict(detail).get("tags")
    if not isinstance(raw_tags, list):
        raw_tags = live_info.get("tags")
    tags = [] if new_event else old_tags
    if isinstance(raw_tags, list):
        tags = [tag for tag in raw_tags if isinstance(tag, str)]

    if new_event:
        thumbnail = None
        open_ts = parse_timestamp_value(live_info.get("openDate"))
        if detail:
            thumbnail = media_url(detail.get("liveImageUrl"))
            thumbnail = thumbnail.replace("{type}", "720") if isinstance(thumbnail, str) else None
            open_date_str = detail.get("openDate")
            if open_date_str:
                open_ts = to_unix_kst(open_date_str) or open_ts

        # 종료를 확인하기 전에 새 방송 ID가 보이면 이전 알림도 마무리한다.
        if was_live:
            await notify_end(settings, state, disc_channel, channel_id, None,
                             open_ts or int(datetime.now().timestamp()))
            if settings is not config:
                return

        embed = build_start_embed(channel_id, channel_name, channel_icon, title, category, open_ts, tags, thumbnail)
        start_message = await disc_channel.send(embed=embed, view=build_action_view(channel_id, live=True))
        if settings is not config:
            return

        state["live_replay_links"][channel_id] = {
            "start_message_id": start_message.id,
            "start_channel_id": disc_channel.id,
            "channel_name": channel_name,
            "channel_icon": channel_icon,
            "open_ts": open_ts,
            "videos": {},
            "tags_checked_at": now if detail else 0,
        }
        for tracker in state["replay_tracking"].values():
            if as_dict(tracker).get("channel_id") == channel_id and not tracker.get("next_open_ts"):
                tracker["next_open_ts"] = open_ts or int(datetime.now().timestamp())
        state["last_live"][channel_id] = True
        state["last_title"][channel_id] = title
        state["last_category"][channel_id] = category
        state["last_tags"][channel_id] = tags
        if event_key:
            state["last_live_event_id"][channel_id] = event_key
        else:
            state["last_live_event_id"].pop(channel_id, None)
        persist_state()
        logger.info("[방송] %s 시작 알림 전송 | 카테고리=%s 태그=%d개 메시지=%s",
                    log_label(channel_name), log_label(category), len(tags), start_message.id)
        return

    # 방송 정보 변경
    live_replay_links = state["live_replay_links"]
    channel_replay_state = record.copy()
    if check_tags or title_changed or category_changed:
        channel_replay_state["tags_checked_at"] = now if detail else 0
    if detail and detail.get("openDate"):
        parsed_open_ts = to_unix_kst(detail.get("openDate"))
        if parsed_open_ts is not None:
            channel_replay_state["open_ts"] = parsed_open_ts
    tags_changed = sorted(old_tags) != sorted(tags)

    changes = []
    if title != old_title:
        changes.append(("제목", old_title, title))
    if category != old_category:
        changes.append(("카테고리", old_category, category))
    if tags_changed:
        changes.append(("태그", ", ".join(old_tags), ", ".join(tags)))

    if changes:
        embed = build_change_embed(channel_id, channel_name, channel_icon, changes)
        await disc_channel.send(embed=embed)
        if settings is not config:
            return

    replay_changed = channel_replay_state != live_replay_links.get(channel_id, {})
    if replay_changed:
        live_replay_links[channel_id] = channel_replay_state
    if event_key and event_key != previous_event_key:
        state["last_live_event_id"][channel_id] = event_key
    if changes:
        state["last_title"][channel_id] = title
        state["last_category"][channel_id] = category
        state["last_tags"][channel_id] = tags
    if changes or replay_changed or (event_key and event_key != previous_event_key):
        persist_state()
    if changes:
        logger.info("[방송] %s 변경 알림 전송 | 항목=%s", log_label(channel_name),
                    ", ".join(name for name, _, _ in changes))


async def poll_live(settings, state, disc_channel, missing_live_ids):
    if pending_state_save:
        persist_state()
    cookies = settings["NID_AUT"], settings["NID_SES"]
    started = perf_counter()
    live_result = await fetch_live_followings(*cookies)
    if settings is not config:
        return
    if live_result is None:
        logger.warning("[방송] 목록 조회 실패 | 종료 판정 보류, 다음 회차에 재조회")
        missing_live_ids.clear()
        return
    live_list, snapshot_complete = live_result

    previous_live_ids = {cid for cid, live in state["last_live"].items() if live}

    current_live_ids = set()

    for item in live_list:
        channel_id = item.get("channelId") if isinstance(item, dict) else None
        if not isinstance(channel_id, str) or not channel_id:
            snapshot_complete = False
            continue
        if channel_id in current_live_ids:
            continue
        # 부가 정보가 빠져도 목록에 있으면 종료로 판정하지 않는다.
        current_live_ids.add(channel_id)

        if settings is not config:
            return
        with handle_notification_errors("방송", channel_id):
            await process_live_item(settings, state, disc_channel, item, channel_id in previous_live_ids)

    # 완전한 응답 두 회 연속에서 빠진 채널만 종료 후보로 삼는다.
    if settings is not config:
        return
    if not snapshot_complete:
        logger.warning("[방송] 불완전한 목록 | 이번 회차 종료 판정 보류")
    absent_ids = previous_live_ids - current_live_ids if snapshot_complete else set()
    ended_streams = missing_live_ids & absent_ids
    for cid in absent_ids - missing_live_ids:
        logger.debug("[방송] 채널=%s 목록에서 첫 누락 | 다음 정상 조회까지 종료 보류", log_label(cid))
    missing_live_ids.clear()
    missing_live_ids.update(absent_ids)

    for channel_id in ended_streams:
        if settings is not config:
            return
        with handle_notification_errors("방송 종료", channel_id):
            detail = await fetch_live_detail(channel_id, *cookies)
            if settings is not config:
                return
            if detail and detail.get("status") == "OPEN":
                logger.debug("[방송] 채널=%s 상세 조회 결과 방송 중 | 종료 보류", log_label(channel_id))
                continue
            previous = state["last_live_event_id"].get(channel_id)
            event = extract_live_event_key(detail)
            if previous and event and previous != event:
                detail = None
            await notify_end(settings, state, disc_channel, channel_id, detail)
            missing_live_ids.discard(channel_id)

    if settings is config:
        logger.info("[방송] 목록 %d개 | 추적 %d개 | 종료 확인 대기 %d개 | %dms",
                    len(current_live_ids), len(state["last_live"]), len(missing_live_ids), elapsed_ms(started))


async def community_loop():
    await client.wait_until_ready()

    while not client.is_closed():
        settings = config
        if settings["notify_channel"] and settings["NID_AUT"] and settings["NID_SES"]:
            disc_channel = client.get_channel(settings["notify_channel"])
            if disc_channel:
                await poll_community(settings, state, disc_channel)

        await asyncio.sleep(CM_CHECK_INTERVAL)


def parse_community_timestamp(value):
    """작성 시각의 숫자형 달력 날짜와 Unix 시간을 자릿수로 구분한다."""
    if isinstance(value, float):
        if not math.isfinite(value) or abs(value) >= 10**17:
            return None
        value = int(value)
    if type(value) is int:
        if not 0 < value < 10**17:
            return None
        value = str(value)
    if not isinstance(value, str):
        return None

    raw = value.strip()
    if raw.isascii() and raw.isdigit():
        if len(raw) in (12, 14, 17):
            # YYYYMMDDHHMM[SS[sss]]는 한국 시각이다. Discord는 초 단위만 사용한다.
            digits = raw[:14] if len(raw) >= 14 else raw + "00"
            try:
                dt = datetime.strptime(digits, "%Y%m%d%H%M%S")
                timestamp = int(dt.replace(tzinfo=kst).timestamp())
            except (ValueError, OverflowError, OSError):
                return None
        elif len(raw) in (10, 13):
            timestamp = int(raw[:10])
        else:
            return None
    elif ":" in raw:
        timestamp = parse_timestamp_value(raw)
    else:
        return None

    # 잘못된 기본값이나 먼 미래의 시각을 알림에 표시하지 않는다.
    if timestamp is None or not 1_000_000_000 <= timestamp <= datetime.now().timestamp() + 300:
        return None
    return timestamp


async def poll_community(settings, state, disc_channel):
    if pending_state_save:
        persist_state()
    started = perf_counter()
    community_posts = await fetch_community_posts(settings["NID_AUT"], settings["NID_SES"])
    if settings is not config:
        return
    if community_posts is None:
        logger.warning("[커뮤니티] 목록 조회 실패 | 기존 기록 유지, 다음 회차에 재조회")
        return

    seen = state["community_seen_comments"]
    seen_ids = {str(key).strip() for key in seen if type(key) in (int, str)}
    new_comments = []
    for item in community_posts:
        comment = as_dict(as_dict(item).get("comment"))
        raw_id = comment.get("commentId")
        if type(raw_id) not in (int, str) or not raw_id:
            continue
        comment_id = str(raw_id).strip()
        if not comment_id or comment_id in seen_ids:
            continue
        seen_ids.add(comment_id)
        timestamp = parse_community_timestamp(comment.get("createdDate"))
        new_comments.append((timestamp, comment_id, item))

    # 동률과 시각 미상 글은 기존 최신순 응답의 역순을 유지한다.
    new_comments.reverse()
    new_comments.sort(key=lambda entry: (entry[0] is None, entry[0] or 0))
    if not state["community_initialized"]:
        if not seen and community_posts and not new_comments:
            logger.warning("[커뮤니티] 유효한 글 ID 없음 | 초기 목록 확정 보류")
            return
        state["community_initialized"] = True
        if not seen:
            state["community_seen_comments"] = [entry[1] for entry in new_comments[-5000:]]
            logger.info("[커뮤니티] 첫 조회 | 기존 글 %d건을 알림 없이 등록", len(state["community_seen_comments"]))
            persist_state()
            return
        persist_state()  # 기존 전송 기록이 있으면 업그레이드 중 받은 글도 알린다.

    sent = 0
    for timestamp, comment_id, item in new_comments:
        if settings is not config:
            return
        with handle_notification_errors("커뮤니티", comment_id):
            comment = item.get("comment", {})
            user = as_dict(item.get("user"))
            content = comment.get("content", "")
            nickname = embed_text(user.get("userNickname"), 200) or "알 수 없음"
            profile_image = media_url(user.get("profileImageUrl"))
            author_url = media_url(user.get("profileUrl")) or media_url(as_dict(item.get("channel")).get("channelUrl"))
            object_id = comment.get("objectId")
            image_url = None
            attaches = comment.get("attaches")
            if isinstance(attaches, list) and attaches:
                first_attach = as_dict(attaches[0])
                image_url = first_attach.get("attachValue") or first_attach.get("value") or first_attach.get("url")

            # 기존 필드들로 폴백
            image_url = image_url or comment.get("imageUrl") or comment.get("image") or item.get("imageUrl") or item.get("image")

            embed = discord.Embed(
                title=f"커뮤니티 알림 - {nickname}",
                description=embed_text(content, 4096) or "(내용 없음)",
                color=3447003
            )
            if author_url:
                embed.set_author(name=nickname, icon_url=profile_image, url=author_url)
            else:
                embed.set_author(name=nickname, icon_url=profile_image)
            if timestamp is not None:
                embed.add_field(name="작성시간", value=f"<t:{timestamp}:t>", inline=True)
            if media_url(image_url):
                embed.set_image(url=image_url)
            if object_id:
                embed.url = f"https://chzzk.naver.com/{object_id}/community/detail/{comment_id}"
            embed.set_footer(text="Cheeeezzk")
            embed.timestamp = discord.utils.utcnow()

            await disc_channel.send(embed=embed)
            if settings is not config:
                return

            state["community_seen_comments"].append(comment_id)
            state["community_seen_comments"] = state["community_seen_comments"][-5000:]
            persist_state()
            sent += 1
            created = datetime.fromtimestamp(timestamp, kst).strftime(LOG_TIME_FORMAT) if timestamp else "확인 불가"
            logger.info("[커뮤니티] %s 새 글 전송 | 글 ID=%s 작성=%s",
                        log_label(nickname), log_label(comment_id), created)

    if settings is config:
        logger.info("[커뮤니티] 조회 %d건 | 신규 %d건 | 전송 %d건 | 실패 %d건 | %dms",
                    len(community_posts), len(new_comments), sent, len(new_comments) - sent, elapsed_ms(started))


# -------------------------
# 명령어
# -------------------------

def save_bot_config(**changes):
    global config, state
    updated_config = {**config, **changes}
    try:
        save_json(CONFIG_FILE, updated_config)
    except OSError as e:
        logger.error("[저장] 봇 설정 저장 실패 (%s)", type(e).__name__)
        return False

    if config["tracking_id"] != updated_config["tracking_id"]:
        state = new_state(updated_config["tracking_id"])
    # 조회 중인 작업은 객체가 교체된 것을 확인하고 이전 결과 처리를 중단한다.
    config = updated_config
    return True


def save_login_cookies(nid_aut, nid_ses, naver_account_id=None):
    if nid_aut is None and nid_ses is None:
        return save_bot_config(NID_AUT=None, NID_SES=None)

    current_account_id = config["naver_account_id"]
    if current_account_id and naver_account_id:
        same_account = naver_account_id == current_account_id
    else:
        same_account = (nid_aut, nid_ses) == (config["NID_AUT"], config["NID_SES"])

    tracking_id = config["tracking_id"] if same_account else None
    return save_bot_config(
        NID_AUT=nid_aut,
        NID_SES=nid_ses,
        naver_account_id=naver_account_id or (current_account_id if same_account else None),
        tracking_id=tracking_id or uuid4().hex,
    )


@tree.command(name="채널설정", description="현재 채널을 알림 채널로 설정합니다.")
async def setchannel(interaction: discord.Interaction):
    channel = interaction.channel
    member = interaction.guild.me if interaction.guild else None
    if not isinstance(channel, discord.abc.Messageable) or not hasattr(channel, "permissions_for") or member is None:
        await interaction.response.send_message("메시지를 보낼 수 있는 서버 채널에서 실행해 주세요.", ephemeral=True)
        return
    permissions = channel.permissions_for(member)
    can_send = permissions.send_messages_in_threads if isinstance(channel, discord.Thread) else permissions.send_messages
    required = {
        "채널 보기": permissions.view_channel,
        "스레드에서 메시지 보내기" if isinstance(channel, discord.Thread) else "메시지 보내기": can_send,
        "링크 임베드": permissions.embed_links,
    }
    missing = [name for name, granted in required.items() if not granted]
    if missing:
        logger.warning("[설정] 채널 지정 실패 | 부족한 권한=%s", ", ".join(missing))
        await interaction.response.send_message(
            f"이 채널에서 봇에 다음 권한을 주세요. {', '.join(missing)}", ephemeral=True
        )
        return
    if config["notify_channel"] != interaction.channel_id and not save_bot_config(notify_channel=interaction.channel_id):
        await interaction.response.send_message("알림 채널을 저장하지 못했습니다. 봇의 파일 권한을 확인해 주세요.", ephemeral=True)
        return
    logger.info("[설정] 알림 채널 지정 완료 | 채널=%s", interaction.channel_id)
    message = "현재 채널을 알림 채널로 설정했습니다."
    if not permissions.read_message_history:
        logger.warning("[설정] 메시지 기록 보기 권한 없음 | 다시보기 버튼 갱신 불가")
        message += "\n다시보기 버튼을 갱신하려면 봇에 메시지 기록 보기 권한도 주세요."
    await interaction.response.send_message(message, ephemeral=True)


@tree.command(name="로그인", description="네이버 로그인 쿠키를 확인하고 저장합니다.")
async def login(interaction: discord.Interaction, nid_aut: str, nid_ses: str):
    settings = config
    await interaction.response.defer(ephemeral=True)
    nid_aut = nid_aut.strip()
    nid_ses = nid_ses.strip()
    if not nid_aut or not nid_ses:
        await interaction.followup.send("네이버 쿠키 두 값을 모두 입력해 주세요.", ephemeral=True)
        return

    content = await login_account_info(nid_aut, nid_ses)
    if settings is not config:
        await interaction.followup.send("조회 중에 봇 설정이 바뀌었습니다. 로그인 명령을 다시 실행해 주세요.", ephemeral=True)
        return
    if content is None:
        logger.warning("[로그인] 계정 조회 불가 | 기존 설정 유지")
        await interaction.followup.send(
            "네이버 계정 상태를 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.",
            ephemeral=True,
        )
        return
    if not content["loggedIn"]:
        logger.warning("[로그인] 네이버 로그인 상태 확인 실패 | 쿠키 만료 여부 확인 필요")
        await interaction.followup.send("네이버에서 로그인 상태를 확인하지 못했습니다. 쿠키를 확인해 주세요.", ephemeral=True)
        return
    naver_account_id = account_id_from(content)
    if not save_login_cookies(nid_aut, nid_ses, naver_account_id):
        await interaction.followup.send("로그인 설정을 저장하지 못했습니다. 봇의 파일 권한을 확인해 주세요.", ephemeral=True)
        return

    mode = "기록 유지" if config["tracking_id"] == settings["tracking_id"] else "새 계정 추적 시작"
    logger.info("[로그인] 인증 성공 | %s", mode)
    await interaction.followup.send(
        "로그인이 완료되었습니다.\n이제부터 팔로우 방송을 확인하여 알림을 보내줍니다.",
        ephemeral=True
    )


@tree.command(name="정보", description="로그인 정보와 현재 디스코드 봇의 버전을 확인합니다.")
async def info(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    settings = config
    content = None
    status = "로그인되지 않음"
    if settings["NID_AUT"] and settings["NID_SES"]:
        content = await login_account_info(settings["NID_AUT"], settings["NID_SES"])
        if settings is not config:
            await interaction.followup.send("조회 중에 봇 설정이 바뀌었습니다. 정보 명령을 다시 실행해 주세요.", ephemeral=True)
            return
        if content is None:
            status = "계정 상태 확인 실패\n(잠시 후 다시 시도해 주세요)"
        elif content["loggedIn"]:
            status = "로그인됨"
        else:
            status = "로그인되지 않음\n(쿠키가 만료되었을 수 있습니다)"

    logged_in = content and content["loggedIn"]
    embed = discord.Embed(title="Cheeeezzk 정보", color=65441 if logged_in else 16718891)
    embed.add_field(name="로그인 상태", value=status, inline=False)
    if logged_in:
        nickname = embed_text(content.get("nickname"), 1024) or "알 수 없음"
        embed.add_field(name="닉네임", value=nickname, inline=False)
        profile_image = media_url(content.get("profileImageUrl"))
        if profile_image:
            embed.set_thumbnail(url=profile_image)
    embed.add_field(name="버전", value=VERSION, inline=False)
    embed.set_footer(text="Cheeeezzk")
    await interaction.followup.send(embed=embed, ephemeral=True)


@tree.command(name="로그아웃", description="저장한 쿠키를 지우고 알림을 중지합니다.")
async def logout(interaction: discord.Interaction):
    if not save_login_cookies(None, None):
        await interaction.response.send_message("로그아웃 설정을 저장하지 못했습니다. 봇의 파일 권한을 확인해 주세요.", ephemeral=True)
        return
    logger.info("[로그아웃] 쿠키 삭제 완료 | 알림 조회 중지")
    await interaction.response.send_message("로그아웃이 완료되었습니다.\n다시 로그인을 하기 전까지 알림이 전송되지 않습니다.", ephemeral=True)


@tree.command(name="도움말", description="명령어들의 자세한 사용법을 알려줍니다.")
async def show_help(interaction: discord.Interaction):
    lines = [
        "### Cheeeezzk 디스코드 봇 명령어 사용법",
        "서버 역할에 채널 관리하기, 서버 관리하기, 관리자 권한 중 하나가 필요합니다.",
        "",
    ]
    for command in tree.get_commands():
        mention = command_mentions.get(command.name, f"`/{command.name}`")
        lines.append(f"{mention} — {command.description}")
        if command.name == "로그인":
            lines.extend([
                "1. 치지직에 로그인하고 F12로 개발자 도구를 엽니다.",
                "2. Application → Cookies에서 치지직 사이트를 선택합니다.",
                "3. NID_AUT와 NID_SES를 본인이 운영하는 봇의 로그인 명령에만 입력하세요.",
            ])
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


async def supervise_loop(loop_factory, name):
    """루프 예외를 기록하고 task가 끝나면 지연 후 재시작합니다."""
    while not client.is_closed():
        try:
            await loop_factory()
            if not client.is_closed():
                logger.warning("[%s] 작업 종료 | 5초 후 재시작", name)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("[%s] 작업 오류 (%s) | 5초 후 재시작", name, type(e).__name__)
        await asyncio.sleep(5)


@client.event
async def on_ready():
    logger.info("[연결] Logged in as %s | 서버 %d개", log_label(client.user), len(client.guilds))


def read_interval(name, default):
    try:
        seconds = int(os.getenv(name, str(default)))
    except ValueError:
        seconds = 0
    if seconds < 1:
        raise ValueError(f"{name}에는 1 이상의 정수(초)를 입력해 주세요.")
    return seconds


def main():
    global CHECK_INTERVAL, CM_CHECK_INTERVAL
    load_dotenv()
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token or token == "여기에_디스코드_봇_토큰":
        raise SystemExit(".env에 DISCORD_TOKEN을 설정해 주세요.")
    try:
        CHECK_INTERVAL = read_interval("CHECK_INTERVAL", DEFAULT_CHECK_INTERVAL)
        CM_CHECK_INTERVAL = read_interval("CM_CHECK_INTERVAL", DEFAULT_CM_CHECK_INTERVAL)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    if level not in LOG_LEVELS:
        raise SystemExit("LOG_LEVEL은 DEBUG, INFO, WARNING, ERROR 중 하나로 설정해 주세요.")
    logger.setLevel(LOG_LEVELS[level])
    logger.info("[시작] %s | 방송·다시보기 %d초, 커뮤니티 %d초 | 로그=%s",
                VERSION, CHECK_INTERVAL, CM_CHECK_INTERVAL, level)
    if not initialize_storage():
        raise SystemExit("설정과 알림 기록을 불러오지 못해 봇 시작을 중단합니다.")
    logger.info("[시작] 저장된 쿠키=%s | 알림 채널=%s | 방송 %d개, 다시보기 %d건, 확인한 글 %d건",
                "있음" if config["NID_AUT"] and config["NID_SES"] else "없음",
                config["notify_channel"] or "미설정", len(state["last_live"]),
                len(state["replay_tracking"]), len(state["community_seen_comments"]))
    # DEBUG에서도 discord.py의 HTTP 요청 본문이나 헤더는 기록하지 않는다.
    client.run(token, log_formatter=KSTFormatter(LOG_FORMAT), log_level=max(logging.INFO, logger.level))


if __name__ == "__main__":
    main()
