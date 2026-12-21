"""dev_version_V1.2.10부터 Main_V1.3.0.1까지 사용한 저장 형식을 이전한다."""

import hashlib
from pathlib import Path
import re
import shutil
import tempfile
import time


MIN_VERSION = (1, 2, 10)


class UnsupportedVersion(ValueError):
    pass


def version_numbers(label):
    """Main_V1.3.0.1, dev_version 등의 표시명에서 버전 부분만 추출한다."""
    match = re.search(r"[0-9]+(?:\.[0-9]+)+", label) if isinstance(label, str) else None
    if not match:
        raise UnsupportedVersion("저장 버전에서 숫자와 점으로 된 버전 번호를 찾지 못했습니다.")
    parts = tuple(int(part) for part in match[0].split("."))
    return parts + (0,) * (3 - len(parts))


def needs_migration(data, current, *, is_state=False):
    if data is None:
        return False
    for key in ("storage_version", "VERSION", "version"):
        if key in data:
            source = version_numbers(data[key])
            target = version_numbers(current)
            length = max(len(source), len(target))
            source += (0,) * (length - len(source))
            target += (0,) * (length - len(target))
            if source < MIN_VERSION or source > target:
                raise UnsupportedVersion("1.2.10 미만 또는 현재 봇보다 새로운 저장 버전입니다.")
            return source < target
    # 1.2.10에서 live_replay_links가 추가됐다. Git에 동봉된 빈 파일은
    # 첫 저장 전까지 네 개의 빈 딕셔너리만 있어 예외로 허용한다.
    if is_state and data and "live_replay_links" not in data and "tracking_id" not in data:
        template = {"last_live", "last_title", "last_category", "last_tags"}
        if not data.keys() <= template or any(value != {} for value in data.values()):
            raise UnsupportedVersion("state.json에서 1.2.10 이상의 저장 형식을 확인할 수 없습니다.")
    return True


def backup_files(config_file, state_file):
    root = Path(config_file).parent / ".migration-backups"
    root.mkdir(mode=0o700, exist_ok=True)
    folder = Path(tempfile.mkdtemp(dir=root, prefix=time.strftime("%Y%m%d-%H%M%S-")))
    for path in (Path(config_file), Path(state_file)):
        if path.exists():
            shutil.copyfile(path, folder / path.name)
    return folder


def state_digest(path):
    # 두 파일 교체 사이에 중단되면 백업 당시와 동일한 상태 파일만 다시 연결한다.
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def positive_int(value):
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        return int(value) or None
    return None


def migrate_replays(record):
    """구버전이 저장한 실제 영상 링크만 사용한다. seen_video_ids에는 이전 방송도 섞인다."""
    if isinstance(record.get("videos"), dict):
        return
    videos = {}
    urls = record.get("replay_urls")
    urls = urls if isinstance(urls, list) else []
    for url in (record.get("mid_replay_url"), *urls, record.get("replay_url")):
        if isinstance(url, str):
            match = re.fullmatch(r"https://chzzk\.naver\.com/video/([0-9]+)", url)
            if match and match[1].strip("0"):
                videos.setdefault(match[1], len(videos))
    record["videos"] = videos


def migrate_tracker(record, now):
    if not isinstance(record, dict):
        return None
    expires = positive_int(record.get("expires_at"))
    message = positive_int(record.get("message_id"))
    if not expires or expires < now or not message:
        return None
    cid = record.get("channel_id")
    destination = positive_int(record.get("notify_channel_id"))
    if not destination or not isinstance(cid, str) or not cid:
        return None
    migrate_replays(record)
    tracker = dict(channel_id=cid, notify_channel_id=destination, message_id=message,
                   expires_at=expires, open_ts=positive_int(record.get("open_ts")),
                   close_ts=positive_int(record.get("close_ts")), videos=record["videos"])
    return tracker


def migrate_legacy_state(state):
    """진행 중인 방송과 갱신 가능한 종료 메시지, 확인한 글을 이어받는다."""
    live = {cid: True for cid, active in state["last_live"].items() if active is True and cid}
    state["last_live"] = live
    for key in ("last_title", "last_category", "last_tags", "last_live_event_id", "live_replay_links"):
        state[key] = {cid: value for cid, value in state[key].items() if cid in live}
    for cid in live:
        event = state["last_live_event_id"].pop(cid, None)
        if type(event) in (str, int) and str(event).strip():
            state["last_live_event_id"][cid] = str(event).strip()
        record = state["live_replay_links"].get(cid)
        if isinstance(record, dict):
            record["open_ts"] = positive_int(record.get("open_ts"))
            migrate_replays(record)
        else:
            state["live_replay_links"].pop(cid, None)

    now = int(time.time())
    trackers = {}
    for key, record in state["replay_tracking"].items():
        tracker = migrate_tracker(record, now)
        if tracker:
            trackers[key] = tracker
    state["replay_tracking"] = trackers
    seen = [str(key).strip() for key in state["community_seen_comments"]
            if type(key) in (str, int) and key and str(key).strip()]
    state["community_seen_comments"] = list(dict.fromkeys(seen))[-5000:]
    state["community_initialized"] = bool(seen) or state["community_initialized"]
