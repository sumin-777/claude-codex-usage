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

@@CORE@@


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
PAGE = r"""@@HTML@@"""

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
