#!/usr/bin/env python3
"""
claude-usage ― Claude Code 토큰 사용량 대시보드 (단일 파일)

이 파일 하나만 있으면 된다. 설치할 것도, 서버도, 계정도 필요 없다.

    python3 claude-usage.py

브라우저가 열리면서 이 PC의 Claude Code 사용량이 바로 보인다.
페이지를 열 때마다 ~/.claude/projects 를 다시 읽으므로 갱신 작업이 따로 없다.

다른 PC·서버 것도 같이 보고 싶으면, 그 머신에서 한 줄만 실행한다.

    python3 claude-usage.py --push http://<이-PC-주소>:8787 --machine "빌드-서버"

네트워크가 닿지 않으면 공유 폴더를 대신 쓴다.

    # 다른 머신에서
    python3 claude-usage.py --export ~/Dropbox/claude-usage/server.json
    # 이 PC에서
    python3 claude-usage.py --watch ~/Dropbox/claude-usage

주의: 토큰 수치는 Claude Code가 로컬 트랜스크립트에 기록한 값이다.
Anthropic 청구 기준 수치가 아니며, 구독 한도와도 직접 대응하지 않는다.
"""

import sys as _sys
if _sys.version_info < (3, 6):
    raise SystemExit(
        "Python 3.6 이상이 필요합니다. 현재: %s\n"
        "  다른 버전이 깔려 있으면 그것으로 실행해 보세요 (예: python3.8 claude-usage.py ...)"
        % _sys.version.split()[0]
    )

import hashlib
import json
import math
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA_VERSION = 2

# Claude Code가 usage를 기록하는 필드들
LEGACY_USAGE_FIELDS = (
    (("input_tokens",), "i"),
    (("output_tokens",), "o"),
    (("cache_creation_input_tokens",), "cw"),
    (("cache_read_input_tokens",), "cr"),
)
USAGE_FIELDS = LEGACY_USAGE_FIELDS + (
    (("cache_creation", "ephemeral_1h_input_tokens"), "cw1"),
    (("cache_creation", "ephemeral_5m_input_tokens"), "cw5"),
    (("output_tokens_details", "thinking_tokens"), "th"),
)
BUCKET_KEYS = ("i", "o", "cw", "cr", "cw1", "cw5", "th", "m")
PLAN_FIELDS = (
    "organizationType", "organizationRateLimitTier", "hasExtraUsageEnabled",
    "seatTier", "userRateLimitTier", "billingType",
)

# 집계에서 제외할 model 값
SKIP_MODELS = {"<synthetic>", "synthetic", None, ""}


# ---------------------------------------------------------------- helpers


def local_tz():
    """시스템 로컬 타임존 (IANA 이름을 알아낼 수 있으면 그것, 아니면 UTC offset)."""
    name = os.environ.get("TZ")
    if not name:
        tzpath = Path("/etc/localtime")
        try:
            if tzpath.is_symlink():
                p = os.readlink(tzpath)
                if "zoneinfo/" in p:
                    name = p.split("zoneinfo/", 1)[1]
        except OSError:
            pass
    if not name:
        name = time.tzname[0] if time.tzname else "UTC"
    return name


_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d{1,6})\d*)?(Z|z|[+-]\d{2}:?\d{2})?$"
)


def parse_ts(raw):
    """ISO8601 (Z / 오프셋 포함) → aware datetime. 실패 시 None.

    표준 ISO 파서는 3.7+ 이라 직접 파싱한다 (3.6 호환).
    """
    if not raw or not isinstance(raw, str):
        return None
    m = _ISO_RE.match(raw.strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss, frac, tz = m.groups()
    micro = int((frac or "0").ljust(6, "0"))
    try:
        if tz in (None, "", "Z", "z"):
            off = timezone.utc
        else:
            digits = tz[1:].replace(":", "")
            delta = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4]))
            off = timezone(-delta if tz[0] == "-" else delta)   # ±24시간 이상이면 ValueError
        return datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss), micro, off)
    except ValueError:
        return None


def decode_project(dirname):
    """
    ~/.claude/projects/ 하위 디렉터리 이름은 프로젝트 절대경로를 인코딩한 것이다.
    (예: -home-user-work-myapp) 마지막 세그먼트만 프로젝트 이름으로 쓴다.
    """
    if not dirname:
        return "unknown"
    cleaned = dirname.strip("-")
    parts = [p for p in cleaned.split("-") if p]
    return parts[-1] if parts else dirname


# 수집 JSON 에 필드를 더하거나 수집 규칙을 바꾸면 올린다. 대시보드가 옛 수집기를 쓰는 머신을 짚는 데 쓴다.
COLLECTOR_VERSION = "2026-12-14"

_CWD_RE = re.compile(r'"cwd"\s*:\s*"((?:[^"\\]|\\.)*)"')
_FIRST_CWD = {}


def first_cwd(path):
    """파일 앞 20줄의 첫 cwd. 트랜스크립트는 뒤에만 덧붙으니 파일마다 한 번만 읽고 기억한다."""
    key = str(path)
    if key not in _FIRST_CWD:
        found = None
        try:
            with open(key, "r", encoding="utf-8", errors="replace") as fh:
                for _, line in zip(range(20), fh):
                    m = _CWD_RE.search(line)
                    if m:
                        try:
                            found = json.loads('"%s"' % m.group(1))
                        except ValueError:
                            found = None
                        break
        except OSError:
            return None
        _FIRST_CWD[key] = found
    return _FIRST_CWD[key]


def project_name(root, dirname):
    """
    폴더 이름의 경로 인코딩은 '-'·'_'·한글을 구분하지 못하고, 원격(SSH) 세션 폴더는 UUID 뿐이다.
    폴더 안 각 세션 파일의 첫 cwd 중 가장 짧은 경로의 마지막 조각을 쓰고, cwd 가 없으면 폴더 이름으로 돌아간다.
    """
    names = []
    folder = Path(root, dirname) if dirname else None
    if folder is not None and folder.is_dir():
        # ponytail: 파일마다 첫 cwd 만 본다. 서로 다른 경로의 끝 이름이 같으면 한 프로젝트로 합쳐진다
        for path in sorted(folder.glob("*.jsonl")):
            cwd = first_cwd(path)
            if not cwd:
                continue
            cwd = re.split(r"[\\/]\.claude[\\/]worktrees[\\/]", cwd)[0]
            parts = [p for p in re.split(r"[\\/]", cwd) if p]
            if parts:
                names.append((len(parts), parts[-1]))
    return min(names)[1] if names else decode_project(dirname)


def machine_identity(label):
    host = socket.gethostname()
    lbl = label or host
    raw = f"{host}|{platform.system()}|{platform.node()}"
    mid = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return {
        "id": mid,
        "label": lbl,
        "hostname": host,
        "os": f"{platform.system()} {platform.release()}".strip(),
    }


def new_bucket():
    return {k: 0 for k in BUCKET_KEYS}


def normalize_payload_usage(payload):
    for bucket in [payload.get("totals", {})]:
        if isinstance(bucket, dict):
            for key in ("cw1", "cw5", "th"):
                bucket.setdefault(key, 0)
    for section in ("daily", "hourly", "models", "projects"):
        buckets = payload.get(section, {})
        if not isinstance(buckets, dict):
            continue
        for bucket in buckets.values():
            if isinstance(bucket, dict):
                for key in ("cw1", "cw5", "th"):
                    bucket.setdefault(key, 0)
    codex = payload.get("codex")
    if isinstance(codex, dict):
        cdaily = codex.get("daily", {})
        buckets = list(cdaily.values()) if isinstance(cdaily, dict) else []
        for bucket in [codex.get("totals", {})] + buckets:
            if isinstance(bucket, dict):
                for key in BUCKET_KEYS:
                    bucket.setdefault(key, 0)
        # 한도에 걸린 순간의 빈 보고(창 없음)를 옛 수집기가 보내올 수 있다. 남기면 미터가 사라진다.
        limits = codex.get("limits")
        if isinstance(limits, dict) and not limits.get("windows"):
            codex.pop("limits", None)
    recent = payload.get("recent_sessions")
    clean = {}
    if isinstance(recent, dict):
        for project, entries in recent.items():
            if not isinstance(entries, list):
                continue
            kept = []
            for entry in entries[:5]:
                if not isinstance(entry, dict) or parse_ts(entry.get("last")) is None:
                    continue
                ctx, messages = entry.get("ctx"), entry.get("m")
                if (not isinstance(ctx, (int, float)) or isinstance(ctx, bool) or ctx < 0 or
                        not isinstance(messages, (int, float)) or isinstance(messages, bool) or messages < 0):
                    continue
                kept.append({"last": entry["last"], "ctx": int(ctx), "m": int(messages)})
            if kept:
                kept.sort(key=lambda item: parse_ts(item["last"]).timestamp(), reverse=True)
                clean[str(project)] = kept
    if clean:
        payload["recent_sessions"] = clean
    else:
        payload.pop("recent_sessions", None)
    limits = normalize_claude_limits(payload.get("claude_limits"))
    if limits:
        payload["claude_limits"] = limits
    else:
        payload.pop("claude_limits", None)
    return payload


def normalize_claude_limits(value):
    """상태줄이 기록한 공개 가능한 한도 숫자만 남긴다."""
    if not isinstance(value, dict) or parse_ts(value.get("recorded_at")) is None:
        return None
    clean = {"recorded_at": value["recorded_at"]}
    for name in ("five_hour", "seven_day"):
        window = value.get(name)
        if not isinstance(window, dict):
            continue
        used, reset = window.get("used_percentage"), window.get("resets_at")
        if (not isinstance(used, (int, float)) or isinstance(used, bool) or
                not math.isfinite(used) or used < 0 or
                not isinstance(reset, (int, float)) or isinstance(reset, bool) or
                not math.isfinite(reset) or reset <= 0):
            continue
        clean[name] = {"used_percentage": used, "resets_at": reset}
    if len(clean) == 1:
        return None
    # get_usage 만 주는 선택 필드: 모델별 주간 한도(Fable 등)와 주간 한도의 사용처별 몫. 라벨은 서버가 준 공개 이름이다.
    for key, need_reset in (("scoped", True), ("weekly_breakdown", False)):
        rows = _clean_limit_rows(value.get(key), need_reset)
        if rows:
            clean[key] = rows
    return clean


def _num_ok(v, positive=False):
    return (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and
            (v > 0 if positive else v >= 0))


def _clean_limit_rows(rows, need_reset):
    out = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("label"), str) or not row["label"].strip() or \
                not _num_ok(row.get("used_percentage")) or (need_reset and not _num_ok(row.get("resets_at"), True)):
            continue
        item = {"label": row["label"].strip()[:40], "used_percentage": row["used_percentage"]}
        if need_reset:
            item["resets_at"] = row["resets_at"]
        out.append(item)
    return out


# 상태줄(--statusline)이 쓰고 payload 가 읽는 파일. 쓰는 쪽과 읽는 쪽이 이 하나만 본다.
CLAUDE_LIMITS_FILE = Path.home() / ".claude-usage" / "claude_limits.json"


def load_claude_limits():
    try:
        with CLAUDE_LIMITS_FILE.open("r", encoding="utf-8") as f:
            return normalize_claude_limits(json.load(f))
    except (OSError, ValueError, AttributeError):
        return None


def attach_claude_limits(payload):
    limits = load_claude_limits()
    if limits:
        payload["claude_limits"] = limits
    else:
        payload.pop("claude_limits", None)
    return payload


def usage_value(usage, path):
    value = usage
    for part in path:
        if not isinstance(value, dict):
            return 0
        value = value.get(part)
    if not isinstance(value, (int, float)) or value <= 0:
        return 0
    try:
        return int(value)
    except (OverflowError, ValueError):
        return 0


def usage_values(usage):
    return [usage_value(usage, path) for path, _ in USAGE_FIELDS]


def usage_from_values(values):
    usage = {}
    for value, (path, _) in zip(values, USAGE_FIELDS):
        target = usage
        for part in path[:-1]:
            target = target.setdefault(part, {})
        target[path[-1]] = value
    return usage


def add_usage(bucket, u):
    for path, dst in USAGE_FIELDS:
        bucket[dst] = bucket.get(dst, 0) + usage_value(u, path)
    bucket["m"] += 1


def bucket_total(b):
    return b["i"] + b["o"] + b["cw"] + b["cr"]


def add_bucket(dst, src):
    for key in BUCKET_KEYS:
        dst[key] = dst.get(key, 0) + src.get(key, 0)


def add_recent_session(groups, project, session, local_dt, usage):
    sessions = groups.setdefault(project, {})
    item = sessions.get(session)
    if item is None:
        item = {"last": None, "ctx": 0, "m": 0, "_at": -1}
        sessions[session] = item
    item["m"] += 1
    at = local_dt.timestamp()
    if at > item["_at"]:
        item["last"] = local_dt.isoformat(timespec="seconds")
        item["ctx"] = (usage_value(usage, ("input_tokens",)) +
                       usage_value(usage, ("cache_creation_input_tokens",)) +
                       usage_value(usage, ("cache_read_input_tokens",)))
        item["_at"] = at


def finish_recent_sessions(groups, cutoff):
    out = {}
    for project, sessions in groups.items():
        items = [item for item in sessions.values()
                 if item.get("last", "")[:10] >= cutoff]
        items.sort(key=lambda item: item["_at"], reverse=True)
        if items:
            out[project] = [{"last": item["last"], "ctx": item["ctx"], "m": item["m"]}
                            for item in items[:5]]
    return out


def load_plan(claude_dir):
    """~/.claude.json 의 공개 가능한 요금제 라벨만 읽는다."""
    path = Path(str(Path(claude_dir).expanduser()) + ".json")
    try:
        with path.open("r", encoding="utf-8") as f:
            account = json.load(f).get("oauthAccount")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(account, dict):
        return None
    plan = {k: account[k] for k in PLAN_FIELDS if k in account}
    return plan or None


def quota_hit(rec, project, session):
    q = rec.get("quotaLimits")
    timestamp = rec.get("timestamp")
    if not isinstance(q, dict) or not timestamp or parse_ts(timestamp) is None:
        return None
    hit = {"timestamp": timestamp, "session": session, "project": project}
    for key in ("rateLimitType", "resetsAt", "status", "isUsingOverage",
                "overageStatus", "overageDisabledReason"):
        if key in q:
            hit[key] = q[key]
    hit["requestId"] = rec.get("requestId")
    return hit


def finish_limit_hits(hits, since=None, until=None):
    """requestId+timestamp 로 중복 제거하고, 기간을 거른 뒤 최신 200건만 남긴다.

    기간 판정은 일별 버킷과 같게 로컬 날짜 기준이다. 두 경로(전체/증분)가 여기
    하나만 쓰므로 필터가 어긋나지 않는다.
    """
    best = {}
    for hit in hits:
        dt = parse_ts(hit.get("timestamp"))
        if dt is not None and (since or until):
            day = dt.astimezone().strftime("%Y-%m-%d")
            if (since and day < since) or (until and day > until):
                continue
        best[(hit.get("requestId"), hit.get("timestamp"))] = hit
    return sorted(best.values(), key=lambda x: x.get("timestamp", ""), reverse=True)[:200]


def codex_bucket(last):
    """Codex last_token_usage 를 기존 버킷 키로 옮긴다."""
    b = new_bucket()
    cached = usage_value(last, ("cached_input_tokens",))
    b["i"] = max(0, usage_value(last, ("input_tokens",)) - cached)
    b["cr"] = cached
    b["cw"] = usage_value(last, ("cache_write_input_tokens",))
    b["o"] = usage_value(last, ("output_tokens",))
    b["th"] = usage_value(last, ("reasoning_output_tokens",))
    b["m"] = 1
    return b


def codex_rollouts(base):
    """세션 기록 목록. Codex 는 오래된 기록을 .jsonl.zst 로 압축한다(2026-12-14 확인).
    압축하는 순간 둘 다 보일 수 있어, 원본이 있으면 압축본은 뺀다 ― 같이 세면 두 배가 된다."""
    if not base.is_dir():
        return []
    plain = set(base.rglob("rollout-*.jsonl"))
    packed = [p for p in base.rglob("rollout-*.jsonl.zst") if p.with_suffix("") not in plain]
    return sorted(plain) + sorted(packed)


# 첫 프레임만이 아니라 끝까지 풀고, 깨진 파일이면 0 이 아닌 코드로 끝난다.
_NODE_UNZSTD = ("const z=require('zlib');require('fs').createReadStream(process.argv[1])"
                ".pipe(z.createZstdDecompress()).pipe(process.stdout)")
_ZSTD_COMMAND = []      # 한 번 찾은 결과를 담는다. [None] 이면 풀 수단이 없다


def zstd_command():
    """zstd 를 표준 출력으로 푸는 명령. 표준 라이브러리에는 3.14 부터 있어서 있는 도구를 빌린다."""
    if not _ZSTD_COMMAND:
        found = None
        zstd, node = shutil.which("zstd"), shutil.which("node")
        if zstd:
            found = [zstd, "-dcq", "--"]
        elif node:
            try:            # zlib 의 zstd 는 Node 22.15 부터
                if subprocess.call([node, "-e", "process.exit(require('zlib').createZstdDecompress?0:1)"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=0x08000000 if os.name == "nt" else 0) == 0:
                    found = [node, "-e", _NODE_UNZSTD]
            except OSError:
                pass
        if not found:
            print("  ! 압축된 Codex 기록(.jsonl.zst)은 건너뜁니다 ― zstd 나 Node 22.15 이상이 필요합니다", file=sys.stderr)
        _ZSTD_COMMAND.append(found)
    return _ZSTD_COMMAND[0]


def parse_codex_zst(path):
    """압축된 기록을 통째로 읽는다. 못 풀면 None ― 일부만 읽은 값을 정상으로 치지 않는다."""
    command = zstd_command()
    if not command:
        return None
    try:
        proc = subprocess.Popen(command + [str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, creationflags=0x08000000 if os.name == "nt" else 0)
    except OSError:
        return None
    with proc:
        result = _parse_codex_stream(proc.stdout, 0, None)
    return result if proc.returncode == 0 else None


def parse_codex_file(path, start_off=0, previous_total=None):
    """Codex JSONL 의 완결된 꼬리만 읽는다."""
    try:
        fh = open(str(path), "rb")
    except OSError:
        return {}, previous_total, None, start_off
    with fh:
        try:
            fh.seek(start_off)
        except OSError:
            fh.seek(0)
            start_off = 0
        return _parse_codex_stream(fh, start_off, previous_total)


def _parse_codex_stream(fh, off, previous_total):
    daily = {}
    newest = None
    peaks = {}
    while True:
        raw = fh.readline()
        if not raw:
            break
        if not raw.endswith(b"\n"):
            break
        off += len(raw)
        if b"token_count" not in raw:   # 대부분의 줄은 대화 내용이다. JSON 으로 풀기 전에 거른다
            continue
        try:
            rec = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        payload = rec.get("payload", {})
        if not isinstance(payload, dict):
            continue
        info = payload.get("info") if (rec.get("type") == "event_msg" and
                                        payload.get("type") == "token_count") else None
        if not isinstance(info, dict):
            continue
        timestamp = rec.get("timestamp")
        dt = parse_ts(timestamp)
        total = info.get("total_token_usage")
        last = info.get("last_token_usage")
        if dt is not None and isinstance(total, dict) and isinstance(last, dict) and total != previous_total:
            day = dt.astimezone().strftime("%Y-%m-%d")
            add_bucket(daily.setdefault(day, new_bucket()), codex_bucket(last))
            previous_total = total
        limits = payload.get("rate_limits")
        if dt is not None and isinstance(limits, dict):
            windows = []
            for name in ("primary", "secondary"):
                window = limits.get(name)
                if isinstance(window, dict):
                    windows.append({k: window.get(k) for k in
                                    ("used_percent", "window_minutes", "resets_at")})
            # 같은 창 안에서도 보고값이 크게 오르내린다(2026-08-11 실측 9%~38%).
            # 마지막 값만 쓰면 과소 표시되므로 창별 최고치를 따로 모은다.
            for w in windows:
                pct = w.get("used_percent")
                if pct is not None:
                    key = "%s:%s" % (w.get("window_minutes"), w.get("resets_at"))
                    peaks[key] = max(peaks.get(key, 0.0), float(pct))
            # 한도에 걸리면 OpenAI 가 primary·secondary 를 null 로 보낸다. 그 빈 보고를
            # 최신값으로 삼으면 미터가 통째로 사라진다 ― 마지막으로 값이 있던 보고를 유지한다.
            if windows and (newest is None or timestamp > newest["at"]):
                newest = {"at": timestamp, "plan": limits.get("plan_type"), "windows": windows}
    if newest is not None and peaks:
        newest["peaks"] = peaks
    return daily, previous_total, newest, off


def make_codex_payload(entries, since=None, until=None):
    daily = {}
    newest = None
    peaks = {}
    for entry in entries:
        for day, src in entry.get("daily", {}).items():
            if (since and day < since) or (until and day > until):
                continue
            add_bucket(daily.setdefault(day, new_bucket()), src)
        limit = entry.get("limits")
        if not limit:
            continue
        for key, pct in (limit.get("peaks") or {}).items():
            peaks[key] = max(peaks.get(key, 0.0), pct)
        if newest is None or limit.get("at", "") > newest.get("at", ""):
            newest = limit
    if not daily and newest is None:
        return None
    totals = new_bucket()
    for b in daily.values():
        add_bucket(totals, b)
    totals["total"] = bucket_total(totals)
    out = {"daily": daily, "totals": totals}
    if newest is not None:
        # 캐시에 든 원본은 건드리지 않는다. 내부용 peaks 는 내보내지 않고
        # 창마다 그 창의 최고치(peak_percent)만 붙인다.
        windows = []
        for w in newest.get("windows", []):
            w = dict(w)
            peak = peaks.get("%s:%s" % (w.get("window_minutes"), w.get("resets_at")))
            if peak is not None:
                w["peak_percent"] = peak
            windows.append(w)
        out["limits"] = {"at": newest.get("at"), "plan": newest.get("plan"), "windows": windows}
    return out


def collect_codex(since=None, until=None):
    root = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    if not root.is_dir():
        return None
    entries = []
    for base in (root / "sessions", root / "archived_sessions"):
        for path in codex_rollouts(base):
            parsed = parse_codex_zst(path) if path.suffix == ".zst" else parse_codex_file(path)
            if parsed is not None:
                daily, last, limits, off = parsed
                entries.append({"daily": daily, "last": last, "limits": limits, "off": off})
    return make_codex_payload(entries, since, until)


# ---------------------------------------------------------------- scanning


def iter_records(root, verbose=False):
    """
    ~/.claude/projects 아래 모든 .jsonl 을 순회하며
    (project, session_id, timestamp, model, usage, dedup_key) 를 yield.
    """
    files = sorted(root.rglob("*.jsonl"))
    if verbose:
        print(f"  {len(files)}개 트랜스크립트 파일 발견", file=sys.stderr)

    names = {}
    for path in files:
        try:
            rel = path.relative_to(root)
            if rel.parts and rel.parts[0] not in names:
                names[rel.parts[0]] = project_name(root, rel.parts[0])
            project = names[rel.parts[0]] if rel.parts else "unknown"
            is_subagent = "subagents" in rel.parts
        except ValueError:
            project = "unknown"
            is_subagent = "subagents" in path.parts

        try:
            fh = path.open("r", encoding="utf-8", errors="replace")
        except OSError as e:
            if verbose:
                print(f"  ! 열기 실패 {path}: {e}", file=sys.stderr)
            continue

        with fh:
            for line in fh:
                line = line.strip()
                if not line or line[0] != "{":
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue

                dt = parse_ts(rec.get("timestamp"))
                if dt is None:
                    continue

                msg = rec.get("message")
                if not isinstance(msg, dict):
                    msg = {}
                usage = msg.get("usage")
                model = msg.get("model") or rec.get("model")
                hit = quota_hit(rec, project, rec.get("sessionId") or path.stem)
                if (not isinstance(usage, dict) or model in SKIP_MODELS) and hit is None:
                    continue

                # 중복 제거 키: 같은 assistant 응답이 세션 재개/포크 시
                # 여러 파일에 중복 기록될 수 있다.
                dedup = msg.get("id") or rec.get("requestId") or rec.get("uuid")
                if dedup and rec.get("requestId"):
                    dedup = f"{dedup}:{rec['requestId']}"

                yield {
                    "project": project,
                    "session": rec.get("sessionId") or str(path),
                    "dt": dt,
                    "model": str(model),
                    "usage": usage,
                    "dedup": dedup,
                    "main_thread": not is_subagent and not rec.get("isSidechain"),
                    "limit_hit": hit,
                }


def aggregate(root, since=None, until=None, verbose=False):
    daily = defaultdict(new_bucket)
    hourly = defaultdict(new_bucket)
    hourly_since = (datetime.now().astimezone().date() - timedelta(days=7)).strftime("%Y-%m-%d")
    models = defaultdict(new_bucket)
    projects = defaultdict(new_bucket)
    daily_models = defaultdict(lambda: defaultdict(int))
    hours = [0] * 24
    weekday_hour = [[0] * 24 for _ in range(7)]

    daily_sessions = defaultdict(set)
    project_last = {}
    all_sessions = set()
    recent_sessions = {}

    seen = set()
    dup_count = 0
    kept = 0
    limit_hits = []

    for rec in iter_records(root, verbose=verbose):
        if rec["limit_hit"] is not None:
            limit_hits.append(rec["limit_hit"])
        # 한도 거절 레코드는 model 이 <synthetic> 이다. 기록만 줍고 사용량에는 넣지 않는다
        # (이 필터가 빠지면 증분 경로와 어긋나 메시지 수가 부풀어 오른다).
        if not isinstance(rec["usage"], dict) or rec["model"] in SKIP_MODELS:
            continue
        key = rec["dedup"]
        if key:
            if key in seen:
                dup_count += 1
                continue
            seen.add(key)

        local_dt = rec["dt"].astimezone()
        day = local_dt.strftime("%Y-%m-%d")
        if since and day < since:
            continue
        if until and day > until:
            continue

        u = rec["usage"]
        add_usage(daily[day], u)
        if day >= hourly_since:
            add_usage(hourly[local_dt.strftime("%Y-%m-%dT%H")], u)
        add_usage(models[rec["model"]], u)
        add_usage(projects[rec["project"]], u)
        if rec["main_thread"]:
            add_recent_session(recent_sessions, rec["project"], rec["session"], local_dt, u)

        tot = sum(usage_value(u, path) for path, _ in LEGACY_USAGE_FIELDS)
        daily_models[day][rec["model"]] += tot

        hours[local_dt.hour] += 1
        weekday_hour[local_dt.weekday()][local_dt.hour] += 1

        daily_sessions[day].add(rec["session"])
        all_sessions.add(rec["session"])
        prev = project_last.get(rec["project"])
        if prev is None or day > prev:
            project_last[rec["project"]] = day
        kept += 1

    if verbose:
        print(f"  집계 {kept}건 / 중복 제외 {dup_count}건", file=sys.stderr)

    for day, sess in daily_sessions.items():
        daily[day]["s"] = len(sess)

    for name, b in projects.items():
        b["last"] = project_last.get(name)

    return {
        "daily": dict(daily),
        "hourly": dict(hourly),
        "models": dict(models),
        "projects": dict(projects),
        "daily_models": {d: dict(m) for d, m in daily_models.items()},
        "hours": hours,
        "weekday_hour": weekday_hour,
        "sessions": len(all_sessions),
        "records": kept,
        "duplicates": dup_count,
        "limit_hits": finish_limit_hits(limit_hits, since, until),
        "recent_sessions": finish_recent_sessions(recent_sessions, hourly_since),
    }


# ---------------------------------------------------------------- derived


def streaks(days_sorted):
    """연속 사용 일수: (현재 연속, 최장 연속). 오늘/어제까지 이어지면 현재 연속으로 인정."""
    if not days_sorted:
        return 0, 0
    dates = [datetime.strptime(d, "%Y-%m-%d").date() for d in days_sorted]
    best = cur = 1
    run = 1
    for a, b in zip(dates, dates[1:]):
        if (b - a).days == 1:
            run += 1
        else:
            run = 1
        best = max(best, run)
    today = datetime.now().date()
    gap = (today - dates[-1]).days
    cur = run if gap <= 1 else 0
    return cur, best


def load_pricing(path):
    """
    비용 추정용 단가표. USD / 1M tokens 기준.
    형식: {"model-substring": {"input":X,"output":Y,"cache_write":Z,
          "cache_write_1h":A,"cache_write_5m":B,"cache_read":W}, ...}
    부분 문자열 매칭(가장 긴 것 우선). 단가는 사용자가 직접 채워야 한다.
    """
    if not path:
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def estimate_cost(models_agg, pricing):
    if not pricing:
        return None
    keys = sorted(pricing.keys(), key=len, reverse=True)
    per_model = {}
    pricing_mode = {}
    total = 0.0
    unmatched = []
    for model, b in models_agg.items():
        hit = next((k for k in keys if k in model), None)
        if not hit:
            unmatched.append(model)
            continue
        p = pricing[hit]
        split = "cache_write_1h" in p or "cache_write_5m" in p
        if split:
            remainder = max(0, b.get("cw", 0) - b.get("cw1", 0) - b.get("cw5", 0))
            cache_cost = (
                b.get("cw1", 0) * p.get("cache_write_1h", p.get("cache_write", 0))
                + b.get("cw5", 0) * p.get("cache_write_5m", p.get("cache_write", 0))
                + remainder * p.get("cache_write", 0)
            )
            pricing_mode[model] = "split"
        else:
            cache_cost = b.get("cw", 0) * p.get("cache_write", 0)
            pricing_mode[model] = "legacy"
        c = (
            b["i"] * p.get("input", 0)
            + b["o"] * p.get("output", 0)
            + cache_cost
            + b["cr"] * p.get("cache_read", 0)
        ) / 1_000_000
        per_model[model] = round(c, 4)
        total += c
    return {
        "currency": "USD",
        "total": round(total, 2),
        "per_model": per_model,
        "pricing_mode": pricing_mode,
        "unpriced_models": unmatched,
        "note": "사용자 제공 단가표 기반 추정치. 실제 청구액이 아님.",
    }


# ---------------------------------------------------------------- main


def build_payload(args):
    root = Path(args.claude_dir).expanduser() / "projects"
    if not root.is_dir():
        raise SystemExit(
            f"트랜스크립트 디렉터리를 찾을 수 없습니다: {root}\n"
            f"--claude-dir 로 Claude Code 홈(기본 ~/.claude)을 지정하세요."
        )

    if args.verbose:
        print(f"스캔: {root}", file=sys.stderr)

    agg = aggregate(root, since=args.since, until=args.until, verbose=args.verbose)
    daily = agg["daily"]
    days_sorted = sorted(daily.keys())

    totals = new_bucket()
    for b in daily.values():
        for k in BUCKET_KEYS:
            totals[k] += b.get(k, 0)
    totals["total"] = bucket_total(totals)
    totals["sessions"] = agg["sessions"]
    totals["active_days"] = len(days_sorted)

    cur_streak, max_streak = streaks(days_sorted)
    peak_hour = max(range(24), key=lambda h: agg["hours"][h]) if any(agg["hours"]) else None
    top_model = (
        max(agg["models"].items(), key=lambda kv: bucket_total(kv[1]))[0]
        if agg["models"]
        else None
    )

    payload = {
        "schema": SCHEMA_VERSION,
        "collector": COLLECTOR_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tz": local_tz(),
        "machine": machine_identity(args.machine),
        "source": {
            "kind": "claude-code-jsonl",
            "root": str(root),
            "records": agg["records"],
            "duplicates_skipped": agg["duplicates"],
        },
        "range": {
            "first": days_sorted[0] if days_sorted else None,
            "last": days_sorted[-1] if days_sorted else None,
        },
        "totals": totals,
        "streak": {"current": cur_streak, "max": max_streak},
        "peak_hour": peak_hour,
        "top_model": top_model,
        "daily": daily,
        "daily_models": agg["daily_models"],
        "models": agg["models"],
        "projects": agg["projects"],
        "hours": agg["hours"],
        "weekday_hour": agg["weekday_hour"],
    }
    if agg["hourly"]:
        payload["hourly"] = agg["hourly"]
    if agg["recent_sessions"]:
        payload["recent_sessions"] = agg["recent_sessions"]

    cost = estimate_cost(agg["models"], load_pricing(args.pricing))
    if cost:
        payload["cost_estimate"] = cost
    plan = load_plan(args.claude_dir)
    if plan:
        payload["plan"] = plan
    if agg["limit_hits"]:
        payload["limit_hits"] = agg["limit_hits"]
    codex = collect_codex(args.since, args.until)
    if codex:
        payload["codex"] = codex

    attach_claude_limits(payload)

    return payload


def console_safe(text):
    """콘솔 인코딩으로 못 쓰는 문자를 대체 문자로 낮춘다.

    cp949(한국어)·cp932(일본어) 콘솔에는 em dash(U+2014) 슬롯이 없다.
    한글 수백 자는 멀쩡히 나가는데 그 한 글자에서 argparse 가 --help 를
    찍다 죽는다. 도움말은 사람이 읽는 글이니 크래시보다 대체가 낫다.

    stdout 으로 나가는 JSON 에는 절대 쓰지 마라. 조용히 데이터가 바뀐다.
    """
    enc = getattr(sys.stdout, "encoding", None)
    if not enc:
        return text
    try:
        text.encode(enc)
        return text
    except (UnicodeEncodeError, LookupError):
        return text.encode(enc, "replace").decode(enc, "replace")


def human(n):
    """한국어 단위(천·만·억·조). dashboard.html 의 fmt() 와 같은 규칙."""
    n = int(round(n or 0))
    if n < 1000:
        return str(n)
    units = ((1e3, "천"), (1e4, "만"), (1e8, "억"), (1e12, "조"))
    i = len(units) - 1
    while n < units[i][0]:
        i -= 1
    q = n / units[i][0]
    r = round(q, 2 if q < 10 else 1 if q < 100 else 0)
    if i + 1 < len(units) and r * units[i][0] >= units[i + 1][0]:
        i += 1
        r = round(n / units[i][0], 2)
    return "{:,.2f}".format(r).rstrip("0").rstrip(".") + units[i][1]


def print_summary(p):
    t = p["totals"]
    print()
    print(f"  머신          {p['machine']['label']}  ({p['machine']['os']})")
    print(f"  기간          {p['range']['first']} ~ {p['range']['last']}  ({p['tz']})")
    print(f"  총 토큰       {human(t['total'])}")
    print(
        f"    입력 {human(t['i'])} / 출력 {human(t['o'])} / "
        f"캐시쓰기 {human(t['cw'])} / 캐시읽기 {human(t['cr'])}"
    )
    if t.get("cw1", 0) or t.get("cw5", 0):
        remainder = t["cw"] - t.get("cw1", 0) - t.get("cw5", 0)
        detail = f"    캐시 쓰기 중 1h {human(t.get('cw1', 0))} / 5m {human(t.get('cw5', 0))}"
        if remainder > 0:
            detail += f" / 미분류 {human(remainder)}"
        print(detail)
    if t.get("th", 0):
        share = (t["th"] / t["o"] * 100) if t["o"] else 0
        print(f"    출력 중 thinking {human(t['th'])} ({share:.1f}%)")
    print(f"  메시지        {t['m']:,}")
    # em dash 는 cp949 콘솔에서 죽는다. int 로 감싸는 것도 필수 ― human() 은
    # 1000 미만이면 str(n) 을 그대로 돌려주므로 float 이 그대로 새어 나온다.
    print(f"  턴당 컨텍스트 {human(int(t['cr'] / t['m'])) if t['m'] else '-'}")
    print(f"  세션          {t['sessions']:,}")
    print(f"  활성 일수     {t['active_days']}  (현재 연속 {p['streak']['current']}일 / 최장 {p['streak']['max']}일)")
    if p.get("peak_hour") is not None:
        print(f"  최다 사용 시간 {p['peak_hour']:02d}시")
    if p.get("top_model"):
        print(f"  주 사용 모델   {p['top_model']}")
    if p.get("cost_estimate"):
        print(f"  비용 추정      ${p['cost_estimate']['total']:,.2f} (사용자 단가표 기준)")
    if p.get("plan"):
        plan = p["plan"]
        print("  Claude 요금제  %s / %s / 추가 사용 %s" % (
            plan.get("organizationType", "-"), plan.get("organizationRateLimitTier", "-"),
            ("켜짐" if plan.get("hasExtraUsageEnabled") else "꺼짐")
            if "hasExtraUsageEnabled" in plan else "-"))
    if p.get("limit_hits"):
        print("  Claude 한도    거절 기록 %s건" % format(len(p["limit_hits"]), ","))
    if p.get("codex"):
        ct = p["codex"].get("totals", {})
        print("  Codex 토큰     %s (요청 %s)" %
              (human(ct.get("total", 0)), format(int(ct.get("m", 0)), ",")))
        for window in p["codex"].get("limits", {}).get("windows", []):
            mins = window.get("window_minutes") or 0
            name = "주간" if mins == 10080 else ("5시간" if mins == 300 else "%s분" % mins)
            try:
                reset = datetime.fromtimestamp(int(window.get("resets_at"))).strftime("%m-%d %H:%M")
            except (TypeError, ValueError):
                reset = "-"
            print("    %s 한도 %.1f%% / 리셋 %s" % (
                name, float(window.get("used_percent") or 0), reset))
    print()


# ================================================================= 서버


import argparse
import errno
import http.server
import signal
import subprocess
import json as _json
import re
import shutil
import socket
import socketserver
import threading
import urllib.request
import webbrowser
from pathlib import Path as _Path

STORE = _Path.home() / ".claude-usage"
PAGE = r"""<title>Claude · Codex 토큰 미터</title>

<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500;600&family=IBM+Plex+Sans+KR:wght@400;500;600;700&display=swap">

<style>
/* ---------- tokens: warm-paper ledger, cool blue instrument accent ---------- */
:root {
  color-scheme: light;
  --paper:      #faf9f4;
  --panel:      #ffffff;
  --panel-sunk: #f2f0e8;
  --rule:       #e4e1d6;
  --rule-soft:  #eeece3;
  --ink:        #1a1915;
  --ink-2:      #55524699;
  --ink-mute:   #6b6759;
  --accent:     #2a78d6;
  --accent-dim: #2a78d61a;

  --s1: #2a78d6;  /* 캐시 읽기 */
  --s2: #eb6834;  /* 캐시 쓰기 */
  --s3: #1baf7a;  /* 입력 */
  --s4: #eda100;  /* 출력 */
  --s5: #e87ba4;
  --s6: #008300;
  --s7: #4a3aa7;
  --s8: #e34948;

  --heat-0: #f2f0e8;
  --heat-1: #cde2fb;
  --heat-2: #9ec5f4;
  --heat-3: #6da7ec;
  --heat-4: #3987e5;
  --heat-5: #256abf;
  --heat-6: #104281;

  --mono: "IBM Plex Mono", ui-monospace, "SFMono-Regular", Menlo, monospace;
  --sans: "IBM Plex Sans KR", "IBM Plex Sans", -apple-system, BlinkMacSystemFont,
          "Malgun Gothic", "Apple SD Gothic Neo", sans-serif;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --paper:      #14140f;
    --panel:      #1c1c18;
    --panel-sunk: #24241f;
    --rule:       #33322c;
    --rule-soft:  #2a2a24;
    --ink:        #f3f1e8;
    --ink-2:      #a5a29799;
    --ink-mute:   #a5a297;
    --accent:     #3987e5;
    --accent-dim: #3987e526;
    --s1: #3987e5; --s2: #d95926; --s3: #199e70; --s4: #c98500;
    --s5: #d55181; --s6: #008300; --s7: #9085e9; --s8: #e66767;
    --heat-0: #24241f;
    --heat-1: #184f95; --heat-2: #1c5cab; --heat-3: #256abf;
    --heat-4: #3987e5; --heat-5: #6da7ec; --heat-6: #9ec5f4;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --paper:      #14140f;
  --panel:      #1c1c18;
  --panel-sunk: #24241f;
  --rule:       #33322c;
  --rule-soft:  #2a2a24;
  --ink:        #f3f1e8;
  --ink-2:      #a5a29799;
  --ink-mute:   #a5a297;
  --accent:     #3987e5;
  --accent-dim: #3987e526;
  --s1: #3987e5; --s2: #d95926; --s3: #199e70; --s4: #c98500;
  --s5: #d55181; --s6: #008300; --s7: #9085e9; --s8: #e66767;
  --heat-0: #24241f;
  --heat-1: #184f95; --heat-2: #1c5cab; --heat-3: #256abf;
  --heat-4: #3987e5; --heat-5: #6da7ec; --heat-6: #9ec5f4;
}

* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--paper);
  color: var(--ink);
  font-family: var(--sans);
  font-size: 14px;
  line-height: 1.55;
  -webkit-font-smoothing: antialiased;
}
.wrap { max-width: 1120px; margin: 0 auto; padding: 28px 22px 72px; }

/* ---------- ledger primitives ---------- */
.lbl {
  font-family: var(--mono);
  font-size: 10.5px;
  font-weight: 500;
  letter-spacing: .14em;
  text-transform: uppercase;
  color: var(--ink-mute);
}
.num { font-family: var(--mono); font-variant-numeric: tabular-nums; }
.hr { height: 1px; background: var(--rule); border: 0; margin: 0; }

/* ---------- header ---------- */
header { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 18px 26px; padding-bottom: 16px; }
h1 { font-size: 19px; font-weight: 600; letter-spacing: -.01em; margin: 0 0 2px; }
.sub { color: var(--ink-mute); font-size: 12.5px; margin: 0; }
.head-meta { margin-left: auto; text-align: right; }
.gh-link { display: inline-block; margin-bottom: 6px; color: var(--ink-mute); text-decoration: none; }
.gh-link:hover, .gh-link:focus-visible { color: var(--ink); text-decoration: underline; }

/* meter reading */
.meter { display: flex; align-items: baseline; gap: 10px; margin-top: 4px; }
.meter b {
  font-family: var(--mono); font-variant-numeric: tabular-nums;
  font-size: 40px; font-weight: 500; letter-spacing: -.02em; line-height: 1;
}
.meter span { font-family: var(--mono); font-size: 13px; color: var(--ink-mute); }

/* ---------- controls ---------- */
.bar {
  display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
  padding: 12px 0; border-bottom: 1px solid var(--rule);
}
.seg { display: inline-flex; border: 1px solid var(--rule); border-radius: 6px; overflow: hidden; background: var(--panel); }
.seg button {
  font: inherit; font-family: var(--mono); font-size: 11.5px;
  padding: 5px 11px; border: 0; background: none; color: var(--ink-mute); cursor: pointer;
  border-right: 1px solid var(--rule);
}
.seg button:last-child { border-right: 0; }
.seg button[aria-pressed="true"] { background: var(--accent); color: #fff; }
.seg button:hover:not([aria-pressed="true"]) { background: var(--panel-sunk); color: var(--ink); }

.chip {
  display: inline-flex; align-items: center; gap: 7px;
  font-family: var(--mono); font-size: 11.5px;
  padding: 4px 10px 4px 8px; border: 1px solid var(--rule); border-radius: 999px;
  background: var(--panel); color: var(--ink); cursor: pointer;
}
.chip .dot { width: 8px; height: 8px; border-radius: 2px; flex: none; }
.chip[aria-pressed="false"] { opacity: .42; }
.chip:focus-visible, .seg button:focus-visible, .btn:focus-visible, .drop:focus-visible {
  outline: 2px solid var(--accent); outline-offset: 2px;
}
.spacer { margin-left: auto; }
.btn {
  font: inherit; font-family: var(--mono); font-size: 11.5px;
  padding: 5px 12px; border: 1px solid var(--rule); border-radius: 6px;
  background: var(--panel); color: var(--ink); cursor: pointer;
}
.btn:hover { background: var(--panel-sunk); }
.btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn.primary:hover { filter: brightness(1.08); }
.btn:disabled { opacity: .45; cursor: default; }

/* ---------- banner ---------- */
.banner {
  display: flex; flex-wrap: wrap; align-items: center; gap: 10px;
  margin: 14px 0 0; padding: 9px 13px;
  border: 1px dashed var(--rule); border-radius: 8px;
  background: var(--panel-sunk); color: var(--ink-mute); font-size: 12.5px;
}
.banner b { color: var(--ink); font-weight: 600; }

/* ---------- stat row ---------- */
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(132px, 1fr)); gap: 0; margin: 22px 0 0; }
.stat { padding: 2px 16px 2px 0; border-left: 1px solid var(--rule-soft); padding-left: 16px; }
.stats > .stat:first-child { border-left: 0; padding-left: 0; }
.stat .v { font-family: var(--mono); font-variant-numeric: tabular-nums; font-size: 22px; font-weight: 500; letter-spacing: -.01em; display: block; margin-top: 3px; }
.stat .u { font-size: 11.5px; color: var(--ink-mute); font-family: var(--mono); }

/* ---------- sections ---------- */
section { margin-top: 34px; }
.sec-head { display: flex; align-items: baseline; gap: 12px; margin-bottom: 12px; }
.sec-head h2 { font-size: 14px; font-weight: 600; margin: 0; letter-spacing: -.005em; }
.sec-head .note { font-size: 12px; color: var(--ink-mute); margin-left: auto; font-family: var(--mono); }
summary.sec-head { cursor: pointer; list-style: none; }
summary.sec-head::-webkit-details-marker { display: none; }
summary.sec-head h2::before { content: "▸ "; color: var(--ink-mute); }
details[open] > summary.sec-head h2::before { content: "▾ "; }

.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 34px; }
.grid2 > * { min-width: 0; }   /* 그리드 칸이 안쪽 표·히트맵 폭만큼 벌어지지 않게 ― 넘치면 각자 스크롤 */
@media (max-width: 760px) { .grid2 { grid-template-columns: 1fr; gap: 30px; } }
/* 휴대폰 폭: 헤더 검침값은 왼쪽 정렬, 통계는 두 칸 격자(세로줄은 오른쪽 칸에만) */
@media (max-width: 560px) {
  .wrap { padding: 20px 16px 56px; }
  .head-meta { margin-left: 0; text-align: left; }
  .meter b { font-size: 34px; }
  .spacer { display: none; }
  table.ledger td.r, table.ledger td.mut, table.ledger th.r { white-space: nowrap; }   /* 숫자·날짜가 칸 안에서 쪼개지지 않게. 넘치면 표가 가로로 스크롤 */
  .sec-head { flex-wrap: wrap; gap: 2px 12px; }
  .sec-head .note { margin-left: 0; flex-basis: 100%; }
  .stats { grid-template-columns: 1fr 1fr; gap: 16px 0; }
  .stat, .stats > .stat:first-child { border-left: 0; padding-left: 0; }
  .stats > .stat:nth-child(even) { border-left: 1px solid var(--rule-soft); padding-left: 16px; }
}

/* ---------- charts ---------- */
.chartbox { position: relative; }
.chartbox svg { display: block; width: 100%; height: auto; }
.legend { display: flex; flex-wrap: wrap; gap: 6px 16px; margin-top: 10px; }
.legend i { display: inline-flex; align-items: center; gap: 6px; font-style: normal; font-family: var(--mono); font-size: 11px; color: var(--ink-mute); }
.legend i b { width: 9px; height: 9px; border-radius: 2px; display: inline-block; }

.tip {
  position: absolute; pointer-events: none; z-index: 5;
  background: var(--panel); border: 1px solid var(--rule); border-radius: 7px;
  padding: 8px 10px; font-size: 12px; min-width: 128px;
  box-shadow: 0 6px 20px #0000001f;
  transition: opacity .08s linear;
}
.tip[hidden] { display: none; }
.tip .t-day { font-family: var(--mono); font-size: 11px; color: var(--ink-mute); letter-spacing: .04em; }
.tip .t-tot { font-family: var(--mono); font-variant-numeric: tabular-nums; font-size: 16px; font-weight: 500; margin: 1px 0 6px; }
.tip table { border-collapse: collapse; width: 100%; }
.tip td { padding: 1px 0; font-size: 11.5px; }
.tip td:last-child { text-align: right; font-family: var(--mono); font-variant-numeric: tabular-nums; padding-left: 14px; }
.tip .sw { width: 8px; height: 8px; border-radius: 2px; display: inline-block; margin-right: 6px; }

/* ---------- composition bar ---------- */
.comp { display: flex; height: 34px; border-radius: 5px; overflow: hidden; gap: 2px; background: var(--paper); }
.comp > div { min-width: 2px; }
.comp-rows { margin-top: 12px; }

/* ---------- ledger table ---------- */
table.ledger { width: 100%; border-collapse: collapse; }
table.ledger th {
  text-align: left; font-family: var(--mono); font-size: 10.5px; font-weight: 500;
  letter-spacing: .12em; text-transform: uppercase; color: var(--ink-mute);
  padding: 0 0 7px; border-bottom: 1px solid var(--rule); white-space: nowrap;
}
table.ledger td { padding: 9px 0; border-bottom: 1px solid var(--rule-soft); vertical-align: middle; }
table.ledger th + th, table.ledger td + td { padding-left: 18px; }
table.ledger th.r, table.ledger td.r { text-align: right; }
table.ledger td.r { font-family: var(--mono); font-variant-numeric: tabular-nums; }
table.ledger td.mut { color: var(--ink-mute); font-size: 12.5px; }
.tbl-scroll { overflow-x: auto; }
.mname { display: flex; align-items: center; gap: 9px; }
.mname .dot { width: 9px; height: 9px; border-radius: 2px; flex: none; }
.mname small { display: block; color: var(--ink-mute); font-size: 11px; font-family: var(--mono); line-height: 1.3; }
.spark { width: 108px; height: 24px; display: block; }
.mini { height: 6px; background: var(--panel-sunk); border-radius: 3px; overflow: hidden; min-width: 60px; }
.mini > i { display: block; height: 100%; background: var(--accent); border-radius: 3px; }
.stale { color: var(--s2); }
.session-cell { white-space: nowrap; }
.badges { display:flex; flex-wrap:wrap; gap:4px; margin-top:4px; }
.badge { font:10px var(--mono); color:var(--ink-mute); border:1px solid var(--rule); border-radius:999px; padding:1px 6px; }
.limit-meter { margin:8px 0; }
.claude-off .cl { display: none !important; }
.limit-meter .mini { height:8px; margin-top:4px; }
/* 지금 시각 선: 막대 위아래로 나와야 해서 잘라내지 않는다(채움 막대는 자기 모서리가 둥글다) */
.limit-meter .mini { position:relative; overflow:visible; }
.limit-meter .mini > b { position:absolute; top:-4px; bottom:-4px; width:2px; margin-left:-1px; background:var(--ink); }
.pace-label { position:relative; width:max-content; margin-top:5px; font-size:11px; color:var(--ink-mute); }
.limit-meter.warn .mini > i { background: var(--s4); }
.limit-meter.danger .mini > i { background: var(--s8); }
details.fold > summary { cursor:pointer; font-size:12px; color:var(--ink-mute); margin:10px 0 6px; }

/* ---------- heatmap ---------- */
.heat { display: grid; grid-template-columns: 26px repeat(24, 1fr); gap: 3px; align-items: center; }
.heat .hl { font-family: var(--mono); font-size: 10px; color: var(--ink-mute); }
.heat .cell { aspect-ratio: 1; border-radius: 2px; background: var(--heat-0); }
.heat-x { display: grid; grid-template-columns: 26px repeat(24, 1fr); gap: 3px; margin-top: 5px; }
.heat-x span { font-family: var(--mono); font-size: 9.5px; color: var(--ink-mute); text-align: center; }
.heat-wrap { overflow-x: auto; }
.heat-inner { min-width: 560px; }

/* ---------- drop zone ---------- */
.drop {
  border: 1px dashed var(--rule); border-radius: 10px; padding: 22px;
  text-align: center; color: var(--ink-mute); background: var(--panel-sunk);
  cursor: pointer; font-size: 13px;
}
.drop.over { border-color: var(--accent); background: var(--accent-dim); color: var(--ink); }
.drop code { font-family: var(--mono); font-size: 12px; color: var(--ink); }
.hint { font-size: 12px; color: var(--ink-mute); margin: 8px 0 0; }
.hint code { font-family: var(--mono); background: var(--panel-sunk); padding: 1px 5px; border-radius: 4px; }

footer { margin-top: 46px; padding-top: 16px; border-top: 1px solid var(--rule); color: var(--ink-mute); font-size: 12px; }
@media (prefers-reduced-motion: reduce) { * { transition: none !important; animation: none !important; } }
</style>

<div class="wrap">

  <header>
    <div>
      <h1>Claude · Codex 토큰 미터</h1>
      <p class="sub">여러 PC·서버의 Claude Code·Codex 사용량을 하나의 계량기로</p>
    </div>
    <div class="head-meta">
      <a class="lbl gh-link" href="https://github.com/sumin-777/claude-codex-usage" target="_blank" rel="noopener">GitHub ↗</a>
      <div class="lbl cl">누적 검침값</div>
      <div class="meter cl"><b id="meterTotal">—</b><span id="meterUnit">토큰</span></div>
      <div class="lbl cl" id="meterRange" style="margin-top:4px">—</div>
    </div>
  </header>

  <div class="bar">
    <div class="seg" role="group" aria-label="기간">
      <button data-range="7" aria-pressed="false">7일</button>
      <button data-range="30" aria-pressed="false">30일</button>
      <button data-range="90" aria-pressed="false">90일</button>
      <button data-range="all" aria-pressed="true">전체</button>
    </div>
    <div id="machineChips" style="display:flex;flex-direction:column;gap:8px"></div>
    <div class="spacer"></div>
    <button class="btn" id="btnAdd">+ 수집 파일 불러오기</button>
    <button class="btn" id="btnSync" hidden>이 대시보드에 저장</button>
    <button class="btn" id="btnExport" hidden>내보내기</button>
    <input type="file" id="fileInput" accept=".json,application/json" multiple hidden>
  </div>

  <div class="banner" id="banner" hidden></div>

  <div class="stats cl" id="stats"></div>

  <section id="codexSection" hidden>
    <div class="sec-head">
      <h2>Claude · Codex 사용량</h2>
      <div class="note" id="codexNote"></div>
    </div>
    <div class="limit-meter cl" id="claudeFiveMeter" hidden>
      <div id="claudeFiveText"></div>
      <div class="mini"><i id="claudeFiveFill"></i></div>
    </div>
    <div class="limit-meter cl" id="claudeWeeklyMeter" hidden>
      <div id="claudeWeeklyText"></div>
      <div class="mini"><i id="claudeWeeklyFill"></i></div>
    </div>
    <details class="fold cl" id="claudeDetail" hidden>
      <summary id="claudeDetailSum">Claude 세부 한도</summary>
      <div id="claudeDetailBody"></div>
    </details>
    <div id="codexLimits"></div>
    <details class="fold">
      <summary>토큰 표</summary>
      <div class="tbl-scroll"><table class="ledger" id="codexTable"></table></div>
    </details>
    <p class="hint">Codex 백분율은 Codex가 로컬 로그에 남긴 값입니다. Claude 백분율은 대시보드가 Claude Code(2.1.274 이상)에 5분마다 물어 받은 계정 한도이고, 없으면 터미널 상태줄이 기록한 값입니다. 세로선은 한도 창에서 지금 시각의 위치이고, 막대가 선을 넘으면 시간보다 빨리 쓰는 중입니다.</p>
  </section>

  <section>
    <div class="sec-head">
      <h2>일별 사용량</h2>
      <div class="note" id="dailyNote"></div>
    </div>
    <div class="chartbox" id="dailyBox">
      <svg id="dailySvg" role="img" aria-label="머신별 일일 토큰 사용량 누적 막대 차트"></svg>
      <div class="tip" id="dailyTip" hidden></div>
    </div>
    <div class="legend" id="dailyLegend"></div>
  </section>

  <section class="cl">
    <div class="sec-head">
      <h2>턴당 컨텍스트</h2>
      <div class="note" id="ctxNote">캐시 읽기 ÷ 메시지 · 실효 컨텍스트 크기</div>
    </div>
    <div class="chartbox" id="ctxBox">
      <svg id="ctxSvg" role="img" aria-label="일별 턴당 컨텍스트 추이 라인 차트"></svg>
      <div class="tip" id="ctxTip" hidden></div>
    </div>
    <p class="hint">우상향 추세는 세션 컨텍스트가 점점 길어지고 있다는 신호입니다.</p>
  </section>

  <section class="grid2 cl">
    <div>
      <div class="sec-head">
        <h2>토큰 구성</h2>
        <div class="note">입·출력 vs 캐시</div>
      </div>
      <div class="comp" id="comp"></div>
      <div class="comp-rows">
        <table class="ledger" id="compTable"></table>
      </div>
      <p class="hint" id="compNote"></p>
    </div>
    <div>
      <div class="sec-head">
        <h2>모델별</h2>
        <div class="note" id="modelNote"></div>
      </div>
      <table class="ledger" id="modelTable"></table>
    </div>
  </section>

  <section class="cl">
    <div class="sec-head">
      <h2>머신별</h2>
      <div class="note" id="machineNote"></div>
    </div>
    <div class="tbl-scroll">
      <table class="ledger" id="machineTable"></table>
    </div>
  </section>

  <section class="grid2 cl">
    <div>
      <div class="sec-head">
        <h2>프로젝트별</h2>
        <div class="note">상위 8개</div>
      </div>
      <div class="tbl-scroll">
        <table class="ledger" id="projectTable"></table>
      </div>
    </div>
    <div>
      <div class="sec-head">
        <h2>사용 시간대</h2>
        <div class="note" id="heatNote"></div>
      </div>
      <div class="heat-wrap"><div class="heat-inner">
        <div class="heat" id="heat"></div>
        <div class="heat-x" id="heatX"></div>
      </div></div>
    </div>
  </section>

  <section id="loadSection">
    <div class="sec-head"><h2>데이터 연결</h2></div>
    <div class="drop" id="drop" tabindex="0" role="button"
         aria-label="수집 JSON 파일 불러오기">
      각 PC·서버에서 <code>claude-usage-collect.py</code>를 돌려 만든 JSON을
      여기에 끌어다 놓거나 클릭해서 선택하세요.
    </div>
    <p class="hint">
      수집: <code>python3 claude-usage-collect.py --machine "집-데스크탑"</code> ·
      머신 id가 같은 파일을 다시 넣으면 최신 스냅샷으로 교체됩니다.
    </p>
  </section>

  <section id="limitSection" class="cl" hidden>
    <details>
      <summary class="sec-head">
        <h2>한도에 걸린 기록</h2>
        <span class="note" id="limitNote"></span>
      </summary>
      <div class="tbl-scroll"><table class="ledger" id="limitTable"></table></div>
      <p class="hint">Claude의 실시간 사용률이 아니라 요청이 거절된 순간의 기록입니다.</p>
    </details>
  </section>

  <footer>
    <div id="diag" class="lbl" style="margin-bottom:10px;letter-spacing:.08em"></div>
    수치는 Claude Code가 <code style="font-family:var(--mono)">~/.claude/projects</code>의 세션 트랜스크립트에 직접 기록한
    토큰 값을 합산한 것입니다. Anthropic의 청구·한도 기준 수치가 아니며,
    트랜스크립트가 정리·삭제된 기간은 집계에서 빠집니다.
  </footer>
</div>

<script>
(function () {
  "use strict";

  var SERIES = ["--s1","--s2","--s3","--s4","--s5","--s6","--s7","--s8"];
  var CODEX_VAR = "--ink";  // 머신 색(SERIES)과 겹치지 않게
  var COMP = [
    { k: "cr", name: "캐시 읽기", v: "--s1" },
    { k: "cw", name: "캐시 쓰기", v: "--s2" },
    { k: "i",  name: "입력",      v: "--s3" },
    { k: "o",  name: "출력",      v: "--s4" }
  ];
  var WD = ["월","화","수","목","금","토","일"];

  var state = { machines: {}, off: {}, range: "all", sample: true, db: null,
               dirty: {}, scanning: false, scanElapsed: 0 };

  // ------------------------------------------------------------ formatting
  // 한국어 단위(천·만·억·조). 값 이하의 가장 큰 단위로 쓰고, 그 단위에서 반올림한 값이
  // 다음 단위에 닿을 때만 올린다 ― 999 는 "999", 9,996 은 "1만".
  function fmt(n) {
    n = Math.round(n || 0);
    if (n < 1e3) return String(n);
    var units = [[1e3, "천"], [1e4, "만"], [1e8, "억"], [1e12, "조"]];
    var i = units.length - 1;
    while (n < units[i][0]) i--;
    var q = n / units[i][0], r = +q.toFixed(q < 10 ? 2 : q < 100 ? 1 : 0);
    if (i + 1 < units.length && r * units[i][0] >= units[i + 1][0]) {
      i++;
      r = +(n / units[i][0]).toFixed(2);
    }
    return r.toLocaleString("ko-KR", { maximumFractionDigits: 2 }) + units[i][1];
  }
  function comma(n) { return (n || 0).toLocaleString("ko-KR"); }
  function pct(a, b) { return b ? (a / b * 100) : 0; }
  var _cv = {};
  function cvar(name) {
    if (!(name in _cv)) {
      _cv[name] = getComputedStyle(document.documentElement)
        .getPropertyValue(name).trim() || "#888";
    }
    return _cv[name];
  }
  function dropStyleCache() { _cv = {}; _colorCache = null; }
  function el(tag, cls, txt) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (txt != null) e.textContent = txt;
    return e;
  }
  function svgEl(tag, attrs) {
    var e = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (var k in attrs) if (attrs[k] != null) e.setAttribute(k, attrs[k]);
    return e;
  }
  function shortModel(m) {
    return String(m).replace(/-2\d{7}$/, "").replace(/^claude-/, "");
  }
  // 날짜는 전부 UTC 기준으로 다룬다.
  // "YYYY-MM-DDT00:00:00" 은 로컬로 파싱되는데 toISOString() 은 UTC로 되돌리므로,
  // UTC+9 같은 곳에서는 하루를 더해도 같은 날짜가 나와 루프가 끝나지 않는다.
  function dayKey(d) {
    return d.getUTCFullYear() + "-" +
      ("0" + (d.getUTCMonth() + 1)).slice(-2) + "-" +
      ("0" + d.getUTCDate()).slice(-2);
  }
  function dayParse(iso) { return new Date(iso.slice(0, 10) + "T00:00:00Z"); }
  function dayAdd(iso, n) {
    var d = dayParse(iso);
    d.setUTCDate(d.getUTCDate() + n);
    return dayKey(d);
  }
  function weekdayOf(iso) {           // 0=월 … 6=일
    return (dayParse(iso).getUTCDay() + 6) % 7;
  }
  function todayKey() {
    var n = new Date();
    return n.getFullYear() + "-" +
      ("0" + (n.getMonth() + 1)).slice(-2) + "-" +
      ("0" + n.getDate()).slice(-2);   // 사용자가 보는 '오늘'은 로컬 기준
  }
  function relDays(iso) {
    if (!iso) return null;
    return Math.round((dayParse(todayKey()) - dayParse(iso)) / 86400000);
  }
  function relativeTime(value, now) {
    var at = new Date(value).getTime();
    var elapsed = Math.max(0, (now == null ? Date.now() : Number(now)) - at);
    if (!isFinite(at)) return "—";
    if (elapsed < 60000) return "방금";
    if (elapsed < 3600000) return Math.floor(elapsed / 60000) + "분 전";
    if (elapsed < 86400000) return Math.floor(elapsed / 3600000) + "시간 전";
    return Math.floor(elapsed / 86400000) + "일 전";
  }
  function recentSessionWarning(entry, now) {
    return !!entry && entry.ctx >= 100000 &&
      (now == null ? Date.now() : Number(now)) - new Date(entry.last).getTime() > 3600000;
  }
  function recentSessionCellText(entries, now) {
    if (!entries.length) return { main: "—", warning: "" };
    var newest = entries[0];
    return {
      main: relativeTime(newest.last, now) + " · 컨텍스트 " + fmt(newest.ctx) +
        (entries.length > 1 ? " · 이전 세션 " + (entries.length - 1) + "개" : ""),
      warning: recentSessionWarning(newest, now) ? "재개하면 약 " + fmt(newest.ctx) + " 다시 씀" : ""
    };
  }

  // ------------------------------------------------------------ sample data
  function makeSample() {
    var seed = 20260909;
    function rnd() { seed = (seed * 1103515245 + 12345) % 2147483648; return seed / 2147483648; }
    var specs = [
      { id: "sample-a", label: "회사-노트북", os: "macOS 15", days: 210, w: 1.0, hours: [9,10,11,13,14,15,16,17] },
      { id: "sample-b", label: "집-데스크탑", os: "Windows 11", days: 210, w: 0.55, hours: [20,21,22,23,0,1] },
      { id: "sample-c", label: "빌드-서버",   os: "Ubuntu 24.04", days: 120, w: 0.3, hours: [2,3,4,9,14] }
    ];
    var models = [
      ["claude-opus-5", 0.34],
      ["claude-sonnet-5", 0.29],
      ["claude-opus-4-8", 0.17],
      ["claude-fable-5", 0.12],
      ["claude-haiku-4-5-20251001", 0.08]
    ];
    var projects = ["moonlog", "photo-app", "api-gateway", "scratch", "etl-jobs"];
    var today = todayKey();
    return specs.map(function (s) {
      var daily = {}, dailyModels = {}, mAgg = {}, pAgg = {}, hours = new Array(24).fill(0);
      var wh = []; for (var q = 0; q < 7; q++) wh.push(new Array(24).fill(0));
      var sessions = 0, first = null;
      for (var d = s.days; d >= 0; d--) {
        var day = dayAdd(today, -d);
        var wd = weekdayOf(day);
        var idle = rnd() < (wd >= 5 ? 0.55 : 0.16) * (2 - s.w);
        if (idle) continue;
        if (!first) first = day;
        var ramp = 0.45 + 0.55 * (1 - d / s.days);
        var msgs = Math.round((14 + rnd() * 70) * s.w * ramp);
        var cr = Math.round(msgs * (32000 + rnd() * 46000));
        var cw = Math.round(msgs * (900 + rnd() * 2600));
        var ip = Math.round(msgs * (18 + rnd() * 42));
        var op = Math.round(msgs * (240 + rnd() * 720));
        var cw1 = Math.round(cw * (0.16 + rnd() * 0.12));
        var cw5 = Math.round(cw * (0.62 + rnd() * 0.08));
        var th = Math.round(op * (0.24 + rnd() * 0.32));
        var ses = 1 + Math.round(rnd() * 3 * s.w);
        sessions += ses;
        daily[day] = { i: ip, o: op, cw: cw, cr: cr, cw1: cw1, cw5: cw5, th: th, m: msgs, s: ses };
        var mi = rnd(); var acc = 0, mm = models[0][0];
        for (var k = 0; k < models.length; k++) { acc += models[k][1]; if (mi <= acc) { mm = models[k][0]; break; } }
        dailyModels[day] = {}; dailyModels[day][mm] = ip + op + cw + cr;
        var b = mAgg[mm] || (mAgg[mm] = { i: 0, o: 0, cw: 0, cr: 0, cw1: 0, cw5: 0, th: 0, m: 0 });
        b.i += ip; b.o += op; b.cw += cw; b.cr += cr; b.cw1 += cw1; b.cw5 += cw5; b.th += th; b.m += msgs;
        var pn = projects[Math.floor(rnd() * projects.length)];
        var pb = pAgg[pn] || (pAgg[pn] = { i: 0, o: 0, cw: 0, cr: 0, cw1: 0, cw5: 0, th: 0, m: 0, last: day });
        pb.i += ip; pb.o += op; pb.cw += cw; pb.cr += cr; pb.cw1 += cw1; pb.cw5 += cw5; pb.th += th; pb.m += msgs; pb.last = day;
        for (var h = 0; h < msgs; h++) {
          var hh = s.hours[Math.floor(rnd() * s.hours.length)];
          hours[hh]++; wh[wd][hh]++;
        }
      }
      var tot = { i: 0, o: 0, cw: 0, cr: 0, cw1: 0, cw5: 0, th: 0, m: 0 };
      Object.keys(daily).forEach(function (d2) {
        ["i","o","cw","cr","cw1","cw5","th","m"].forEach(function (k2) { tot[k2] += daily[d2][k2]; });
      });
      tot.total = tot.i + tot.o + tot.cw + tot.cr;
      tot.sessions = sessions;
      tot.active_days = Object.keys(daily).length;

      // 예시에도 시간별·최근 세션·Codex 를 채워 새 섹션이 비어 보이지 않게 한다
      var hourly = {}, recent = {}, nowMs = Date.now(), weekAgo = dayAdd(today, -7);
      Object.keys(daily).forEach(function (d3) {
        if (d3 < weekAgo) return;
        s.hours.forEach(function (hh) {
          var hb = {};
          ["i","o","cw","cr","cw1","cw5","th","m"].forEach(function (k3) {
            hb[k3] = Math.round(daily[d3][k3] / s.hours.length);
          });
          hourly[d3 + "T" + ("0" + hh).slice(-2)] = hb;
        });
      });
      Object.keys(pAgg).forEach(function (pn2) {
        if (pAgg[pn2].last < weekAgo) return;
        var list = [], at = nowMs - Math.floor(rnd() * 6) * 3600000;
        for (var r = 0, cnt = 1 + Math.floor(rnd() * 3); r < cnt; r++) {
          list.push({ last: new Date(at).toISOString(), ctx: Math.round(60000 + rnd() * 840000), m: 20 + Math.floor(rnd() * 400) });
          at -= Math.round((2 + rnd() * 30) * 3600000);
        }
        recent[pn2] = list;
      });
      var out = {
        schema: 2, sample: true,
        generated_at: new Date(Date.now() - Math.floor(rnd() * 5) * 3600000).toISOString(),
        tz: "Asia/Seoul",
        machine: { id: s.id, label: s.label, hostname: s.id, os: s.os },
        range: { first: first, last: today },
        totals: tot, daily: daily, daily_models: dailyModels,
        models: mAgg, projects: pAgg, hours: hours, weekday_hour: wh,
        hourly: hourly, recent_sessions: recent
      };
      if (s.id === "sample-a") {
        var cdaily = {}, ctot = { i: 0, o: 0, cw: 0, cr: 0, cw1: 0, cw5: 0, th: 0, m: 0 };
        for (var cd = 30; cd >= 0; cd--) {
          if (rnd() < 0.3) continue;
          var creq = 20 + Math.floor(rnd() * 180);
          var cb = { i: creq * 900, o: creq * 350, cw: 0, cr: creq * 21000, cw1: 0, cw5: 0, th: creq * 140, m: creq };
          cdaily[dayAdd(today, -cd)] = cb;
          Object.keys(ctot).forEach(function (k4) { ctot[k4] += cb[k4]; });
        }
        ctot.total = ctot.i + ctot.o + ctot.cw + ctot.cr;
        out.codex = { daily: cdaily, totals: ctot, limits: {
          at: new Date(nowMs - 1800000).toISOString(), plan: "plus",
          windows: [{ window_minutes: 10080, used_percent: 23, peak_percent: 31,
                      resets_at: Math.floor(nowMs / 1000) + 3 * 86400 }] } };
      }
      return out;
    });
  }

  // ------------------------------------------------------------ derive
  function activeMachines() {
    return Object.keys(state.machines)
      .filter(function (id) { return !state.off[id]; })
      .sort(function (a, b) {
        return (state.machines[b].totals.total || 0) - (state.machines[a].totals.total || 0);
      });
  }
  function allMachines() {
    return Object.keys(state.machines).sort(function (a, b) {
      return (state.machines[b].totals.total || 0) - (state.machines[a].totals.total || 0);
    });
  }
  var _colorCache = null;
  function colorOf(id) {
    if (!_colorCache) {
      _colorCache = {};
      allMachines().forEach(function (m, i) {
        _colorCache[m] = cvar(SERIES[i % SERIES.length]);
      });
    }
    return _colorCache[id] || cvar(SERIES[0]);
  }

  function derive() {
    var ids = activeMachines();
    var lastDay = null;
    ids.forEach(function (id) {
      var r = state.machines[id].range || {};
      if (r.last && (!lastDay || r.last > lastDay)) lastDay = r.last;
    });
    var today = todayKey();
    var endDay = lastDay && lastDay > today ? lastDay : today;
    var from = null;
    if (state.range !== "all") from = dayAdd(endDay, -(parseInt(state.range, 10) - 1));

    var daySet = {};
    ids.forEach(function (id) {
      Object.keys(state.machines[id].daily || {}).forEach(function (d) {
        if (!from || d >= from) daySet[d] = 1;
      });
    });
    var days = Object.keys(daySet).sort();

    // continuous axis for fixed windows
    var axis = days;
    if (from) {
      axis = [];
      var d = from;
      var guard = 4000;                    // 날짜 계산이 어긋나도 멈추지 않도록
      while (d <= endDay && guard-- > 0) {
        axis.push(d);
        var next = dayAdd(d, 1);
        if (next <= d) break;              // 전진하지 않으면 즉시 중단
        d = next;
      }
    }

    var rows = axis.map(function (day) {
      var per = {}, tot = 0, msgs = 0, ses = 0, cr = 0;
      ids.forEach(function (id) {
        var b = (state.machines[id].daily || {})[day];
        if (!b) return;
        var t = (b.i || 0) + (b.o || 0) + (b.cw || 0) + (b.cr || 0);
        if (t) per[id] = t;
        tot += t; msgs += b.m || 0; ses += b.s || 0; cr += b.cr || 0;
      });
      return { day: day, per: per, total: tot, msgs: msgs, sessions: ses, cr: cr };
    });

    var comp = { i: 0, o: 0, cw: 0, cr: 0, cw1: 0, cw5: 0, th: 0 }, msgs = 0, sessions = 0;
    var models = {}, projects = {}, hours = new Array(24).fill(0);
    var wh = []; for (var q = 0; q < 7; q++) wh.push(new Array(24).fill(0));
    var inWindow = !!from;

    ids.forEach(function (id) {
      var M = state.machines[id];
      Object.keys(M.daily || {}).forEach(function (day) {
        if (from && day < from) return;
        var b = M.daily[day];
        comp.i += b.i || 0; comp.o += b.o || 0; comp.cw += b.cw || 0; comp.cr += b.cr || 0;
        comp.cw1 += b.cw1 || 0; comp.cw5 += b.cw5 || 0; comp.th += b.th || 0;
        msgs += b.m || 0; sessions += b.s || 0;
        var dm = (M.daily_models || {})[day] || {};
        Object.keys(dm).forEach(function (mo) { models[mo] = (models[mo] || 0) + dm[mo]; });
      });
      // 프로젝트·시간대는 머신 전체 집계만 제공되므로 창 필터 시 근사 비율을 적용
      var scale = 1;
      if (inWindow) {
        var win = 0, all = M.totals.total || 0;
        Object.keys(M.daily || {}).forEach(function (day) {
          if (day < from) return;
          var b = M.daily[day];
          win += (b.i || 0) + (b.o || 0) + (b.cw || 0) + (b.cr || 0);
        });
        scale = all ? win / all : 0;
      }
      Object.keys(M.projects || {}).forEach(function (p) {
        var b = M.projects[p];
        var t = ((b.i || 0) + (b.o || 0) + (b.cw || 0) + (b.cr || 0)) * scale;
        var e = projects[p] || (projects[p] = { t: 0, m: 0, last: null });
        e.t += t; e.m += (b.m || 0) * scale;
        if (b.last && (!e.last || b.last > e.last)) e.last = b.last;
      });
      (M.hours || []).forEach(function (v, h) { hours[h] += v * scale; });
      (M.weekday_hour || []).forEach(function (row, w) {
        (row || []).forEach(function (v, h) { wh[w][h] += v * scale; });
      });
    });

    var total = comp.i + comp.o + comp.cw + comp.cr;
    var active = rows.filter(function (r) { return r.total > 0; });
    var streak = 0, best = 0, run = 0, prev = null;
    active.forEach(function (r) {
      run = (prev && dayAdd(prev, 1) === r.day) ? run + 1 : 1;
      if (run > best) best = run;
      prev = r.day;
    });
    if (prev && (relDays(prev) <= 1)) streak = run;

    return {
      ids: ids, rows: rows, active: active, total: total, comp: comp,
      msgs: msgs, sessions: sessions, models: models, projects: projects,
      hours: hours, wh: wh, streak: streak, best: best, approx: inWindow,
      first: active.length ? active[0].day : null,
      last: active.length ? active[active.length - 1].day : null, from: from
    };
  }

  // ------------------------------------------------------------ render
  var lastTiming = "";
  function render() {
    var t0 = (window.performance || Date).now();
    dropStyleCache();
    var D = derive();
    var t1 = (window.performance || Date).now();
    renderHeader(D);
    renderChips();
    document.querySelector(".wrap").classList.toggle("claude-off", claudeHidden());
    renderStats(D);
    renderCodex(D);
    renderLimitHits(D);
    renderDaily(D);
    renderContext(D);
    renderComp(D);
    renderModels(D);
    renderMachines(D);
    renderProjects(D);
    renderHeat(D);
    renderBanner();
    document.getElementById("btnExport").hidden = state.sample;
    var t2 = (window.performance || Date).now();

    var days = 0, projects = {}, models = {};
    Object.keys(state.machines).forEach(function (id) {
      var M = state.machines[id];
      days += Object.keys(M.daily || {}).length;
      Object.keys(M.projects || {}).forEach(function (k) { projects[k] = 1; });
      Object.keys(M.models || {}).forEach(function (k) { models[k] = 1; });
    });
    lastTiming =
      "계산 " + (t1 - t0).toFixed(0) + "ms · 그리기 " + (t2 - t1).toFixed(0) + "ms · " +
      "머신 " + Object.keys(state.machines).length + " · 일자 " + days + " · " +
      "프로젝트 " + Object.keys(projects).length + " · 모델 " + Object.keys(models).length;
    var dg = document.getElementById("diag");
    if (dg) dg.textContent = lastTiming;
    if (window.console && window.console.log) console.log("[토큰미터] " + lastTiming);
  }

  function renderHeader(D) {
    document.getElementById("meterTotal").textContent = fmt(D.total);
    document.getElementById("meterUnit").textContent = "토큰 · " + comma(Math.round(D.total));
    document.getElementById("meterRange").textContent =
      D.first ? (D.first + " → " + D.last) : "데이터 없음";
  }

  function renderBanner() {
    var b = document.getElementById("banner");
    b.textContent = "";
    if (state.scanning) {
      b.hidden = false;
      b.appendChild(el("b", null, "처음 스캔 중"));
      var n = Math.round(state.scanElapsed || 0);
      b.appendChild(document.createTextNode(
        " — 트랜스크립트 전체를 읽고 있습니다 (" + n + "초 경과). "
        + "끝나면 자동으로 화면이 채워집니다. 갱신은 백그라운드에서 돌기 때문에 "
        + "이후로는 화면이 멈추지 않습니다."));
      return;
    }
    if (state.sample) {
      b.hidden = false;
      b.appendChild(el("b", null, "예시 데이터"));
      b.appendChild(document.createTextNode(
        "입니다 — 실제 수치가 아닙니다. 아래에서 수집 JSON을 불러오면 예시는 사라집니다."));
      return;
    }
    var stale = allMachines().filter(function (id) {
      var r = relDays((state.machines[id].generated_at || "").slice(0, 10));
      return r != null && r >= 2;
    });
    if (stale.length) {
      b.hidden = false;
      b.appendChild(el("b", null, "오래된 스냅샷"));
      b.appendChild(document.createTextNode(
        " — " + stale.map(function (id) { return state.machines[id].machine.label; }).join(", ") +
        " 은(는) 2일 이상 갱신되지 않았습니다. 해당 머신에서 수집기를 다시 실행하세요."));
      return;
    }
    b.hidden = true;
  }

  function hasAnyCodex() {
    return allMachines().some(function (id) { return state.machines[id].codex; });
  }
  // Codex 기록이 없어지면 Claude 를 다시 켤 칩도 없으니 꺼 둔 채로 두지 않는다
  function claudeHidden() { return !!state.claudeOff && hasAnyCodex(); }

  function renderChips() {
    var box = document.getElementById("machineChips");
    box.textContent = "";
    var ids = allMachines();
    // 한 줄은 Claude/Codex, 다음 줄은 기기. 줄마다 하나는 켜 둬야 하므로 각자 따로 고를 수 있다
    function row() {
      var r = el("div");
      r.style.cssText = "display:flex;flex-wrap:wrap;gap:8px";
      box.appendChild(r);
      return r;
    }
    var rowKind = hasAnyCodex() ? row() : null;
    var rowMachine = ids.length > 1 ? row() : null;
    if (rowMachine) ids.forEach(function (id) {
      var on = !state.off[id];
      var c = el("button", "chip");
      c.type = "button";
      c.setAttribute("aria-pressed", on ? "true" : "false");
      var dot = el("span", "dot");
      dot.style.background = colorOf(id);
      c.appendChild(dot);
      c.appendChild(document.createTextNode(state.machines[id].machine.label));
      c.onclick = function () {
        if (on && activeMachines().length === 1) return;
        state.off[id] = on; render();
      };
      rowMachine.appendChild(c);
    });
    // Claude(화면 전체)와 Codex(일별 그래프 선)를 따로 켜고 끈다. 둘 다 끌 수는 없다
    if (!rowKind) return;
    [["claudeOff", "Claude", "--ink-mute", "codexOff"],
     ["codexOff", "Codex", CODEX_VAR, "claudeOff"]].forEach(function (t) {
      var cc = el("button", "chip");
      cc.type = "button";
      cc.setAttribute("aria-pressed", state[t[0]] ? "false" : "true");
      var cd = el("span", "dot");
      cd.style.background = cvar(t[2]);
      cc.appendChild(cd);
      cc.appendChild(document.createTextNode(t[1]));
      cc.onclick = function () {
        if (!state[t[0]] && state[t[3]]) return;
        state[t[0]] = !state[t[0]]; render();
      };
      rowKind.appendChild(cc);
    });
  }

  function renderStats(D) {
    var box = document.getElementById("stats");
    box.textContent = "";
    var items = [
      ["활성 일수", String(D.active.length), "일"],
      ["연속", D.streak + " / " + D.best, "현재 / 최장"],
      ["세션", comma(D.sessions), ""],
      ["메시지", comma(D.msgs), ""],
      ["머신", String(D.ids.length) + " / " + allMachines().length, "활성 / 전체"],
      ["일 평균", fmt(D.active.length ? D.total / D.active.length : 0), "토큰"],
      ["턴당 컨텍스트", D.msgs ? fmt(D.comp.cr / D.msgs) : "—", "토큰"]
    ];
    items.forEach(function (it) {
      var s = el("div", "stat");
      s.appendChild(el("div", "lbl", it[0]));
      s.appendChild(el("span", "v", it[1]));
      if (it[2]) s.appendChild(el("span", "u", it[2]));
      box.appendChild(s);
    });
  }

  function windowName(minutes) {
    if (minutes === 10080) return "주간";
    if (minutes === 300) return "5시간";
    return comma(minutes) + "분";
  }

  function localTime(value) {
    if (!value) return "—";
    var d = typeof value === "number" ? new Date(value * 1000) : new Date(value);
    return isNaN(d.getTime()) ? "—" : d.toLocaleString("ko-KR", {
      month:"numeric", day:"numeric", hour:"2-digit", minute:"2-digit"
    });
  }

  function localDayKey(d) {
    return dayKey(new Date(Date.UTC(d.getFullYear(), d.getMonth(), d.getDate())));
  }

  // 상태줄이 받은 실제값. 주간·5시간을 따로 고른다 ― 리셋이 지난 창은 Codex 처럼 stale 로 표시한다.
  function latestClaudeLimits(now) {
    var best = {weekly:null, fiveHour:null};
    Object.keys(state.machines).forEach(function (id) {
      var payload = state.machines[id], limits = payload.claude_limits;
      if (!limits) return;
      var at = new Date(limits.recorded_at).getTime();
      if (!isFinite(at)) return;
      [["seven_day", "weekly"], ["five_hour", "fiveHour"]].forEach(function (pair) {
        var w = limits[pair[0]];
        if (!w) return;
        if (best[pair[1]] && at <= best[pair[1]].at) return;
        best[pair[1]] = {
          at: at, recorded_at: limits.recorded_at, pct: Number(w.used_percentage), resets_at: w.resets_at,
          stale: Number(w.resets_at) * 1000 <= now.getTime(),
          machine: (payload.machine && payload.machine.label) || id,
          scoped: limits.scoped || [], breakdown: limits.weekly_breakdown || []
        };
      });
    });
    return best.weekly || best.fiveHour ? best : null;
  }

  // 한도 미터 색: 75% 이상 노랑, 90% 이상 빨강
  function limitLevel(pct) { return pct >= 90 ? "danger" : pct >= 75 ? "warn" : ""; }

  // 한도 창에서 지금이 어디쯤인지. 채운 막대가 이 선을 넘으면 시간보다 빨리 쓰는 중이다.
  // 리셋이 지났거나 창 길이를 모르면 null.
  function paceOf(resetsAt, minutes, nowMs) {
    var total = Number(minutes) * 60000, left = Number(resetsAt) * 1000 - nowMs;
    if (!(total > 0) || !(left > 0) || !resetsAt) return null;
    var past = Math.max(0, total - left), m = Math.floor(past / 60000), text;
    if (minutes >= 2880) {
      text = Math.round(minutes / 1440) + "일 중 " + (Math.floor(m / 1440) + 1) + "일째";
    } else {
      var hm = function (v) {
        var h = Math.floor(v / 60), rest = v % 60;
        return (h ? h + "시간" : "") + (h && rest ? " " : "") + (rest || !h ? rest + "분" : "");
      };
      text = hm(Math.round(minutes)) + " 중 " + hm(m);
    }
    return {pct: past / total * 100, text: "현재: " + text};
  }

  function drawPace(bar, pace) {
    var line = bar.querySelector("b"), label = bar.nextElementSibling;
    if (line) bar.removeChild(line);
    if (label) label.parentNode.removeChild(label);
    if (!pace) return;
    line = el("b"); line.style.left = pace.pct + "%"; bar.appendChild(line);
    // 왼쪽 끝에선 왼쪽, 오른쪽 끝에선 오른쪽에 맞춰져 화면 밖으로 안 나간다
    label = el("div", "pace-label", pace.text);
    label.style.left = pace.pct + "%"; label.style.transform = "translateX(-" + pace.pct + "%)";
    bar.parentNode.appendChild(label);
  }

  function renderClaudeLimits() {
    var now = new Date(), live = latestClaudeLimits(now), lw = live && live.weekly, l5 = live && live.fiveHour;
    var meter = function (key, label, value, minutes) {
      var box = document.getElementById("claude" + key + "Meter");
      box.hidden = !value;
      if (!value) return;
      box.className = "limit-meter cl " + (value.stale ? "stale" : limitLevel(value.pct));   // Codex 와 같이 만료된 창은 색을 안 입힌다
      document.getElementById("claude" + key + "Text").textContent = "Claude " + label + " " + Math.round(value.pct) +
        "% · 리셋 " + localTime(value.resets_at) + " · " + relativeTime(value.recorded_at, now.getTime()) + " · " + value.machine +
        (value.stale ? " · 만료됨" : "");
      var fill = document.getElementById("claude" + key + "Fill");
      fill.style.width = Math.max(0, Math.min(100, value.pct)) + "%";
      drawPace(fill.parentNode, paceOf(value.resets_at, minutes, now.getTime()));
    };
    meter("Five", "5시간", l5, 300);
    meter("Weekly", "주간", lw, 10080);

    // 세부 한도: 주간 값과 같은 기록에서 온 모델별 한도·사용처별 몫. 기본 접힘.
    var fold = document.getElementById("claudeDetail"), body = document.getElementById("claudeDetailBody");
    var scoped = lw ? lw.scoped : [], parts = lw ? lw.breakdown.filter(function (r) { return r.used_percentage > 0; }) : [];
    fold.hidden = !scoped.length && !parts.length;
    body.textContent = "";
    if (fold.hidden) return;
    scoped.forEach(function (r) {
      var stale = Number(r.resets_at) * 1000 <= now.getTime();
      var row = el("div", "limit-meter " + (stale ? "stale" : limitLevel(r.used_percentage)));
      row.appendChild(el("div", null, "Claude " + r.label + " 주간 " + Math.round(r.used_percentage) + "% · 리셋 " +
        localTime(r.resets_at) + (stale ? " · 만료됨" : "")));
      var bar = el("div", "mini"), fill = el("i");
      fill.style.width = Math.max(0, Math.min(100, r.used_percentage)) + "%";
      bar.appendChild(fill);
      row.appendChild(bar);
      drawPace(bar, paceOf(r.resets_at, 10080, now.getTime()));
      body.appendChild(row);
    });
    if (parts.length) body.appendChild(el("div", "note", "주간 한도 중 " + parts.map(function (r) {
      return r.label + " " + Math.round(r.used_percentage) + "%";
    }).join(" · ")));
    document.getElementById("claudeDetailSum").textContent = "Claude 세부 한도 · " +
      scoped.map(function (r) { return r.label + " " + Math.round(r.used_percentage) + "%"; })
        .concat(parts.length ? [parts.length + "개 사용처"] : []).join(" · ");
  }

  function renderCodex(D) {
    var section = document.getElementById("codexSection");
    var totals = {i:0, cr:0, cw:0, o:0, th:0, m:0}, newest = null, newestId = null;
    D.ids.forEach(function (id) {
      var C = state.machines[id].codex;
      if (!C) return;
      Object.keys(C.daily || {}).forEach(function (day) {
        if (D.from && day < D.from) return;
        var b = C.daily[day];
        Object.keys(totals).forEach(function (k) { totals[k] += b[k] || 0; });
      });
      var l = C.limits;
      // 창이 빈 보고는 normalizePayload 가 이미 뺐다.
      if (l && (!newest || (l.at || "") > (newest.at || ""))) { newest = l; newestId = id; }
    });
    var loaded = Object.keys(state.machines);
    var hasCodex = loaded.some(function (id) {
      var C = state.machines[id].codex;
      return C && (Object.keys(C.daily || {}).length || C.limits);
    });
    // Claude 기록만 있어도 섹션(아래 토큰 표)은 보인다. 한도 미터는 값이 있을 때만 renderClaudeLimits 가 켠다.
    var has = hasCodex || D.msgs > 0 || !!latestClaudeLimits(new Date());
    section.hidden = !has;
    if (!has) return;
    renderClaudeLimits();
    var limits = document.getElementById("codexLimits"); limits.textContent = "";
    if (newest) {
      (newest.windows || []).forEach(function (w) {
        var stale = w.resets_at && w.resets_at * 1000 < Date.now();
        var last = Number(w.used_percent || 0);
        var peak = Math.max(Number(w.peak_percent || 0), last);
        var row = el("div", "limit-meter " + (stale ? "stale" : limitLevel(peak)));   // 만료된 창은 지금 상태가 아니라 색을 안 입힌다
        row.appendChild(el("div", null, "Codex " + windowName(w.window_minutes) + " " +
          Math.round(peak) + "%" + (peak - last >= 1 ? " (최근 보고 " + Math.round(last) + "%)" : "") +
          " · 리셋 " + localTime(w.resets_at) + " · " + relativeTime(newest.at) +
          " · " + state.machines[newestId].machine.label + (stale ? " · 만료됨" : "")));
        var mini = el("div", "mini"), fill = el("i");
        fill.style.width = Math.max(0, Math.min(100, peak)) + "%";
        mini.appendChild(fill); row.appendChild(mini); limits.appendChild(row);
        drawPace(mini, paceOf(w.resets_at, w.window_minutes, Date.now()));
      });
    }
    var tbl = document.getElementById("codexTable"); tbl.textContent = "";
    var head = el("tr"); ["구분", "Claude", "Codex", "비고"].forEach(function (h, i) {
      head.appendChild(el("th", i === 1 || i === 2 ? "r" : null, h));
    }); tbl.appendChild(head);
    var cl = D.comp;
    [["입력", cl.i, totals.i, "캐시 제외"],
     ["캐시 읽기", cl.cr, totals.cr, "Codex는 캐시된 입력"],
     ["캐시 쓰기", cl.cw, totals.cw, ""],
     ["출력", cl.o, totals.o, ""],
     ["↳ 그중 추론", cl.th, totals.th, "출력의 부분집합"],
     ["요청", D.msgs, totals.m, "회"]].forEach(function (r) {
      var tr = el("tr"); tr.appendChild(el("td", null, r[0]));
      tr.appendChild(el("td", "r", comma(r[1] || 0)));
      tr.appendChild(el("td", "r", r[2] ? comma(r[2]) : "—"));
      tr.appendChild(el("td", "mut", r[3])); tbl.appendChild(tr);
    });
    document.getElementById("codexNote").textContent = D.from ? "선택 기간" : "전체 기간";
  }

  function renderLimitHits(D) {
    var section = document.getElementById("limitSection"), hits = [];
    D.ids.forEach(function (id) {
      (state.machines[id].limit_hits || []).forEach(function (hit) {
        if (D.from && !(hit.timestamp && localDayKey(new Date(hit.timestamp)) >= D.from)) return;   // 기록은 UTC, D.from 은 로컬 날짜
        hits.push({hit:hit, id:id});
      });
    });
    hits.sort(function (a, b) { return (b.hit.timestamp || "").localeCompare(a.hit.timestamp || ""); });
    section.hidden = !hits.length;
    if (!hits.length) return;
    document.getElementById("limitNote").textContent = hits.length + "건";
    var tbl = document.getElementById("limitTable"); tbl.textContent = "";
    var head = el("tr"); ["시각", "창 종류", "리셋 시각", "추가 사용", "막힘 이유", "세션 · 프로젝트"].forEach(function (h) {
      head.appendChild(el("th", null, h));
    }); tbl.appendChild(head);
    hits.forEach(function (x) {
      var h = x.hit, tr = el("tr");
      tr.appendChild(el("td", "mut", localTime(h.timestamp)));
      tr.appendChild(el("td", null, h.rateLimitType === "five_hour" ? "5시간" :
        h.rateLimitType === "weekly" ? "주간" : (h.rateLimitType || "—")));
      tr.appendChild(el("td", "mut", localTime(h.resetsAt)));
      tr.appendChild(el("td", null, h.isUsingOverage ? "사용" : "미사용"));
      tr.appendChild(el("td", "mut", h.overageDisabledReason || h.overageStatus || h.status || "—"));
      tr.appendChild(el("td", "mut", (h.session || "—") + " · " + (h.project || "—") +
        " · " + state.machines[x.id].machine.label));
      tbl.appendChild(tr);
    });
  }

  // ---- daily stacked bars
  var dailyGeom = null;
  function renderDaily(D) {
    var box = document.getElementById("dailyBox");
    var svg = document.getElementById("dailySvg");
    var W = Math.max(320, box.clientWidth || 900);
    _lastW = box.clientWidth || W;
    var H = 240;
    var rows = D.rows;

    // Codex 는 캐시 개념도 단가도 달라서 Claude 막대에 더하면 안 된다.
    // 날짜 축만 공유하고 오른쪽 축에 별도 선으로 얹는다.
    var codexBy = {}, codexMax = 0;
    if (!state.codexOff) D.ids.forEach(function (id) {
      var C = state.machines[id].codex;
      if (!C || !C.daily) return;
      Object.keys(C.daily).forEach(function (day) {
        var b = C.daily[day];
        var v = (b.i || 0) + (b.o || 0) + (b.cw || 0) + (b.cr || 0);
        if (v) codexBy[day] = (codexBy[day] || 0) + v;
      });
    });
    rows.forEach(function (r) { if (codexBy[r.day] > codexMax) codexMax = codexBy[r.day]; });
    var hasCodex = codexMax > 0;
    var showClaude = !claudeHidden();

    var padL = 46, padR = hasCodex ? 48 : 10, padT = 12, padB = 26;
    var iw = W - padL - padR, ih = H - padT - padB;
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.setAttribute("height", H);
    svg.textContent = "";

    document.getElementById("dailyNote").textContent =
      !rows.length ? "" : !showClaude ? rows.length + "일 · Codex 만" :
      rows.length + "일 · 머신별 누적" + (hasCodex ? " · Codex 는 오른쪽 축" : "");

    if (!rows.length) { dailyGeom = null; return; }

    var max = 0;
    rows.forEach(function (r) { if (r.total > max) max = r.total; });
    if (max <= 0) max = 1;
    var step = Math.pow(10, Math.floor(Math.log10(max)));
    var top = Math.ceil(max / step) * step;
    if (top / max > 1.6) top = Math.ceil(max / (step / 2)) * (step / 2);

    var muted = cvar("--ink-mute"), rule = cvar("--rule-soft"), paper = cvar("--paper");

    // gridlines + y labels
    [0, 0.5, 1].forEach(function (f) {
      var y = padT + ih - ih * f;
      svg.appendChild(svgEl("line", {
        x1: padL, x2: W - padR, y1: y, y2: y, stroke: rule, "stroke-width": 1
      }));
      if (!showClaude) return;  // Claude 를 끄면 왼쪽 축 숫자도 뺀다
      var t = svgEl("text", {
        x: padL - 8, y: y + 3.5, fill: muted, "text-anchor": "end",
        "font-family": "var(--mono)", "font-size": 10
      });
      t.textContent = f === 0 ? "0" : fmt(top * f);
      svg.appendChild(t);
    });

    var n = rows.length;
    var bw = iw / n;
    var barW = Math.max(1, Math.min(18, bw - (bw > 4 ? 1.5 : 0.4)));
    var ids = D.ids;

    rows.forEach(function (r, i) {
      if (!r.total || !showClaude) return;
      var x = padL + bw * i + (bw - barW) / 2;
      var y = padT + ih;
      ids.forEach(function (id) {
        var v = r.per[id];
        if (!v) return;
        var h = (v / top) * ih;
        if (h < 0.7) h = 0.7;
        y -= h;
        svg.appendChild(svgEl("rect", {
          x: x.toFixed(2), y: y.toFixed(2), width: barW.toFixed(2), height: h.toFixed(2),
          fill: colorOf(id), rx: Math.min(2, barW / 2)
        }));
        if (ids.length > 1 && barW >= 3) {
          svg.appendChild(svgEl("rect", {
            x: x.toFixed(2), y: (y - 1).toFixed(2), width: barW.toFixed(2), height: 2,
            fill: paper
          }));
        }
      });
    });

    // Codex: 오른쪽 축에 점선. 막대와 더해서 읽는 값이 아니다.
    var codexTop = 0, codexColor = cvar(CODEX_VAR);
    if (hasCodex) {
      var cstep = Math.pow(10, Math.floor(Math.log10(codexMax)));
      codexTop = Math.ceil(codexMax / cstep) * cstep;
      if (codexTop / codexMax > 1.6) codexTop = Math.ceil(codexMax / (cstep / 2)) * (cstep / 2);
      [0, 0.5, 1].forEach(function (f) {
        var cy = padT + ih - ih * f;
        var ct = svgEl("text", {
          x: W - padR + 8, y: cy + 3.5, fill: codexColor, "text-anchor": "start",
          "font-family": "var(--mono)", "font-size": 10
        });
        ct.textContent = f === 0 ? "0" : fmt(codexTop * f);
        svg.appendChild(ct);
      });
      // 쓰지 않은 날은 0 으로 이어서, 첫 사용일부터 마지막 사용일까지 한 줄로 그린다.
      var cpath = "", cfirst = -1, clast = -1;
      rows.forEach(function (r, i) {
        if (codexBy[r.day]) { if (cfirst < 0) cfirst = i; clast = i; }
      });
      for (var ci = cfirst; cfirst >= 0 && ci <= clast; ci++) {
        var cx2 = padL + bw * ci + bw / 2;
        var cy2 = padT + ih - ((codexBy[rows[ci].day] || 0) / codexTop) * ih;
        cpath += (ci === cfirst ? "M" : "L") + cx2.toFixed(2) + " " + cy2.toFixed(2) + " ";
      }
      if (cpath) {
        svg.appendChild(svgEl("path", {
          d: cpath.trim(), fill: "none", stroke: codexColor, "stroke-width": 2,
          "stroke-dasharray": "4 3", "stroke-linecap": "round", "stroke-linejoin": "round"
        }));
      }
    }

    // x labels
    var ticks = Math.min(7, n, Math.max(2, Math.floor((W - padL - padR) / 56)));   // 좁은 화면에선 라벨이 겹치지 않게 줄인다
    var seen = {};
    for (var t2 = 0; t2 < ticks; t2++) {
      var idx = Math.round((n - 1) * (ticks === 1 ? 0 : t2 / (ticks - 1)));
      if (seen[idx]) continue;
      seen[idx] = 1;
      var lab = rows[idx].day.slice(5).replace("-", ".");
      var tx = padL + bw * idx + bw / 2;
      tx = Math.max(padL + 12, Math.min(W - padR - 12, tx));
      var te = svgEl("text", {
        x: tx, y: H - 8, fill: muted, "text-anchor": "middle",
        "font-family": "var(--mono)", "font-size": 10
      });
      te.textContent = lab;
      svg.appendChild(te);
    }

    // crosshair
    var cross = svgEl("line", {
      x1: 0, x2: 0, y1: padT, y2: padT + ih,
      stroke: cvar("--ink-mute"), "stroke-width": 1, "stroke-dasharray": "2 3", opacity: 0
    });
    svg.appendChild(cross);
    dailyGeom = { W: W, H: H, padL: padL, padT: padT, ih: ih, bw: bw, rows: rows, ids: ids,
                  cross: cross, svg: svg, codexBy: codexBy, codexColor: codexColor,
                  showClaude: showClaude };

    // legend
    var lg = document.getElementById("dailyLegend");
    lg.textContent = "";
    if (ids.length > 1 && showClaude) {
      ids.forEach(function (id) {
        var i2 = el("i");
        var b2 = el("b"); b2.style.background = colorOf(id);
        i2.appendChild(b2);
        i2.appendChild(document.createTextNode(state.machines[id].machine.label));
        lg.appendChild(i2);
      });
    }
    if (hasCodex) {
      var i3 = el("i");
      var b3 = el("b"); b3.style.background = codexColor;
      i3.appendChild(b3);
      i3.appendChild(document.createTextNode("Codex (오른쪽 축, 합산 아님)"));
      lg.appendChild(i3);
    }
  }

  function bindDailyHover() {
    var box = document.getElementById("dailyBox");
    var tip = document.getElementById("dailyTip");
    function hide() {
      tip.hidden = true;
      if (dailyGeom) dailyGeom.cross.setAttribute("opacity", 0);
    }
    box.addEventListener("mouseleave", hide);
    box.addEventListener("mousemove", function (ev) {
      if (!dailyGeom || !dailyGeom.rows.length) return;
      var g = dailyGeom;
      var rect = g.svg.getBoundingClientRect();
      var scale = rect.width / g.W;
      var px = (ev.clientX - rect.left) / scale;
      var i = Math.floor((px - g.padL) / g.bw);
      if (i < 0 || i >= g.rows.length) { hide(); return; }
      var r = g.rows[i];
      var cx = g.padL + g.bw * i + g.bw / 2;
      g.cross.setAttribute("x1", cx); g.cross.setAttribute("x2", cx);
      g.cross.setAttribute("opacity", r.total ? 0.5 : 0.25);

      tip.textContent = "";
      tip.appendChild(el("div", "t-day", r.day + " (" + WD[weekdayOf(r.day)] + ")"));
      tip.appendChild(el("div", "t-tot", g.showClaude ? fmt(r.total) + " 토큰" :
        "Codex " + fmt(g.codexBy[r.day] || 0) + " 토큰"));
      if (!g.showClaude) {
        // Codex 만 볼 때는 합계 줄 하나로 끝
      } else if (r.total) {
        var tb = el("table");
        g.ids.forEach(function (id) {
          var v = r.per[id]; if (!v) return;
          var tr = el("tr");
          var td1 = el("td");
          var sw = el("span", "sw"); sw.style.background = colorOf(id);
          td1.appendChild(sw);
          td1.appendChild(document.createTextNode(state.machines[id].machine.label));
          var td2 = el("td", null, fmt(v));
          tr.appendChild(td1); tr.appendChild(td2);
          tb.appendChild(tr);
        });
        var tr2 = el("tr");
        var c1 = el("td"); c1.style.color = "var(--ink-mute)";
        c1.textContent = "메시지 / 세션";
        var c2 = el("td", null, r.msgs + " / " + r.sessions);
        c2.style.color = "var(--ink-mute)";
        tr2.appendChild(c1); tr2.appendChild(c2);
        tb.appendChild(tr2);
        var cv = g.codexBy ? g.codexBy[r.day] : 0;
        if (cv) {
          var tr3 = el("tr");
          var d1 = el("td");
          var sw2 = el("span", "sw"); sw2.style.background = g.codexColor;
          d1.appendChild(sw2);
          d1.appendChild(document.createTextNode("Codex (합산 아님)"));
          var d2 = el("td", null, fmt(cv));
          tr3.appendChild(d1); tr3.appendChild(d2);
          tb.appendChild(tr3);
        }
        tip.appendChild(tb);
      } else {
        var cv0 = g.codexBy ? g.codexBy[r.day] : 0;
        tip.appendChild(el("div", "t-day",
          cv0 ? "Claude 사용 없음 · Codex " + fmt(cv0) : "사용 없음"));
      }
      tip.hidden = false;
      var bw2 = box.clientWidth, tw = tip.offsetWidth;
      var left = cx * scale + 14;
      if (left + tw > bw2) left = cx * scale - tw - 14;
      tip.style.left = Math.max(0, left) + "px";
      tip.style.top = "8px";
    });
  }

  // ---- context per turn line
  var contextGeom = null;
  function renderContext(D) {
    var box = document.getElementById("ctxBox");
    var svg = document.getElementById("ctxSvg");
    var W = Math.max(320, box.clientWidth || 900);
    _lastCtxW = box.clientWidth || W;
    var H = 240;
    var padL = 46, padR = 10, padT = 12, padB = 26;
    var iw = W - padL - padR, ih = H - padT - padB;
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.setAttribute("height", H);
    svg.textContent = "";

    var rows = D.rows;
    if (!rows.length) { contextGeom = null; return; }

    var values = rows.map(function (r) { return r.msgs > 0 ? r.cr / r.msgs : null; });
    var max = 0;
    values.forEach(function (v) { if (v != null && v > max) max = v; });
    if (max <= 0) max = 1;
    var step = Math.pow(10, Math.floor(Math.log10(max)));
    var top = Math.ceil(max / step) * step;
    if (top / max > 1.6) top = Math.ceil(max / (step / 2)) * (step / 2);

    var muted = cvar("--ink-mute"), rule = cvar("--rule-soft"), accent = cvar("--accent");

    [0, 0.5, 1].forEach(function (f) {
      var y = padT + ih - ih * f;
      svg.appendChild(svgEl("line", {
        x1: padL, x2: W - padR, y1: y, y2: y, stroke: rule, "stroke-width": 1
      }));
      var t = svgEl("text", {
        x: padL - 8, y: y + 3.5, fill: muted, "text-anchor": "end",
        "font-family": "var(--mono)", "font-size": 10
      });
      t.textContent = f === 0 ? "0" : fmt(top * f);
      svg.appendChild(t);
    });

    var n = rows.length;
    var bw = iw / n;
    var path = "";
    values.forEach(function (v, i) {
      if (v == null) return;
      var x = padL + bw * i + bw / 2;
      var y = padT + ih - (v / top) * ih;
      path += (i === 0 || values[i - 1] == null ? "M" : "L") + x.toFixed(2) + " " + y.toFixed(2) + " ";
    });
    if (path) {
      svg.appendChild(svgEl("path", {
        d: path.trim(), fill: "none", stroke: accent, "stroke-width": 2,
        "stroke-linecap": "round", "stroke-linejoin": "round"
      }));
      values.forEach(function (v, i) {
        if (v == null) return;
        var x = padL + bw * i + bw / 2;
        var y = padT + ih - (v / top) * ih;
        svg.appendChild(svgEl("circle", {
          cx: x.toFixed(2), cy: y.toFixed(2), r: 2.5, fill: accent
        }));
      });
    }

    var ticks = Math.min(7, n, Math.max(2, Math.floor((W - padL - padR) / 56)));   // 좁은 화면에선 라벨이 겹치지 않게 줄인다
    var seen = {};
    for (var t2 = 0; t2 < ticks; t2++) {
      var idx = Math.round((n - 1) * (ticks === 1 ? 0 : t2 / (ticks - 1)));
      if (seen[idx]) continue;
      seen[idx] = 1;
      var lab = rows[idx].day.slice(5).replace("-", ".");
      var tx = padL + bw * idx + bw / 2;
      tx = Math.max(padL + 12, Math.min(W - padR - 12, tx));
      var te = svgEl("text", {
        x: tx, y: H - 8, fill: muted, "text-anchor": "middle",
        "font-family": "var(--mono)", "font-size": 10
      });
      te.textContent = lab;
      svg.appendChild(te);
    }

    var cross = svgEl("line", {
      x1: 0, x2: 0, y1: padT, y2: padT + ih,
      stroke: muted, "stroke-width": 1, "stroke-dasharray": "2 3", opacity: 0
    });
    svg.appendChild(cross);
    contextGeom = {
      W: W, H: H, padL: padL, padT: padT, ih: ih, bw: bw,
      rows: rows, values: values, cross: cross, svg: svg
    };
  }

  function bindContextHover() {
    var box = document.getElementById("ctxBox");
    var tip = document.getElementById("ctxTip");
    function hide() {
      tip.hidden = true;
      if (contextGeom) contextGeom.cross.setAttribute("opacity", 0);
    }
    box.addEventListener("mouseleave", hide);
    box.addEventListener("mousemove", function (ev) {
      if (!contextGeom || !contextGeom.rows.length) return;
      var g = contextGeom;
      var rect = g.svg.getBoundingClientRect();
      var scale = rect.width / g.W;
      var px = (ev.clientX - rect.left) / scale;
      var i = Math.floor((px - g.padL) / g.bw);
      if (i < 0 || i >= g.rows.length) { hide(); return; }
      var r = g.rows[i], v = g.values[i];
      var cx = g.padL + g.bw * i + g.bw / 2;
      g.cross.setAttribute("x1", cx); g.cross.setAttribute("x2", cx);
      g.cross.setAttribute("opacity", v != null ? 0.5 : 0.25);

      tip.textContent = "";
      tip.appendChild(el("div", "t-day", r.day + " (" + WD[weekdayOf(r.day)] + ")"));
      if (v != null) {
        tip.appendChild(el("div", "t-tot", fmt(v) + " 토큰"));
      } else {
        tip.appendChild(el("div", "t-day", "사용 없음"));
      }
      tip.hidden = false;
      var bw2 = box.clientWidth, tw = tip.offsetWidth;
      var left = cx * scale + 14;
      if (left + tw > bw2) left = cx * scale - tw - 14;
      tip.style.left = Math.max(0, left) + "px";
      tip.style.top = "8px";
    });
  }

  // ---- composition
  function renderComp(D) {
    var bar = document.getElementById("comp");
    var tbl = document.getElementById("compTable");
    bar.textContent = ""; tbl.textContent = "";
    var total = D.total || 1;

    COMP.forEach(function (c) {
      var v = D.comp[c.k] || 0;
      var d = el("div");
      d.style.flexGrow = String(Math.max(v / total, 0.002));
      d.style.background = cvar(c.v);
      d.title = c.name + " " + fmt(v);
      bar.appendChild(d);
    });

    var head = el("tr");
    ["구분", "토큰", "비중"].forEach(function (h, i) {
      var th = el("th", i ? "r" : null, h);
      head.appendChild(th);
    });
    tbl.appendChild(head);
    // 부분집합 행은 부모 바로 아래에 두고, 비중도 부모 대비로 적는다
    function subsetRow(name, value, parent, parentName) {
      var tr = el("tr");
      tr.appendChild(el("td", "mut", "↳ " + name));
      tr.appendChild(el("td", "r mut", fmt(value)));
      tr.appendChild(el("td", "r mut", parentName + "의 " + pct(value, parent).toFixed(1) + "%"));
      tbl.appendChild(tr);
    }

    COMP.forEach(function (c) {
      var v = D.comp[c.k] || 0;
      var tr = el("tr");
      var td = el("td");
      var w = el("div", "mname");
      var dot = el("span", "dot"); dot.style.background = cvar(c.v);
      w.appendChild(dot);
      w.appendChild(document.createTextNode(c.name));
      td.appendChild(w);
      tr.appendChild(td);
      tr.appendChild(el("td", "r", fmt(v)));
      tr.appendChild(el("td", "r", pct(v, total).toFixed(1) + "%"));
      tbl.appendChild(tr);

      if (c.k === "cw" && ((D.comp.cw1 || 0) > 0 || (D.comp.cw5 || 0) > 0)) {
        subsetRow("1시간 캐시", D.comp.cw1 || 0, v, "캐시 쓰기");
        subsetRow("5분 캐시", D.comp.cw5 || 0, v, "캐시 쓰기");
        var remainder = v - (D.comp.cw1 || 0) - (D.comp.cw5 || 0);
        if (remainder >= Math.max(1000, v * 0.001)) subsetRow("미분류", remainder, v, "캐시 쓰기");
      }
      if (c.k === "o" && (D.comp.th || 0) > 0) subsetRow("thinking", D.comp.th, v, "출력");
    });

    var cacheShare = pct((D.comp.cr || 0) + (D.comp.cw || 0), total);
    var note =
      "프롬프트 캐시가 전체의 " + cacheShare.toFixed(1) +
      "%. 캐시 읽기는 새로 생성되는 토큰이 아니라 이전 컨텍스트를 다시 읽어들인 양입니다.";
    if ((D.comp.th || 0) > 0) {
      note += " 출력 중 " + pct(D.comp.th, D.comp.o || 0).toFixed(1) + "%가 thinking입니다.";
    }
    note += " 로컬 기록의 사용량 구성 참고치이며, 청구액이나 구독 한도를 뜻하지 않습니다.";
    document.getElementById("compNote").textContent = note;
  }

  // ---- models
  function renderModels(D) {
    var tbl = document.getElementById("modelTable");
    tbl.textContent = "";
    var arr = Object.keys(D.models).map(function (k) { return [k, D.models[k]]; })
      .sort(function (a, b) { return b[1] - a[1]; });
    document.getElementById("modelNote").textContent = arr.length + "종";
    var head = el("tr");
    ["모델", "", "토큰", "비중"].forEach(function (h, i) {
      head.appendChild(el("th", i >= 2 ? "r" : null, h));
    });
    tbl.appendChild(head);
    if (!arr.length) {
      var tr0 = el("tr");
      var td0 = el("td", "mut", "데이터 없음");
      td0.colSpan = 4; tr0.appendChild(td0); tbl.appendChild(tr0);
      return;
    }
    var max = arr[0][1] || 1;
    arr.slice(0, 8).forEach(function (p) {
      var tr = el("tr");
      tr.appendChild(el("td", null, shortModel(p[0])));
      var tdb = el("td");
      tdb.style.width = "40%";
      var mini = el("div", "mini");
      var fill = el("i");
      fill.style.width = Math.max(2, pct(p[1], max)) + "%";
      mini.appendChild(fill);
      tdb.appendChild(mini);
      tr.appendChild(tdb);
      tr.appendChild(el("td", "r", fmt(p[1])));
      tr.appendChild(el("td", "r", pct(p[1], D.total || 1).toFixed(1) + "%"));
      tbl.appendChild(tr);
    });
  }

  // ---- machines
  function sparkline(id, from) {
    var M = state.machines[id];
    var daily = M.daily || {};
    var days = Object.keys(daily).sort();
    if (from) days = days.filter(function (d) { return d >= from; });
    days = days.slice(-60);
    var svg = svgEl("svg", { class: "spark", viewBox: "0 0 108 24", "aria-hidden": "true" });
    if (!days.length) return svg;
    var vals = days.map(function (d) {
      var b = daily[d];
      return (b.i || 0) + (b.o || 0) + (b.cw || 0) + (b.cr || 0);
    });
    var max = Math.max.apply(null, vals) || 1;
    var w = 108 / days.length;
    var col = colorOf(id);
    vals.forEach(function (v, i) {
      var h = Math.max(1, (v / max) * 20);
      svg.appendChild(svgEl("rect", {
        x: (i * w).toFixed(2), y: (23 - h).toFixed(2),
        width: Math.max(0.8, w - 0.6).toFixed(2), height: h.toFixed(2),
        fill: col, opacity: 0.55 + 0.45 * (v / max)
      }));
    });
    return svg;
  }

  function renderMachines(D) {
    var tbl = document.getElementById("machineTable");
    tbl.textContent = "";
    var ids = allMachines();
    document.getElementById("machineNote").textContent = ids.length + "대 연결됨";
    // 불러온 머신 중 가장 새 수집기보다 낮거나 버전이 없으면 옛 수집기다 (날짜 문자열이라 문자열 비교로 충분)
    var newestCollector = ids.map(function (id) { return String(state.machines[id].collector || ""); }).sort().pop() || "";
    var head = el("tr");
    ["머신", "최근 추이", "토큰", "비중", "세션", "활성일", "마지막 수집"].forEach(function (h, i) {
      head.appendChild(el("th", i >= 2 && i <= 5 ? "r" : null, h));
    });
    tbl.appendChild(head);

    var from = null;
    if (state.range !== "all" && D.last) from = dayAdd(D.last, -(parseInt(state.range, 10) - 1));

    ids.forEach(function (id) {
      var M = state.machines[id];
      var t = 0, ses = 0, act = 0;
      Object.keys(M.daily || {}).forEach(function (d) {
        if (from && d < from) return;
        var b = M.daily[d];
        t += (b.i || 0) + (b.o || 0) + (b.cw || 0) + (b.cr || 0);
        ses += b.s || 0; act++;
      });
      var tr = el("tr");
      if (state.off[id]) tr.style.opacity = ".42";

      var td1 = el("td");
      var nm = el("div", "mname");
      var dot = el("span", "dot"); dot.style.background = colorOf(id);
      nm.appendChild(dot);
      var box = el("div");
      box.appendChild(document.createTextNode(M.machine.label));
      box.appendChild(el("small", null, M.machine.os || M.machine.hostname || ""));
      if (M.plan) {
        var badges = el("div", "badges");
        var tier = String(M.plan.organizationRateLimitTier || "").match(/(\d+x)$/);
        ["플랜 " + (M.plan.organizationType || "—"),
         "한도 등급 " + (tier ? tier[1] : (M.plan.organizationRateLimitTier || "—")),
         "엑스트라 " + (Object.prototype.hasOwnProperty.call(M.plan, "hasExtraUsageEnabled") ?
           (M.plan.hasExtraUsageEnabled ? "on" : "off") : "—")].forEach(function (label) {
          badges.appendChild(el("span", "badge", label));
        });
        box.appendChild(badges);
      }
      if (newestCollector && String(M.collector || "") < newestCollector) {
        box.appendChild(el("div", "stale", "옛 수집기 ― claude-usage.py 를 교체해야 새 항목이 채워집니다"));
      }
      nm.appendChild(box);
      td1.appendChild(nm);
      tr.appendChild(td1);

      var td2 = el("td");
      td2.appendChild(sparkline(id, from));
      tr.appendChild(td2);

      tr.appendChild(el("td", "r", fmt(t)));
      tr.appendChild(el("td", "r", pct(t, D.total || 1).toFixed(1) + "%"));
      tr.appendChild(el("td", "r", comma(ses)));
      tr.appendChild(el("td", "r", String(act)));

      var rel = relDays((M.generated_at || "").slice(0, 10));
      var when = rel == null ? "—" : rel === 0 ? "오늘" : rel === 1 ? "어제" : rel + "일 전";
      var td7 = el("td", "mut" + (rel != null && rel >= 2 ? " stale" : ""), when);
      tr.appendChild(td7);
      tbl.appendChild(tr);
    });
  }

  // ---- projects
  function renderProjects(D) {
    var tbl = document.getElementById("projectTable");
    tbl.textContent = "";
    var arr = Object.keys(D.projects).map(function (k) { return [k, D.projects[k]]; })
      .sort(function (a, b) { return b[1].t - a[1].t; }).slice(0, 8);
    var head = el("tr");
    ["프로젝트", "", "토큰", "최근", "최근 세션"].forEach(function (h, i) {
      head.appendChild(el("th", i === 2 ? "r" : null, h));
    });
    tbl.appendChild(head);
    if (!arr.length) {
      var tr0 = el("tr"); var td0 = el("td", "mut", "데이터 없음");
      td0.colSpan = 5; tr0.appendChild(td0); tbl.appendChild(tr0); return;
    }
    var max = arr[0][1].t || 1;
    arr.forEach(function (p) {
      var tr = el("tr");
      tr.appendChild(el("td", null, p[0]));
      var tdb = el("td"); tdb.style.width = "34%";
      var mini = el("div", "mini");
      var fill = el("i");
      fill.style.width = Math.max(2, pct(p[1].t, max)) + "%";
      mini.appendChild(fill); tdb.appendChild(mini);
      tr.appendChild(tdb);
      tr.appendChild(el("td", "r", fmt(p[1].t)));
      tr.appendChild(el("td", "mut", p[1].last || "—"));
      var sessions = [];
      D.ids.forEach(function (id) {
        var M = state.machines[id];
        ((M.recent_sessions || {})[p[0]] || []).forEach(function (entry) {
          sessions.push({ last: entry.last, ctx: entry.ctx, m: entry.m, machine: M.machine.label });
        });
      });
      sessions.sort(function (a, b) { return new Date(b.last).getTime() - new Date(a.last).getTime(); });
      sessions = sessions.slice(0, 5);
      var parts = recentSessionCellText(sessions);
      var tdSessions = el("td", "mut session-cell", parts.main);
      if (parts.warning) tdSessions.appendChild(el("span", "stale", " · " + parts.warning));
      if (sessions.length) tdSessions.title = sessions.map(function (entry) {
        return localTime(entry.last) + " · 컨텍스트 " + fmt(entry.ctx) +
          " · 메시지 " + comma(entry.m) + " · " + entry.machine;
      }).join("\n");
      tr.appendChild(tdSessions);
      tbl.appendChild(tr);
    });
  }

  // ---- heatmap
  function renderHeat(D) {
    var grid = document.getElementById("heat");
    var xs = document.getElementById("heatX");
    grid.textContent = ""; xs.textContent = "";
    var max = 0;
    D.wh.forEach(function (row) { row.forEach(function (v) { if (v > max) max = v; }); });
    var steps = ["--heat-0","--heat-1","--heat-2","--heat-3","--heat-4","--heat-5","--heat-6"];
    for (var w = 0; w < 7; w++) {
      grid.appendChild(el("div", "hl", WD[w]));
      for (var h = 0; h < 24; h++) {
        var v = D.wh[w][h];
        var lvl = !max || !v ? 0 : Math.max(1, Math.min(6, Math.ceil(v / max * 6)));
        var c = el("div", "cell");
        c.style.background = cvar(steps[lvl]);
        c.title = WD[w] + "요일 " + h + "시 · 메시지 " + Math.round(v);
        grid.appendChild(c);
      }
    }
    xs.appendChild(el("span"));
    for (var h2 = 0; h2 < 24; h2++) xs.appendChild(el("span", null, h2 % 3 === 0 ? String(h2) : ""));
    var peak = 0, ph = 0;
    D.hours.forEach(function (v, i) { if (v > peak) { peak = v; ph = i; } });
    document.getElementById("heatNote").textContent = peak ? "피크 " + ph + "시" : "";
  }

  // ------------------------------------------------------------ ingest
  function normalizeBucket(b) {
    if (!b) return;
    ["cw1", "cw5", "th"].forEach(function (k) {
      if (typeof b[k] !== "number" || !isFinite(b[k])) b[k] = 0;
    });
  }

  function normalizeClaudeLimits(value) {
    if (!value || typeof value !== "object" || Array.isArray(value) ||
        typeof value.recorded_at !== "string" ||
        !isFinite(new Date(value.recorded_at).getTime())) return null;
    var clean = {recorded_at:value.recorded_at};
    ["five_hour", "seven_day"].forEach(function (name) {
      var window = value[name];
      if (!window || typeof window !== "object" || Array.isArray(window)) return;
      var used = window.used_percentage, reset = window.resets_at;
      if (typeof used !== "number" || !isFinite(used) || used < 0 ||
          typeof reset !== "number" || !isFinite(reset) || reset <= 0) return;
      clean[name] = {used_percentage:used, resets_at:reset};
    });
    if (!clean.five_hour && !clean.seven_day) return null;
    // 선택 필드: 모델별 주간 한도(scoped), 주간 한도의 사용처별 몫(weekly_breakdown)
    [["scoped", true], ["weekly_breakdown", false]].forEach(function (pair) {
      var rows = (Array.isArray(value[pair[0]]) ? value[pair[0]] : []).filter(function (r) {
        return r && typeof r.label === "string" && r.label.trim() &&
          typeof r.used_percentage === "number" && isFinite(r.used_percentage) && r.used_percentage >= 0 &&
          (!pair[1] || (typeof r.resets_at === "number" && isFinite(r.resets_at) && r.resets_at > 0));
      }).map(function (r) {
        var o = {label:r.label.trim().slice(0, 40), used_percentage:r.used_percentage};
        if (pair[1]) o.resets_at = r.resets_at;
        return o;
      });
      if (rows.length) clean[pair[0]] = rows;
    });
    return clean;
  }

  function normalizePayload(payload) {
    normalizeBucket(payload.totals);
    ["daily", "hourly", "models", "projects"].forEach(function (group) {
      Object.keys(payload[group] || {}).forEach(function (key) {
        normalizeBucket(payload[group][key]);
      });
    });
    if (payload.codex) {
      normalizeBucket(payload.codex.totals);
      Object.keys(payload.codex.daily || {}).forEach(function (day) {
        normalizeBucket(payload.codex.daily[day]);
      });
      // 한도에 걸린 순간의 빈 보고(창 없음)를 옛 수집기가 보내올 수 있다. 최신값으로 뽑히면 미터가 사라진다.
      var cl = payload.codex.limits;
      if (cl && !(Array.isArray(cl.windows) && cl.windows.length)) delete payload.codex.limits;
    }
    if (!Array.isArray(payload.limit_hits)) payload.limit_hits = [];
    var recent = payload.recent_sessions;
    var clean = {};
    if (recent && typeof recent === "object" && !Array.isArray(recent)) {
      Object.keys(recent).forEach(function (project) {
        if (!Array.isArray(recent[project])) return;
        var entries = recent[project].filter(function (entry) {
          return entry && typeof entry === "object" && isFinite(new Date(entry.last).getTime()) &&
            typeof entry.ctx === "number" && isFinite(entry.ctx) && entry.ctx >= 0 &&
            typeof entry.m === "number" && isFinite(entry.m) && entry.m >= 0;
        }).map(function (entry) {
          return { last: entry.last, ctx: Math.floor(entry.ctx), m: Math.floor(entry.m) };
        }).sort(function (a, b) {
          return new Date(b.last).getTime() - new Date(a.last).getTime();
        }).slice(0, 5);
        if (entries.length) clean[project] = entries;
      });
    }
    payload.recent_sessions = clean;
    var limits = normalizeClaudeLimits(payload.claude_limits);
    if (limits) payload.claude_limits = limits;
    else delete payload.claude_limits;
  }

  function ingest(payload, quiet) {
    if (!payload || (payload.schema !== 1 && payload.schema !== 2) || !payload.machine || !payload.machine.id) {
      if (!quiet) alert("수집기 형식(schema 1 또는 2)의 JSON이 아닙니다.");
      return false;
    }
    normalizePayload(payload);
    if (state.sample) { state.machines = {}; state.off = {}; state.sample = false; }
    var id = payload.machine.id;
    var prev = state.machines[id];
    if (prev && !prev.sample && (prev.generated_at || "") > (payload.generated_at || "")) return true;
    state.machines[id] = payload;
    if (!quiet) state.dirty[id] = true;
    return true;
  }

  function readFiles(files) {
    var list = Array.prototype.slice.call(files);
    var ok = 0, done = 0;
    if (!list.length) return;
    list.forEach(function (f) {
      var fr = new FileReader();
      fr.onload = function () {
        try {
          var d = JSON.parse(fr.result);
          if (d && d.kind === "merged" && Array.isArray(d.machines)) {
            d.machines.forEach(function (m) { if (ingest(m)) ok++; });
          } else if (ingest(d)) ok++;
        } catch (e) {
          console.warn("parse fail", f.name, e);
        }
        if (++done === list.length) {
          render();
          document.getElementById("btnSync").hidden = !(state.db && Object.keys(state.dirty).length);
        }
      };
      fr.readAsText(f);
    });
  }

  // ------------------------------------------------------------ wiring
  document.querySelectorAll(".seg button").forEach(function (b) {
    b.onclick = function () {
      document.querySelectorAll(".seg button").forEach(function (o) {
        o.setAttribute("aria-pressed", o === b ? "true" : "false");
      });
      state.range = b.dataset.range;
      render();
    };
  });

  var fi = document.getElementById("fileInput");
  fi.onchange = function () { readFiles(fi.files); fi.value = ""; };
  // 브라우저는 시작 폴더를 경로로 지정할 수 없다. id 를 주면 마지막으로 고른 폴더에서 다시 열린다.
  // showOpenFilePicker 가 없거나(Firefox·Safari) 보안 컨텍스트가 아니면(LAN IP 로 접속) 기존 입력창으로 간다.
  function pickFiles() {
    if (!window.showOpenFilePicker) { fi.click(); return; }
    window.showOpenFilePicker({
      id: "claude-usage-json", multiple: true,
      types: [{ description: "수집 JSON", accept: { "application/json": [".json"] } }]
    }).then(function (hs) {
      return Promise.all(hs.map(function (h) { return h.getFile(); }));
    }).then(readFiles, function (e) { if (e && e.name !== "AbortError") fi.click(); });
  }
  document.getElementById("btnAdd").onclick = pickFiles;
  var drop = document.getElementById("drop");
  drop.onclick = pickFiles;
  drop.onkeydown = function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pickFiles(); } };
  ["dragenter", "dragover"].forEach(function (t) {
    drop.addEventListener(t, function (e) { e.preventDefault(); drop.classList.add("over"); });
  });
  ["dragleave", "drop"].forEach(function (t) {
    drop.addEventListener(t, function (e) { e.preventDefault(); drop.classList.remove("over"); });
  });
  drop.addEventListener("drop", function (e) {
    if (e.dataTransfer && e.dataTransfer.files) readFiles(e.dataTransfer.files);
  });
  window.addEventListener("dragover", function (e) { e.preventDefault(); });
  window.addEventListener("drop", function (e) { e.preventDefault(); });

  document.getElementById("btnExport").onclick = function () {
    var out = { schema: 2, kind: "merged", generated_at: new Date().toISOString(),
                machines: Object.keys(state.machines).map(function (k) { return state.machines[k]; }) };
    var txt = JSON.stringify(out);
    (async function () {
      var dl = window.claude && await window.claude.use("downloads");
      if (dl) {
        try { await dl.save({ filename: "claude-usage-merged.json", data: txt }); return; }
        catch (e) { console.warn(e); }
      }
      var url = URL.createObjectURL(new Blob([txt], { type: "application/json" }));
      var a = document.createElement("a");
      a.href = url; a.download = "claude-usage-merged.json"; a.click();
      setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
    })();
  };

  var _lastW = 0;
  var ro = window.ResizeObserver ? new ResizeObserver(function () {
    var w = document.getElementById("dailyBox").clientWidth;
    if (Math.abs(w - _lastW) < 2) return;   // 자기 렌더가 자기를 다시 부르는 것 방지
    _lastW = w;
    renderDaily(derive());
  }) : null;
  if (ro) ro.observe(document.getElementById("dailyBox"));

  var _lastCtxW = 0;
  var ctxRo = window.ResizeObserver ? new ResizeObserver(function () {
    var w = document.getElementById("ctxBox").clientWidth;
    if (Math.abs(w - _lastCtxW) < 2) return;
    _lastCtxW = w;
    renderContext(derive());
  }) : null;
  if (ctxRo) ctxRo.observe(document.getElementById("ctxBox"));

  // 테마가 바뀌면 캐시된 색을 버리고 다시 그린다
  if (window.matchMedia) {
    var mq = window.matchMedia("(prefers-color-scheme: dark)");
    var onTheme = function () { render(); };
    if (mq.addEventListener) mq.addEventListener("change", onTheme);
    else if (mq.addListener) mq.addListener(onTheme);
  }

  bindDailyHover();
  bindContextHover();

  // initial: 로컬 서버가 심어준 데이터가 있으면 그것, 없으면 예시
  var boot = window.__BOOTSTRAP__;
  var scanInfo = window.__SCAN__ || {};
  if (boot && boot.length) {
    boot.forEach(function (p) { ingest(p, true); });
  } else if (window.__LOCAL__ && scanInfo.scanning) {
    // 첫 스캔 중 — 예시 데이터를 보여주면 진짜 수치로 오해하게 된다
    state.sample = false;
    state.scanning = true;
    state.scanElapsed = scanInfo.elapsed || 0;
  } else {
    makeSample().forEach(function (p) { state.machines[p.machine.id] = p; });
  }
  render();

  // 로컬 서버 모드: 주기적으로 다시 읽어 화면을 최신으로 유지
  if (window.__LOCAL__) {
    document.getElementById("loadSection").hidden = true;
    var timer = null;
    var poll = function () {
      fetch("api/data", { cache: "no-store" })
        .then(function (r) { return r.json(); })
        .then(function (res) {
          // 배열(구버전)과 객체(현재) 둘 다 받는다
          var list = Array.isArray(res) ? res : (res.machines || []);
          var wasScanning = state.scanning;
          state.scanning = Array.isArray(res) ? false : !!res.scanning;
          state.scanElapsed = Array.isArray(res) ? 0 : (res.elapsed || 0);
          var changed = wasScanning !== state.scanning;
          list.forEach(function (p) {
            var prev = state.machines[p.machine && p.machine.id];
            // 한도는 재스캔 없이도 새로 온다 ― generated_at 만 보면 쉬는 동안 옛 %가 남는다
            var at = function (m) { return (m.claude_limits || {}).recorded_at; };
            if (!prev || prev.generated_at !== p.generated_at || at(prev) !== at(p)) {
              if (ingest(p, true)) changed = true;
            }
          });
          if (changed) render();
          else if (!state.scanning) renderCodex(derive());   // 지금 시각 선과 "N분 전"은 데이터가 그대로여도 움직인다
          schedule();
        })
        .catch(function () { schedule(); });  // 서버가 내려가도 화면은 그대로 둔다
    };
    var schedule = function () {
      if (timer) clearTimeout(timer);
      // 스캔 중에는 자주, 평소에는 느긋하게
      timer = setTimeout(poll, state.scanning ? 2000 : 60000);
    };
    schedule();
    window.addEventListener("focus", poll);
    // 스캔 중 경과 시간 표시
    setInterval(function () {
      if (state.scanning) {
        state.scanElapsed = (state.scanElapsed || 0) + 1;
        renderBanner();
      }
    }, 1000);
  }

  // ------------------------------------------------------------ db sync
  (async function () {
    if (!window.claude || !window.claude.use) return;
    var db;
    try { db = await window.claude.use("db"); } catch (e) { db = null; }
    if (!db) return;
    state.db = db;

    var sync = document.getElementById("btnSync");
    sync.hidden = !Object.keys(state.dirty).length;
    sync.onclick = async function () {
      sync.disabled = true;
      var ids = Object.keys(state.dirty);
      var okc = 0;
      for (var i = 0; i < ids.length; i++) {
        try { await db.doc("machines/" + ids[i]).set(state.machines[ids[i]]); okc++; delete state.dirty[ids[i]]; }
        catch (e) { console.warn("sync fail", ids[i], e); }
      }
      sync.disabled = false;
      sync.textContent = okc ? "저장됨 · " + okc + "대" : "저장 실패";
      setTimeout(function () {
        sync.textContent = "이 대시보드에 저장";
        sync.hidden = !Object.keys(state.dirty).length;
      }, 2200);
    };

    db.collection("machines").onSnapshot(function (snap) {
      var got = 0;
      snap.docs.forEach(function (d) {
        var v = d.data();
        if (v && ingest(v, true)) got++;
      });
      if (got) {
        document.getElementById("loadSection").querySelector(".hint").textContent =
          "이 대시보드에 저장된 머신 " + got + "대를 불러왔습니다. 다른 PC에서 이 링크를 열면 같은 화면이 보입니다.";
        render();
      }
    }, function (err) { console.warn("db snapshot", err); });
  })();
})();
</script>
"""

SHELL = """<!doctype html>
<html lang="ko"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>:root{color-scheme:light}body{margin:0}img{max-width:100%%}[hidden]{display:none!important}</style>
<script>window.__LOCAL__=true;window.__BOOTSTRAP__=%s;window.__SCAN__=%s;</script>
</head><body>
%s
</body></html>
"""


def store_dir():
    d = STORE / "machines"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_snapshot(payload):
    """다른 머신에서 받은 스냅샷을 로컬에 보관한다."""
    mid = payload.get("machine", {}).get("id")
    if not mid or payload.get("schema") not in (1, 2):
        return False
    normalize_payload_usage(payload)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", str(mid))[:64]
    p = store_dir() / (safe + ".json")
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        _json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(p)
    return True


def load_remote(local_id=None):
    out = []
    for p in sorted(store_dir().glob("*.json")):
        try:
            with p.open("r", encoding="utf-8") as f:
                d = _json.load(f)
        except (OSError, ValueError):
            continue
        if d.get("schema") in (1, 2) and d.get("machine", {}).get("id") != local_id:
            out.append(normalize_payload_usage(d))
    return out




# ------------------------------------------------- 증분 스캔 (파일별 캐시)
#
# 세션 트랜스크립트는 append-only 다. 한 번 읽은 부분을 다시 읽을 이유가 없다.
# 파일마다 (크기, 수정시각, 읽은 위치, 뽑아낸 행)을 캐시해 두고,
# 다음 스캔에서는 늘어난 꼬리만 파싱한다.
#
# 행 형식: [dedup, "YYYY-MM-DD", hour, weekday, model_idx, session_idx,
#             i, o, cw, cr, cw1, cw5, th, local_iso, main_thread]
# 모델·세션 이름은 파일별 표에 두고 인덱스만 저장한다 (UUID 반복 제거).

CACHE_DIR = STORE / "cache"
CACHE_VERSION = 4
CODEX_CACHE_VERSION = 2     # 2 한도 빈 보고를 최신값으로 쓰지 않는다
PAYLOAD_CACHE_VERSION = 7   # payload 를 만드는 규칙이 바뀌면 올린다 (4 claude_limits, 5 한도 빈 보고 무시, 6 모델별·사용처별 한도, 7 압축된 Codex 기록)


def _cache_path(rel):
    """rel 은 프로젝트 폴더 이름. 폴더당 캐시 파일 하나."""
    h = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:16]
    return CACHE_DIR / (h + ".json")


def _load_dir_cache(dirname):
    try:
        with _cache_path(dirname).open("r", encoding="utf-8") as f:
            d = _json.load(f)
        if d.get("v") == CACHE_VERSION and d.get("dir") == dirname:
            return d
    except (OSError, ValueError):
        pass
    return {"v": CACHE_VERSION, "dir": dirname, "files": {}}


def _save_dir_cache(dirname, data):
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cp = _cache_path(dirname)
        tmp = cp.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            _json.dump(data, f, separators=(",", ":"))
        tmp.replace(cp)
    except OSError:
        pass


def _read_rows(path, start_off, models, sessions):
    """start_off 부터 완결된 줄만 파싱한다. (rows, 한도 기록, 새 offset) 반환."""
    rows = []
    hits = []
    m_index = {n: i for i, n in enumerate(models)}
    s_index = {n: i for i, n in enumerate(sessions)}
    off = start_off
    try:
        fh = open(str(path), "rb")
    except OSError:
        return rows, hits, start_off
    with fh:
        try:
            fh.seek(start_off)
        except OSError:
            fh.seek(0)
            off = 0
        while True:
            raw = fh.readline()
            if not raw:
                break
            if not raw.endswith(b"\n"):
                break            # 아직 쓰는 중인 마지막 줄 ― 다음에 다시 읽는다
            off += len(raw)
            line = raw.strip()
            if not line or line[:1] != b"{":
                continue
            try:
                rec = _json.loads(line.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            msg = rec.get("message")
            if not isinstance(msg, dict):
                msg = {}
            session = rec.get("sessionId") or str(path)
            hit = quota_hit(rec, None, rec.get("sessionId") or path.stem)
            if hit is not None:
                hits.append(hit)
            usage = msg.get("usage")
            if not isinstance(usage, dict):
                continue
            model = msg.get("model") or rec.get("model")
            if model in SKIP_MODELS:
                continue
            dt = parse_ts(rec.get("timestamp"))
            if dt is None:
                continue
            dedup = msg.get("id") or rec.get("requestId") or rec.get("uuid")
            if dedup and rec.get("requestId"):
                dedup = "%s:%s" % (dedup, rec["requestId"])

            model = str(model)
            if model not in m_index:
                m_index[model] = len(models)
                models.append(model)
            if session not in s_index:
                s_index[session] = len(sessions)
                sessions.append(session)

            local = dt.astimezone()
            rows.append([
                dedup, local.strftime("%Y-%m-%d"), local.hour, local.weekday(),
                m_index[model], s_index[session],
            ] + usage_values(usage) + [
                local.isoformat(timespec="seconds"),
                not rec.get("isSidechain") and "subagents" not in path.parts,
            ])
    return rows, hits, off


def _dir_entries(root, dirname, paths, stats):
    """프로젝트 폴더 하나를 처리한다. 캐시를 살려 쓰고, 바뀐 파일만 다시 읽는다."""
    cache = _load_dir_cache(dirname)
    files = cache.get("files", {})
    dirty = False
    live_names = set()
    out = []

    for path in paths:
        try:
            rel = str(path.relative_to(root / dirname))
        except ValueError:
            rel = path.name
        live_names.add(rel)
        try:
            st = path.stat()
        except OSError:
            continue
        size, mtime = st.st_size, int(st.st_mtime)
        entry = files.get(rel)

        if entry and entry.get("sz") == size and entry.get("mt") == mtime:
            stats["reused"] += 1
            out.append(entry)
            continue

        if entry and size >= entry.get("off", 0) and entry.get("off", 0) > 0:
            prev_off = entry["off"]
            models = entry.get("ms", [])
            sessions = entry.get("ss", [])
            new_rows, new_hits, off = _read_rows(path, prev_off, models, sessions)
            entry["r"] = entry.get("r", []) + new_rows
            entry["q"] = entry.get("q", []) + new_hits
            entry["ms"], entry["ss"], entry["off"] = models, sessions, off
            entry["sz"], entry["mt"] = size, mtime
            stats["tail"] += 1
            stats["bytes"] += max(0, size - prev_off)
        else:
            models, sessions = [], []
            rows, hits, off = _read_rows(path, 0, models, sessions)
            entry = {"sz": size, "mt": mtime, "off": off,
                     "ms": models, "ss": sessions, "r": rows, "q": hits}
            stats["full"] += 1
            stats["bytes"] += size

        files[rel] = entry
        dirty = True
        out.append(entry)

    # 사라진 세션 파일의 캐시 제거
    for gone in [k for k in files if k not in live_names]:
        del files[gone]
        dirty = True

    if dirty:
        cache["files"] = files
        _save_dir_cache(dirname, cache)
        stats["dirs_written"] += 1
    return out


PAYLOAD_CACHE = STORE / "payload.json"
CODEX_CACHE = STORE / "codex-cache.json"


def _codex_entries():
    """Codex 트리 하나를 append-only 캐시 하나로 읽는다."""
    root = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    if not root.is_dir():
        return []
    try:
        with CODEX_CACHE.open("r", encoding="utf-8") as f:
            cache = _json.load(f)
        if cache.get("v") != CODEX_CACHE_VERSION or cache.get("root") != str(root):
            raise ValueError()
    except (OSError, ValueError):
        cache = {"v": CODEX_CACHE_VERSION, "root": str(root), "files": {}}
    files = cache.get("files", {})
    live = set()
    dirty = False
    for base in (root / "sessions", root / "archived_sessions"):
        for path in codex_rollouts(base):
            try:
                rel = str(path.relative_to(root))
                st = path.stat()
            except (OSError, ValueError):
                continue
            live.add(rel)
            size, mtime = st.st_size, int(st.st_mtime)
            entry = files.get(rel)
            if entry and entry.get("sz") == size and entry.get("mt") == mtime:
                continue
            if path.suffix == ".zst":
                # 압축해도 mtime 은 그대로다. 원본을 끝까지 읽어 둔 값이 있으면 풀지 않고 이어받는다.
                old = files.get(rel[:-len(".zst")])
                if old and old.get("mt") == mtime and old.get("off") == old.get("sz"):
                    entry = dict(old, sz=size)
                else:
                    parsed = parse_codex_zst(path)
                    if parsed is None:
                        continue
                    daily, last, limits, off = parsed
                    entry = {"sz": size, "mt": mtime, "off": off, "last": last,
                             "daily": daily, "limits": limits}
            elif entry and size >= entry.get("off", 0) and entry.get("off", 0) > 0:
                daily, last, limits, off = parse_codex_file(
                    path, entry["off"], entry.get("last"))
                for day, bucket in daily.items():
                    add_bucket(entry.setdefault("daily", {}).setdefault(day, new_bucket()), bucket)
                entry["last"], entry["off"] = last, off
                if limits:
                    # 꼬리만 다시 읽어도 창별 최고치는 잃지 않게 합친다.
                    old = entry.get("limits") or {}
                    peaks = dict(old.get("peaks") or {})
                    for key, pct in (limits.get("peaks") or {}).items():
                        peaks[key] = max(peaks.get(key, 0.0), pct)
                    if not old or limits.get("at", "") > old.get("at", ""):
                        entry["limits"] = limits
                    if peaks:
                        entry["limits"]["peaks"] = peaks
                entry["sz"], entry["mt"] = size, mtime
            else:
                daily, last, limits, off = parse_codex_file(path)
                entry = {"sz": size, "mt": mtime, "off": off, "last": last,
                         "daily": daily, "limits": limits}
            files[rel] = entry
            dirty = True
    for gone in [name for name in files if name not in live]:
        del files[gone]
        dirty = True
    if dirty:
        try:
            STORE.mkdir(parents=True, exist_ok=True)
            tmp = CODEX_CACHE.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                _json.dump(cache, f, separators=(",", ":"))
            tmp.replace(CODEX_CACHE)
        except OSError:
            pass
    return list(files.values())


def _load_payload_cache(fp, args):
    """디렉터리 지문이 그대로면 지난번 결과를 그대로 쓴다 (재시작 대비)."""
    if args.since or args.until or args.pricing:
        return None
    try:
        with PAYLOAD_CACHE.open("r", encoding="utf-8") as f:
            d = _json.load(f)
    except (OSError, ValueError):
        return None
    if (d.get("fp") != list(fp) or d.get("schema_v") != SCHEMA_VERSION or
            d.get("cache_v") != CACHE_VERSION or d.get("payload_v") != PAYLOAD_CACHE_VERSION):
        return None
    pl = d.get("payload")
    # 수집기를 올렸는데 기록이 그대로면 옛 버전 결과가 재사용돼 "옛 수집기"로 계속 뜬다 (2026-09-28)
    if not pl or pl.get("collector") != COLLECTOR_VERSION:
        return None
    if pl.get("machine", {}).get("label") != machine_identity(args.machine)["label"]:
        return None
    return pl


def _save_payload_cache(fp, payload, args):
    if args.since or args.until or args.pricing:
        return
    try:
        STORE.mkdir(parents=True, exist_ok=True)
        tmp = PAYLOAD_CACHE.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            _json.dump({"fp": list(fp), "schema_v": SCHEMA_VERSION,
                        "cache_v": CACHE_VERSION, "payload_v": PAYLOAD_CACHE_VERSION, "payload": payload},
                       f, ensure_ascii=False, separators=(",", ":"))
        tmp.replace(PAYLOAD_CACHE)
    except OSError:
        pass


def build_payload_incremental(args):
    root = Path(args.claude_dir).expanduser() / "projects"
    if not root.is_dir():
        raise SystemExit(
            "트랜스크립트 디렉터리를 찾을 수 없습니다: %s\n"
            "--claude-dir 로 Claude Code 홈(기본 ~/.claude)을 지정하세요." % root
        )

    fp = _fingerprint(root)
    hit = _load_payload_cache(fp, args)
    if hit is not None:
        hit["source"] = dict(hit.get("source", {}), cache_hit=True)
        return attach_claude_limits(hit)

    daily = {}
    hourly = {}
    hourly_since = (datetime.now().astimezone().date() - timedelta(days=7)).strftime("%Y-%m-%d")
    models_agg = {}
    projects_agg = {}
    daily_models = {}
    hours = [0] * 24
    weekday_hour = [[0] * 24 for _ in range(7)]
    daily_sessions = {}
    project_last = {}
    all_sessions = set()
    recent_sessions = {}
    seen = set()
    dups = 0
    kept = 0
    limit_hits = []
    stats = {"reused": 0, "tail": 0, "full": 0, "bytes": 0, "dirs_written": 0}

    by_dir = {}
    for path in sorted(root.rglob("*.jsonl")):
        try:
            dirname = path.relative_to(root).parts[0]
        except (ValueError, IndexError):
            dirname = "unknown"
        by_dir.setdefault(dirname, []).append(path)

    live = set()
    entries = []
    for dirname in sorted(by_dir):
        live.add(_cache_path(dirname).name)
        pj = project_name(root, dirname)
        for e in _dir_entries(root, dirname, by_dir[dirname], stats):
            entries.append((pj, e))

    for pj, entry in entries:
        for cached_hit in entry.get("q", []):
            hit = dict(cached_hit)
            hit["project"] = pj
            limit_hits.append(hit)
        ms = entry.get("ms", [])
        ss = entry.get("ss", [])
        for r in entry.get("r", []):
            key = r[0]
            if key:
                if key in seen:
                    dups += 1
                    continue
                seen.add(key)
            day = r[1]
            if args.since and day < args.since:
                continue
            if args.until and day > args.until:
                continue
            u = usage_from_values(r[6:])
            model = ms[r[4]] if r[4] < len(ms) else "unknown"
            session = ss[r[5]] if r[5] < len(ss) else "unknown"

            if day not in daily:
                daily[day] = new_bucket()
                daily_sessions[day] = set()
            add_usage(daily[day], u)
            if day >= hourly_since:
                add_usage(hourly.setdefault("%sT%02d" % (day, r[2]), new_bucket()), u)
            if model not in models_agg:
                models_agg[model] = new_bucket()
            add_usage(models_agg[model], u)
            if pj not in projects_agg:
                projects_agg[pj] = new_bucket()
            add_usage(projects_agg[pj], u)
            if r[14]:
                add_recent_session(recent_sessions, pj, session, parse_ts(r[13]), u)

            tot = r[6] + r[7] + r[8] + r[9]
            daily_models.setdefault(day, {})
            daily_models[day][model] = daily_models[day].get(model, 0) + tot
            hours[r[2]] += 1
            weekday_hour[r[3]][r[2]] += 1
            daily_sessions[day].add(session)
            all_sessions.add(session)
            if not project_last.get(pj) or day > project_last[pj]:
                project_last[pj] = day
            kept += 1

    # 사라진 트랜스크립트의 캐시 파일을 정리한다
    try:
        for f in CACHE_DIR.glob("*.json"):
            if f.name not in live:
                f.unlink()
    except OSError:
        pass

    for day, sess in daily_sessions.items():
        daily[day]["s"] = len(sess)
    for name, b in projects_agg.items():
        b["last"] = project_last.get(name)

    days_sorted = sorted(daily.keys())
    totals = new_bucket()
    for b in daily.values():
        for k in BUCKET_KEYS:
            totals[k] += b.get(k, 0)
    totals["total"] = bucket_total(totals)
    totals["sessions"] = len(all_sessions)
    totals["active_days"] = len(days_sorted)

    cur_streak, max_streak = streaks(days_sorted)
    peak_hour = max(range(24), key=lambda h: hours[h]) if any(hours) else None
    top_model = (max(models_agg.items(), key=lambda kv: bucket_total(kv[1]))[0]
                 if models_agg else None)

    payload = {
        "schema": SCHEMA_VERSION,
        "collector": COLLECTOR_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "tz": local_tz(),
        "machine": machine_identity(args.machine),
        "source": {"kind": "claude-code-jsonl", "root": str(root),
                   "records": kept, "duplicates_skipped": dups,
                   "files_reused": stats["reused"], "files_tail": stats["tail"],
                   "files_full": stats["full"], "bytes_read": stats["bytes"],
                   "cache_files_written": stats["dirs_written"],
                   "days": len(daily), "projects": len(projects_agg),
                   "models": len(models_agg)},
        "range": {"first": days_sorted[0] if days_sorted else None,
                  "last": days_sorted[-1] if days_sorted else None},
        "totals": totals,
        "streak": {"current": cur_streak, "max": max_streak},
        "peak_hour": peak_hour,
        "top_model": top_model,
        "daily": daily,
        "daily_models": daily_models,
        "models": models_agg,
        "projects": projects_agg,
        "hours": hours,
        "weekday_hour": weekday_hour,
    }
    if hourly:
        payload["hourly"] = hourly
    recent_sessions = finish_recent_sessions(recent_sessions, hourly_since)
    if recent_sessions:
        payload["recent_sessions"] = recent_sessions
    cost = estimate_cost(models_agg, load_pricing(args.pricing))
    if cost:
        payload["cost_estimate"] = cost
    plan = load_plan(args.claude_dir)
    if plan:
        payload["plan"] = plan
    limit_hits = finish_limit_hits(limit_hits, args.since, args.until)
    if limit_hits:
        payload["limit_hits"] = limit_hits
    codex = make_codex_payload(_codex_entries(), args.since, args.until)
    if codex:
        payload["codex"] = codex
    attach_claude_limits(payload)
    _save_payload_cache(fp, payload, args)
    return payload


def _statusline_print(text):
    # Claude Code 는 상태줄 출력을 UTF-8 로 읽는다. 콘솔 인코딩(cp949 등)으로 내보내면 한글이 깨진다.
    try:
        _sys.stdout.buffer.write((text + "\n").encode("utf-8"))
        _sys.stdout.buffer.flush()
    except Exception:
        try:
            print(console_safe(text))
        except Exception:
            pass


CLAUDE_LIMITS_HISTORY_FILE = CLAUDE_LIMITS_FILE.with_name("claude_limits_history.jsonl")


def _append_limits_history(limits):
    """한도 %가 바뀐 때만 한 줄 덧붙인다. 최신값 하나만 남으면 주 단위 비교를 못 한다.
    상태줄과 조회 스레드가 따로 부르므로 마지막 줄을 읽어 중복을 거른다(메모리 상태에 기대지 않는다)."""
    def key(d):
        return {k: v for k, v in d.items() if k != "recorded_at"}
    try:
        last = None
        try:
            with CLAUDE_LIMITS_HISTORY_FILE.open("rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 1024))
                lines = f.read().decode("utf-8", "replace").strip().splitlines()
            last = _json.loads(lines[-1]) if lines else None
        except (OSError, ValueError):
            pass
        if isinstance(last, dict) and key(last) == key(limits):
            return
        with CLAUDE_LIMITS_HISTORY_FILE.open("a", encoding="utf-8") as f:
            f.write(_json.dumps(limits, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        pass   # 이력은 부가 기능이다. 쓰지 못해도 최신값 기록은 계속돼야 한다


def _write_claude_limits(limits):
    CLAUDE_LIMITS_FILE.parent.mkdir(parents=True, exist_ok=True)
    _append_limits_history(limits)
    tmp = CLAUDE_LIMITS_FILE.with_name(CLAUDE_LIMITS_FILE.name + ".%s.tmp" % os.getpid())
    try:
        with tmp.open("w", encoding="utf-8") as f:
            _json.dump(limits, f, ensure_ascii=False, separators=(",", ":"))
        tmp.replace(CLAUDE_LIMITS_FILE)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def do_statusline():
    if _sys.stdin is None or _sys.stdin.isatty():
        # 손으로 실행하면 stdin 입력을 기다리며 멈춘 것처럼 보인다. 상태줄 연결용이라고만 알린다.
        _statusline_print("Claude Code 상태줄(statusLine)에 연결해 쓰는 명령입니다")
        return
    text = "Claude 한도 -"
    try:
        incoming = _json.load(_sys.stdin)
        raw = incoming.get("rate_limits") if isinstance(incoming, dict) else None
        value = {"recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if isinstance(raw, dict):
            for name in ("five_hour", "seven_day"):
                if name in raw:
                    value[name] = raw[name]
        limits = normalize_claude_limits(value)
        if limits:
            _write_claude_limits(limits)
            parts = []
            for name, label in (("five_hour", "5시간"), ("seven_day", "주간")):
                if name in limits:
                    pct = ("%.1f" % limits[name]["used_percentage"]).rstrip("0").rstrip(".")
                    parts.append("%s %s%%" % (label, pct))
            text = "Claude " + " · ".join(parts)
    except Exception:
        pass
    _statusline_print(text)


CLAUDE_PROBE_INTERVAL = 300.0   # 초. 사용량 조회를 너무 자주 부르면 429 가 난다(다른 도구들 사례)


def _claude_exe():
    """데스크톱 앱에 딸린 최신 Claude Code. get_usage 제어 요청은 2.1.274 부터 받는다."""
    root = _Path(os.environ.get("APPDATA") or "") / "Claude" / "claude-code"

    def version(p):
        try:
            return tuple(int(x) for x in p.relative_to(root).parts[0].split("."))
        except ValueError:
            return ()
    # 예전엔 <버전>/claude.exe, 2.1.28x 부터는 <버전>/<해시>/claude.exe
    found = sorted(list(root.glob("*/claude.exe")) + list(root.glob("*/*/claude.exe")), key=version) \
        if os.environ.get("APPDATA") else []
    return str(found[-1]) if found else shutil.which("claude")


def usage_to_limits(rate_limits):
    """get_usage 응답의 rate_limits(utilization 0~100, resets_at ISO) → 상태줄과 같은 형식."""
    value = {"recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for name in ("five_hour", "seven_day"):
        w = rate_limits.get(name) if isinstance(rate_limits, dict) else None
        reset = parse_ts(w.get("resets_at")) if isinstance(w, dict) else None
        if reset is not None:
            # 서버가 resets_at 을 매번 조금씩 다르게 보낸다(05:09:59.7 / 05:10:00.3). 분 단위로 맞추지 않으면
            # 값이 안 바뀌어도 이력이 조회마다(5분) 한 줄씩 쌓인다(2026-11-24 실측 13,000줄, 초 단위로는 부족).
            value[name] = {"used_percentage": w.get("utilization"),
                           "resets_at": _minute(reset)}
    rl = rate_limits if isinstance(rate_limits, dict) else {}
    # 모델별 주간 한도(앱 화면의 "Fable · 주간 한도의 최대 50%"). 이름을 박지 않고 있는 대로 읽는다.
    scoped = []
    for item in rl.get("limits") if isinstance(rl.get("limits"), list) else []:
        if not isinstance(item, dict) or item.get("kind") != "weekly_scoped":
            continue
        model = (item.get("scope") or {}).get("model") if isinstance(item.get("scope"), dict) else None
        reset = parse_ts(item.get("resets_at"))
        if isinstance(model, dict) and reset is not None:
            scoped.append({"label": model.get("display_name"), "used_percentage": item.get("percent"),
                           "resets_at": _minute(reset)})
    value["scoped"] = scoped
    # 주간 한도 중 사용처(Claude Code·Cowork·Chats …)별 몫. 0% 도 남긴다 ― 거르는 건 화면이 한다.
    bd = rl.get("seven_day_breakdown")
    value["weekly_breakdown"] = [{"label": r.get("display_name"), "used_percentage": r.get("percent_of_limit")}
                                 for r in (bd.get("rows") if isinstance(bd, dict) and isinstance(bd.get("rows"), list)
                                           else []) if isinstance(r, dict)]
    return normalize_claude_limits(value)


def _minute(ts):
    return int(round(ts.timestamp() / 60.0)) * 60


PROBE_REQUEST_ID = "claude-usage-probe"


def probe_claude_limits(cmd=None, timeout=30):
    """Claude Code 에 get_usage 제어 요청을 보내 실제 한도 %를 받아 기록한다.
    모델을 부르지 않고 트랜스크립트도 남지 않는다(2026-09-28 실측). 실험 API 라 실패하면 조용히 None.
    cmd 는 테스트가 가짜 실행 파일을 넣는 자리다."""
    if cmd is None:
        exe = _claude_exe()
        if not exe:
            return None
        cmd = [exe]
    STORE.mkdir(parents=True, exist_ok=True)
    req = {"type": "control_request", "request_id": PROBE_REQUEST_ID,
           "request": {"subtype": "get_usage", "skip_behaviors": True}}
    # DISABLE_TELEMETRY: 안 주면 실행마다 ~/.claude.json 의 기능 플래그 캐시를 다시 써서, 5분마다
    # 앱의 Claude Code 와 같은 파일을 두고 쓰기가 겹친다(2026-09-28 실측). CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC 은
    # 사용량 조회까지 막아 못 쓴다.
    env = dict(os.environ, DISABLE_TELEMETRY="1")
    rate_limits = None
    try:
        # disableAllHooks: 사용자 훅(SessionStart 등)을 5분마다 돌리지 않는다. --setting-sources "" 로 끄면
        # settings.json 의 env(프록시 등)까지 빠져 그런 머신에서는 조회가 안 된다.
        with subprocess.Popen(cmd + ["-p", "--input-format", "stream-json", "--output-format", "stream-json",
                                     "--verbose", "--settings", '{"disableAllHooks":true}'],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              cwd=str(STORE), env=env,
                              creationflags=0x08000000 if os.name == "nt" else 0) as p:   # NO_WINDOW
            timer = threading.Timer(timeout, p.kill)   # 응답이 안 오면 stdout 읽기가 영영 안 끝난다
            timer.start()
            try:
                p.stdin.write((_json.dumps(req) + "\n").encode("utf-8"))
                p.stdin.flush()
                for line in p.stdout:
                    try:
                        rec = _json.loads(line.decode("utf-8", "replace"))
                    except ValueError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    resp = rec.get("response")
                    if (rec.get("type") == "control_response" and isinstance(resp, dict) and
                            resp.get("request_id") == PROBE_REQUEST_ID):
                        body = resp.get("response")
                        rate_limits = body.get("rate_limits") if isinstance(body, dict) else None
                        break
            except (OSError, ValueError):
                pass
            finally:
                timer.cancel()
                try:
                    p.kill()
                except OSError:
                    pass
    except OSError:
        return None
    limits = usage_to_limits(rate_limits)
    if limits:
        _write_claude_limits(limits)
    return limits


def _probe_loop():
    ok = None
    while True:
        try:
            got = probe_claude_limits() is not None
        except Exception as e:                 # 조회가 죽어도 서버는 살아 있어야 한다
            print(f"  ! Claude 한도 조회 실패: {e}", file=sys.stderr)
            got = False
        if got != ok:                          # 로그가 5분마다 쌓이지 않게 상태가 바뀔 때만 남긴다
            print("  Claude 한도 조회 " + ("성공" if got else
                  "실패 ― Claude Code 2.1.274 이상·로그인·네트워크를 확인하세요 (상태줄 값이 있으면 그것을 씁니다)"),
                  file=sys.stderr)
            ok = got
        time.sleep(CLAUDE_PROBE_INTERVAL)


def scan_local(args):
    """이 PC를 지금 다시 스캔한다 (증분)."""
    ns = argparse.Namespace(
        claude_dir=args.claude_dir, machine=args.machine,
        since=args.since, until=args.until, pricing=args.pricing, verbose=False,
    )
    return build_payload_incremental(ns)


# 로컬 스캔은 트랜스크립트 전체를 다시 읽는 작업이라, 기록이 쌓이면 수십 초가
# 걸린다. 매 요청마다 하면 화면이 멈춘 것처럼 보이므로 결과를 캐시하고,
# 파일이 바뀌었을 때만 백그라운드로 다시 훑는다.
_scan = {"payload": None, "fp": None, "at": 0.0, "busy": False,
         "secs": None, "started": 0.0}
_scan_lock = threading.Lock()
RESCAN_MIN_INTERVAL = 30.0   # 초 (하한)


def _rescan_interval():
    """지난 스캔이 오래 걸렸으면 그만큼 더 뜸하게. CPU를 계속 물지 않게 한다."""
    with _scan_lock:
        last = _scan["secs"] or 0
    return max(RESCAN_MIN_INTERVAL, min(600.0, last * 10))


def _fingerprint(root):
    """Claude·Codex 파일 개수·총 크기·최신 mtime. 내용을 읽지 않아 싸다."""
    n = 0
    total = 0
    newest = 0.0
    try:
        for p in root.rglob("*.jsonl"):
            try:
                st = p.stat()
            except OSError:
                continue
            n += 1
            total += st.st_size
            if st.st_mtime > newest:
                newest = st.st_mtime
    except OSError:
        pass
    codex_root = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    for base in (codex_root / "sessions", codex_root / "archived_sessions"):
        try:
            for p in codex_rollouts(base):
                try:
                    st = p.stat()
                except OSError:
                    continue
                n += 1
                total += st.st_size
                newest = max(newest, st.st_mtime)
        except OSError:
            pass
    plan = Path(str(root.parent) + ".json")
    try:
        st = plan.stat()
        total += st.st_size
        newest = max(newest, st.st_mtime)
    except OSError:
        pass
    return (n, total, int(newest), str(codex_root))


def _do_scan(args):
    t0 = time.time()
    payload = None
    root = Path(args.claude_dir).expanduser() / "projects"
    try:
        fp = _fingerprint(root)                # 스캔 전에 찍는다 ― 스캔 중 붙은 기록을 다음 비교가 잡도록
    except Exception:
        fp = None
    try:
        payload = scan_local(args)
    except SystemExit as e:
        print(f"  ! 로컬 스캔 실패: {e}", file=sys.stderr)
    except Exception as e:                     # 스캔이 죽어도 서버는 살아 있어야 한다
        print(f"  ! 스캔 중 오류: {e}", file=sys.stderr)
    finally:
        took = time.time() - t0
        with _scan_lock:
            if payload is not None:
                payload["scan_seconds"] = round(took, 2)
                _scan["payload"] = payload
            _scan["fp"] = fp
            _scan["at"] = time.time()
            _scan["secs"] = round(took, 2)
            _scan["busy"] = False              # 반드시 풀린다
        if payload is not None:
            print(f"  스캔 완료: {took:.1f}초", file=sys.stderr)


def _start_scan(args):
    """스캔은 언제나 한 번에 하나만. 이미 돌고 있으면 아무것도 하지 않는다."""
    with _scan_lock:
        if _scan["busy"]:
            return False
        _scan["busy"] = True
        _scan["started"] = time.time()
    threading.Thread(target=_do_scan, args=(args,), daemon=True).start()
    return True


def collect_all(args):
    """절대 스캔을 기다리지 않는다. 지금 가진 것을 즉시 돌려준다."""
    root = Path(args.claude_dir).expanduser() / "projects"
    with _scan_lock:
        cached = _scan["payload"]
        busy = _scan["busy"]
        last_at = _scan["at"]
        last_fp = _scan["fp"]
        started = _scan["started"]
        secs = _scan["secs"]

    if cached is None:
        _start_scan(args)
    elif not busy and (time.time() - last_at) >= _rescan_interval():
        try:
            if _fingerprint(root) != last_fp:
                _start_scan(args)
        except Exception:
            pass

    with _scan_lock:
        busy = _scan["busy"]
        cached = _scan["payload"]
        started = _scan["started"]

    lid = cached["machine"]["id"] if cached else None
    data = load_remote(lid)
    if cached:
        # 상태줄은 매 렌더마다 파일을 고치지만 재스캔은 트랜스크립트가 바뀔 때만 돈다.
        # 작은 파일이니 응답할 때마다 다시 읽어 붙인다(스캔 결과 객체는 건드리지 않게 얕은 복사).
        data.insert(0, attach_claude_limits(dict(cached)))
    return {
        "machines": data,
        "scanning": bool(busy),
        "elapsed": round(time.time() - started, 1) if busy and started else None,
        "scan_seconds": secs,
    }


def pull_watch(paths):
    """공유 폴더에 있는 다른 머신의 JSON을 로컬 보관소로 끌어온다."""
    n = 0
    for raw in paths:
        d = _Path(raw).expanduser()
        files = sorted(d.glob("*.json")) if d.is_dir() else ([d] if d.is_file() else [])
        for f in files:
            try:
                with f.open("r", encoding="utf-8") as fh:
                    if save_snapshot(_json.load(fh)):
                        n += 1
            except (OSError, ValueError):
                continue
    return n


def make_handler(args):
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0].rstrip("/") or "/"
            if args.watch:
                pull_watch(args.watch)
            if path == "/":
                res = collect_all(args)
                boot = _json.dumps(res["machines"], ensure_ascii=False, separators=(",", ":"))
                scan = _json.dumps({"scanning": res["scanning"], "elapsed": res["elapsed"],
                                    "seconds": res["scan_seconds"]})
                self._send(200, SHELL % (boot, scan, PAGE), "text/html; charset=utf-8")
            elif path == "/api/data":
                self._send(200, _json.dumps(collect_all(args), ensure_ascii=False),
                           "application/json; charset=utf-8")
            elif path == "/api/ping":
                self._send(200, '{"ok":true}', "application/json")
            elif path == "/favicon.ico":
                self._send(200,
                           '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
                           '<rect width="16" height="16" rx="3" fill="#2a78d6"/>'
                           '<rect x="3" y="9" width="2" height="4" fill="#fff"/>'
                           '<rect x="7" y="5" width="2" height="8" fill="#fff"/>'
                           '<rect x="11" y="7" width="2" height="6" fill="#fff"/></svg>',
                           "image/svg+xml")
            else:
                self._send(404, "not found", "text/plain; charset=utf-8")

        def do_POST(self):
            if self.path.split("?")[0].rstrip("/") != "/api/ingest":
                self._send(404, "not found", "text/plain; charset=utf-8")
                return
            n = int(self.headers.get("Content-Length") or 0)
            if n > 8 * 1024 * 1024:
                self._send(413, '{"ok":false,"error":"too large"}', "application/json")
                return
            try:
                payload = _json.loads(self.rfile.read(n).decode("utf-8"))
            except ValueError:
                self._send(400, '{"ok":false,"error":"bad json"}', "application/json")
                return
            if args.token and self.headers.get("X-Usage-Token") != args.token:
                self._send(403, '{"ok":false,"error":"bad token"}', "application/json")
                return
            if save_snapshot(payload):
                label = payload["machine"].get("label", "?")
                print(f"  ← 수신: {label}", file=sys.stderr)
                self._send(200, '{"ok":true}', "application/json")
            else:
                self._send(400, '{"ok":false,"error":"schema"}', "application/json")

    return H


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ----------------------------------------------------------- 백그라운드 실행

PIDFILE = STORE / "server.json"
LOGFILE = STORE / "server.log"


def _ping(host, port, timeout=1.0):
    h = "127.0.0.1" if host in ("0.0.0.0", "", None, "::") else host
    try:
        with urllib.request.urlopen(f"http://{h}:{port}/api/ping", timeout=timeout) as r:
            r.read()
        return True
    except Exception:
        return False


def running():
    """백그라운드 인스턴스가 살아 있으면 그 정보를 돌려준다."""
    try:
        info = _json.loads(PIDFILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if _ping(info.get("host", "127.0.0.1"), info.get("port", 8787)):
        return info
    return None


def _view_url(info):
    """특정 주소(Tailscale 등)로 열었으면 127.0.0.1 로는 안 붙는다. 그 주소로 연다."""
    host = info.get("host")
    h = "127.0.0.1" if host in ("0.0.0.0", "", None, "::") else host
    return f"http://{h}:{info['port']}/"


def _passthrough(args, secret=True):
    """secret=False 면 --token 을 뺀다 ― server.json 에 남기는 용도."""
    out = []
    for flag, val in (("--host", args.host), ("--port", str(args.port)),
                      ("--machine", args.machine), ("--claude-dir", args.claude_dir),
                      ("--since", args.since), ("--until", args.until),
                      ("--pricing", args.pricing), ("--token", args.token if secret else None)):
        if val:
            out += [flag, str(val)]
    for w in (args.watch or []):
        out += ["--watch", str(_Path(w).expanduser())]
    return out + ["--no-browser"]


def _launcher():
    """콘솔 창을 띄우지 않는 인터프리터를 고른다 (Windows: pythonw)."""
    exe = sys.executable
    if platform.system() == "Windows":
        cand = _Path(exe).with_name("pythonw.exe")
        if cand.exists():
            return str(cand)
    return exe


def do_daemon(args):
    live = running()
    if live:
        print(f"\n  이미 실행 중입니다 → {_view_url(live)}")
        print("  종료: --stop\n")
        if not args.no_browser:
            webbrowser.open(_view_url(live))
        return
    # 기록에 없는 인스턴스가 이 포트에 떠 있으면, 새로 띄운 것이 바인드에 실패해도 아래 대기 루프의
    # ping 은 그쪽이 받아 "시작했습니다"로 잘못 끝난다(2026-09-28 리뷰).
    if _ping(args.host, args.port, timeout=0.5):
        raise SystemExit(f"\n  포트 {args.port} 에 이미 대시보드가 응답합니다(기록 없는 인스턴스).\n"
                         "  그것을 먼저 끄거나 --port 로 다른 번호를 주세요.\n")

    STORE.mkdir(parents=True, exist_ok=True)
    script = str(_Path(__file__).resolve())
    argv = [_launcher(), script] + _passthrough(args)
    log = LOGFILE.open("a", encoding="utf-8")
    log.write(f"\n=== {datetime.now().isoformat(timespec='seconds')} 시작 ===\n")
    log.flush()

    kwargs = {"stdout": log, "stderr": log, "stdin": subprocess.DEVNULL,
              "cwd": str(_Path(script).parent)}
    if platform.system() == "Windows":
        kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED | NEW_GROUP
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(argv, **kwargs)

    for _ in range(40):  # 최대 20초 대기
        if _ping(args.host, args.port, timeout=0.5):
            break
        if proc.poll() is not None:
            raise SystemExit(
                f"\n  백그라운드 시작에 실패했습니다. 원인은 로그에 있습니다:\n  {LOGFILE}\n"
            )
        time.sleep(0.5)
    else:
        raise SystemExit(
            f"\n  20초 안에 응답이 없어 포기했습니다. 로그를 확인하세요:\n  {LOGFILE}\n"
        )

    # 토큰은 파일에 남기지 않는다. --restart 는 had_token 을 보고 다시 달라고 한다.
    info = {"pid": proc.pid, "host": args.host, "port": args.port,
            "args": _passthrough(args, secret=False), "had_token": bool(args.token),
            "started_at": datetime.now().isoformat(timespec="seconds")}
    PIDFILE.write_text(_json.dumps(info), encoding="utf-8")

    url = _view_url(info)
    print(f"\n  백그라운드로 시작했습니다 (pid {proc.pid})")
    print(f"  대시보드  {url}")
    if args.host == "0.0.0.0":
        print(f"  다른 머신에서 → python3 claude-usage.py --push http://{lan_ip()}:{args.port}"
              + (f" --token {args.token}" if args.token else ""))
    print(f"  로그      {LOGFILE}")
    print("  상태 확인: --status   ·   종료: --stop\n")
    if not args.no_browser:
        webbrowser.open(url)


def _pid_is_python(pid):
    """Windows 에서는 그 pid 가 python 인터프리터인지 확인한다. 다른 OS 는 생략."""
    if platform.system() != "Windows":
        return True
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
            stderr=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False
    return b"python" in out.lower()


def do_stop(args):
    try:
        info = _json.loads(PIDFILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("\n  백그라운드로 돌고 있는 것이 없습니다.\n")
        return
    pid = info.get("pid")
    port = info.get("port", 8787)
    # 기록된 pid 가 아직 우리 데몬인지부터 본다. 데몬이 기록을 못 지우고 죽으면
    # (띄운 앱과 함께 강제 종료되는 경우 등) Windows 는 그 pid 를 곧 다른 프로세스에
    # 다시 준다. 확인 없이 taskkill /F 하면 그 엉뚱한 프로세스가 죽는다.
    alive = _ping(info.get("host", "127.0.0.1"), port)
    ours = bool(pid) and alive and _pid_is_python(pid)
    ok = False
    if ours:
        if platform.system() == "Windows":
            ok = os.system(f"taskkill /PID {pid} /F >nul 2>&1") == 0
        else:
            try:
                os.kill(pid, signal.SIGTERM)
                ok = True
            except OSError:
                ok = False
    if ok or not ours:   # 못 끈 인스턴스의 기록은 남긴다 ― 지우면 아무도 다시 못 끈다
        try:
            PIDFILE.unlink()
        except OSError:
            pass
    if ok:
        print(f"\n  종료했습니다 (pid {pid}).\n")
    elif ours:
        print(f"\n  pid {pid} 를 종료하지 못했습니다.\n")
    elif not alive:
        print(f"\n  기록된 인스턴스(pid {pid})가 응답하지 않아 이미 꺼진 것으로 봅니다.")
        print("  그 pid 는 지금 다른 프로세스일 수 있어 건드리지 않고 기록만 지웠습니다.\n")
    else:
        print(f"\n  포트 {port} 는 응답하지만 pid {pid} 가 python 이 아닙니다. 기록이 어긋나 있어")
        print(f"  아무것도 끄지 않고 기록만 지웠습니다. 포트 {port} 에 떠 있는 것은 직접 확인하세요.\n")


def do_restart(ap, args):
    """기록된 인스턴스를 끄고 그때 옵션으로 다시 띄운다. 이번에 준 옵션이 기록보다 우선한다."""
    try:
        info = _json.loads(PIDFILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = None
    if not isinstance(info, dict):
        raise SystemExit("\n  기록된 백그라운드 인스턴스가 없습니다.  시작: --daemon\n")
    saved = info.get("args")
    if not isinstance(saved, list):            # "args" 를 기록하기 전 빌드가 띄운 데몬
        saved = ["--host", str(info.get("host", "127.0.0.1")), "--port", str(info.get("port", 8787))]
        print("  이전 데몬의 --host/--port 만 이어받습니다. --watch·--token 을 썼다면 이번에 같이 주세요.")
    if info.get("had_token") and not args.token:
        raise SystemExit("\n  --token 을 쓰던 인스턴스입니다. 토큰은 저장하지 않으므로 --restart --token <값> 으로 주세요.\n")
    do_stop(args)
    for _ in range(20):                        # 끈 인스턴스가 포트를 놓을 때까지 (최대 5초)
        if not _ping(info.get("host", "127.0.0.1"), info.get("port", 8787), timeout=0.5):
            break
        time.sleep(0.25)
    else:
        raise SystemExit("\n  이전 인스턴스가 아직 응답합니다. 끄지 못했으니 위 메시지를 확인하세요.\n")
    args = ap.parse_args(saved + _sys.argv[1:])   # 뒤에 온 이번 옵션이 기록을 덮는다
    if args.watch:
        args.watch = list(dict.fromkeys(args.watch))
    args.no_browser = True
    do_daemon(args)


def do_status(args):
    live = running()
    if not live:
        print("\n  꺼져 있습니다.  시작: --daemon\n")
        return
    print(f"\n  실행 중 (pid {live.get('pid')}, {live.get('started_at', '?')} 시작)")
    print(f"  대시보드  {_view_url(live)}")
    if live.get("host") == "0.0.0.0":
        print(f"  외부 수신  열림 ― 이 PC 주소 {lan_ip()}")
    n = len(load_remote())
    if n:
        print(f"  보관 중인 원격 머신 {n}대")
    cz = _cache_size()
    if cz:
        print(f"  스캔 캐시  {cz/1e6:.0f}MB  (지우려면 --clear-cache)")
    print(f"  로그      {LOGFILE}")
    print("  종료: --stop\n")


def _cache_size():
    total = 0
    for d in (CACHE_DIR, ):
        try:
            for f in d.glob("*.json"):
                try:
                    total += f.stat().st_size
                except OSError:
                    pass
        except OSError:
            pass
    try:
        total += PAYLOAD_CACHE.stat().st_size
    except OSError:
        pass
    try:
        total += CODEX_CACHE.stat().st_size
    except OSError:
        pass
    return total


def do_clear_cache(args):
    n = 0
    freed = _cache_size()
    try:
        for f in CACHE_DIR.glob("*.json"):
            try:
                f.unlink()
                n += 1
            except OSError:
                pass
    except OSError:
        pass
    try:
        PAYLOAD_CACHE.unlink()
    except OSError:
        pass
    try:
        CODEX_CACHE.unlink()
        n += 1
    except OSError:
        pass
    print(f"\n  캐시 {n}개 삭제, {freed/1e6:.0f}MB 확보.")
    print("  다음 실행 때 전체를 한 번 다시 읽습니다.\n")


def do_diag(args):
    """데이터 규모와 스캔 시간을 찍어본다. 느릴 때 원인 좁히는 용도."""
    root = Path(args.claude_dir).expanduser() / "projects"
    print("\n  트랜스크립트  %s" % root)
    n = 0
    total = 0
    try:
        for f in root.rglob("*.jsonl"):
            try:
                total += f.stat().st_size
                n += 1
            except OSError:
                pass
    except OSError:
        pass
    print(f"  파일 {n:,}개, {total/1e9:.2f}GB")
    print(f"  스캔 캐시 {_cache_size()/1e6:.0f}MB")

    t0 = time.time()
    payload = scan_local(args)
    took = time.time() - t0
    src = payload.get("source", {})
    body = _json.dumps(payload, ensure_ascii=False)
    print(f"\n  스캔 {took:.2f}초")
    print(f"    재사용 {src.get('files_reused', 0):,}개 / 꼬리만 {src.get('files_tail', 0):,}개 "
          f"/ 전체파싱 {src.get('files_full', 0):,}개, 읽은 바이트 {src.get('bytes_read', 0)/1e6:.1f}MB")
    print(f"\n  브라우저로 보내는 데이터 {len(body.encode('utf-8'))/1e6:.2f}MB")
    print(f"    일자 {src.get('days', 0):,} · 프로젝트 {src.get('projects', 0):,} "
          f"· 모델 {src.get('models', 0):,} · 세션 {payload['totals'].get('sessions', 0):,}")
    print(f"    메시지 {payload['totals'].get('m', 0):,} · 토큰 {payload['totals'].get('total', 0):,}")
    print(f"    보관 중인 원격 머신 {len(load_remote())}대")
    print("\n  화면이 느리면 브라우저 화면 맨 아래 '계산 …ms · 그리기 …ms' 숫자도 함께 알려주세요.\n")


def do_serve(args):
    host = args.host
    handler = make_handler(args)
    try:
        srv = Server((host, args.port), handler)
    except OSError as e:
        code = getattr(e, "winerror", None) or e.errno
        if code in (errno.EADDRNOTAVAIL, 10049):
            raise SystemExit(
                f"\n  --host {host} 는 이 PC의 주소가 아닙니다.\n\n"
                "  --host 는 '이 PC의 어느 네트워크 카드로 열지'를 정하는 값입니다.\n"
                "  다른 머신의 주소를 넣는 자리가 아닙니다.\n\n"
                "    이 PC에서만 볼 때         →  --host 생략 (기본값)\n"
                "    다른 머신이 보내게 할 때  →  --host 0.0.0.0\n\n"
                f"  참고로 이 PC의 주소는 {lan_ip()} 입니다. 다른 머신에서는\n"
                f"  --push http://{lan_ip()}:{args.port} 로 이 PC를 가리키면 됩니다.\n"
            )
        if code in (errno.EADDRINUSE, 10048):
            raise SystemExit(
                f"\n  포트 {args.port} 는 이미 다른 프로그램이 쓰고 있습니다.\n"
                "  --port 18888 처럼 다른 번호를 지정하세요.\n"
            )
        raise SystemExit(f"\n  서버를 열 수 없습니다: {e}\n")

    url = _view_url({"host": host, "port": args.port})
    print(f"\n  대시보드  {url}")
    if host == "0.0.0.0":
        print(f"  다른 머신에서 → python3 claude-usage.py --push http://{lan_ip()}:{args.port}"
              + (f" --token {args.token}" if args.token else ""))
    else:
        print("  다른 머신에서도 보내려면 --host 0.0.0.0 으로 다시 실행하세요.")
    if args.watch:
        print(f"  감시 폴더  {', '.join(args.watch)}")
    n = len(load_remote())
    if n:
        print(f"  보관 중인 원격 머신 {n}대")
    print("  종료: Ctrl-C\n")

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    threading.Thread(target=_probe_loop, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  종료했습니다.")
    finally:
        srv.server_close()


def do_push(args):
    probe_claude_limits()
    payload = scan_local(args)
    body = _json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = args.push.rstrip("/") + "/api/ingest"
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if args.token:
        req.add_header("X-Usage-Token", args.token)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
    except Exception as e:
        raise SystemExit(f"전송 실패 ({url}): {e}")
    t = payload["totals"]
    print(f"전송 완료 → {url}  [{payload['machine']['label']}] "
          f"{t['total']:,} tokens / {t['active_days']}일", file=sys.stderr)


def do_export(args):
    probe_claude_limits()
    payload = scan_local(args)
    out = _Path(args.export).expanduser()
    if out.is_dir():
        safe = re.sub(r"[^A-Za-z0-9_.-]", "-", payload["machine"]["label"])
        out = out / f"{safe}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        _json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(out)
    print(f"저장됨: {out} ({out.stat().st_size/1024:.1f} KB)", file=sys.stderr)


def do_install(args):
    """이 머신에 주기 실행을 등록한다 (cron / launchd / 작업 스케줄러)."""
    script = _Path(__file__).resolve()
    system = platform.system()

    if args.push:
        mode, when = "push", "1시간마다"
        py = sys.executable
        target = ["--push", args.push]
    elif args.export:
        mode, when = "push", "1시간마다"
        py = sys.executable
        target = ["--export", str(_Path(args.export).expanduser())]
    else:
        # 대상을 안 주면 = 대시보드를 로그온할 때 자동으로 띄운다
        mode, when = "serve", "로그온할 때"
        py = _launcher()
        target = ["--daemon", "--no-browser", "--host", args.host, "--port", str(args.port)]
        for w in (args.watch or []):
            target += ["--watch", str(_Path(w).expanduser())]
    if args.machine:
        target += ["--machine", args.machine]
    if args.token:
        target += ["--token", args.token]

    def q(t):
        return f'"{t}"' if " " in str(t) else str(t)

    cmd = " ".join([q(py), q(script)] + [q(t) for t in target])

    if system == "Windows":
        sc = "/SC ONLOGON" if mode == "serve" else "/SC HOURLY"
        print(f"\n  PowerShell에서 아래를 실행하세요 ({when}):\n")
        print(f'  schtasks /Create {sc} /TN "ClaudeUsage" /TR "{cmd}" /F\n')
        print('  해제:  schtasks /Delete /TN "ClaudeUsage" /F\n')
        return

    if system == "Darwin":
        plist = _Path.home() / "Library/LaunchAgents/dev.claude-usage.plist"
        argv = [str(py), str(script)] + [str(t) for t in target]
        items = "".join(f"      <string>{a}</string>\n" for a in argv)
        sched = ("  <key>KeepAlive</key><true/>\n" if mode == "serve"
                 else "  <key>StartInterval</key><integer>3600</integer>\n")
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            "  <key>Label</key><string>dev.claude-usage</string>\n"
            f"  <key>ProgramArguments</key><array>\n{items}  </array>\n"
            f"{sched}"
            "  <key>RunAtLoad</key><true/>\n"
            "</dict></plist>\n"
        )
        if args.dry_run:
            print(f"\n--- {plist} ---\n{body}")
            return
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text(body, encoding="utf-8")
        os.system(f'launchctl unload "{plist}" 2>/dev/null')
        rc = os.system(f'launchctl load "{plist}"')
        print(f"\n  등록 완료: {plist}  ({when})")
        print(f"  해제:  launchctl unload {plist} && rm {plist}\n")
        if rc:
            print("  launchctl 등록이 실패했을 수 있습니다. 위 경로를 확인하세요.\n")
        return

    # Linux: cron
    line = ("@reboot " if mode == "serve" else "0 * * * * ") + cmd
    if args.dry_run or not shutil.which("crontab"):
        print(f"\n  crontab -e 에 아래 한 줄을 추가하세요 ({when}):\n\n  {line}\n")
        return
    cur = os.popen("crontab -l 2>/dev/null").read()
    if str(script) in cur:
        print("\n  이미 등록되어 있습니다. crontab -l 로 확인하세요.\n")
        return
    new = (cur.rstrip("\n") + "\n" if cur.strip() else "") + line + "\n"
    p = os.popen("crontab -", "w")
    p.write(new)
    if p.close() is None:
        print(f"\n  등록 완료 ({when}):\n  {line}\n  해제:  crontab -e 로 해당 줄 삭제\n")
    else:
        print(f"\n  자동 등록 실패. crontab -e 에 직접 추가하세요:\n\n  {line}\n")


def main():
    ap = argparse.ArgumentParser(
        prog="claude-usage",
        description="Claude Code 토큰 사용량 대시보드 (단일 파일)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=console_safe(__doc__),
    )
    ap.add_argument("--port", type=int, default=8787, help="대시보드 포트 (기본 8787)")
    ap.add_argument("--host", default="127.0.0.1",
                    help="0.0.0.0 으로 열면 다른 머신이 --push 로 보낼 수 있다")
    ap.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않는다")
    ap.add_argument("--watch", action="append", metavar="DIR",
                    help="공유 폴더를 감시해 다른 머신의 JSON을 읽어들인다 (여러 번 지정 가능)")
    ap.add_argument("--push", metavar="URL", help="이 머신 사용량을 대시보드로 전송하고 종료")
    ap.add_argument("--export", metavar="PATH", help="이 머신 사용량을 JSON 파일로 저장하고 종료")
    ap.add_argument("--token", help="--push 인증용 공유 비밀문자열")
    ap.add_argument("--daemon", action="store_true",
                    help="백그라운드로 띄우고 터미널을 돌려준다 (창을 닫아도 계속 돈다)")
    ap.add_argument("--stop", action="store_true", help="백그라운드 인스턴스를 종료")
    ap.add_argument("--status", action="store_true", help="백그라운드 인스턴스 상태 확인")
    ap.add_argument("--restart", action="store_true",
                    help="백그라운드 인스턴스를 같은 옵션으로 다시 시작 (새 빌드 적용)")
    ap.add_argument("--statusline", action="store_true", help="Claude Code 상태줄에서 한도만 기록")
    ap.add_argument("--diag", action="store_true",
                    help="데이터 규모와 스캔 시간을 출력한다 (느릴 때 원인 확인용)")
    ap.add_argument("--clear-cache", action="store_true",
                    help="스캔 캐시를 지운다 (다음 실행 때 전체를 다시 읽음)")
    ap.add_argument("--install", action="store_true",
                    help="자동 시작 등록. 단독이면 대시보드를 로그온할 때 자동 실행, "
                         "--push/--export 와 함께면 1시간마다 전송")
    ap.add_argument("--dry-run", action="store_true", help="--install 시 등록 대신 내용만 출력")
    ap.add_argument("--machine", help="머신 이름 (기본: hostname)")
    ap.add_argument("--claude-dir", default="~/.claude", help="Claude Code 홈 (기본 ~/.claude)")
    ap.add_argument("--since", help="시작일 YYYY-MM-DD")
    ap.add_argument("--until", help="종료일 YYYY-MM-DD")
    ap.add_argument("--pricing", help="비용 추정 단가표 JSON (USD/1M tokens)")
    ap.add_argument("--print-summary", action="store_true", help="터미널에 사용량 요약 출력")
    args = ap.parse_args()

    if args.statusline:
        do_statusline()
    elif args.diag:
        do_diag(args)
    elif args.clear_cache:
        do_clear_cache(args)
    elif args.stop:
        do_stop(args)
    elif args.restart:
        do_restart(ap, args)
    elif args.status:
        do_status(args)
    elif args.install:
        do_install(args)
    elif args.daemon:
        do_daemon(args)
    elif args.push:
        do_push(args)
    elif args.export:
        do_export(args)
    elif args.print_summary:
        print_summary(scan_local(args))
    else:
        do_serve(args)


if __name__ == "__main__":
    main()
