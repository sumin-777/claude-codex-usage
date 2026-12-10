#!/usr/bin/env python3
"""
claude-usage-merge ― 여러 머신의 수집 결과를 하나로 합친다.

각 PC/서버에서 claude-usage-collect.py 로 만든 JSON들을 한 폴더(동기화 폴더,
git repo 등)에 모아두고 이 스크립트를 돌리면 대시보드가 읽는 merged.json 이 나온다.

    python3 claude-usage-merge.py ./data -o ./data/merged.json

같은 머신 id의 파일이 여러 개면 generated_at 이 가장 최신인 것만 쓴다.
"""

import argparse
import json
import math
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA_VERSION = 2
KEYS = ("i", "o", "cw", "cr", "cw1", "cw5", "th", "m")
RECENT_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})$"
)


def merge_bucket(dst, src):
    for k in KEYS:
        dst[k] = dst.get(k, 0) + src.get(k, 0)
    return dst


def recent_time(entry):
    match = RECENT_RE.match(str(entry.get("last", "")))
    if not match:
        return datetime.min
    try:
        value = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%S")
        offset = match.group(2)
        if offset != "Z":
            digits = offset[1:].replace(":", "")
            delta = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
            value -= delta if offset[0] == "+" else -delta
        return value
    except ValueError:
        return datetime.min


def normalize_claude_limits(value):
    if not isinstance(value, dict) or recent_time({"last": value.get("recorded_at")}) == datetime.min:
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
    # collect.py 의 normalize_claude_limits 와 같은 규칙: 모델별 주간 한도, 주간 한도의 사용처별 몫
    for key, need_reset in (("scoped", True), ("weekly_breakdown", False)):
        rows = []
        for row in value.get(key) if isinstance(value.get(key), list) else []:
            if not isinstance(row, dict) or not isinstance(row.get("label"), str) or not row["label"].strip():
                continue
            used, reset = row.get("used_percentage"), row.get("resets_at")
            if not isinstance(used, (int, float)) or isinstance(used, bool) or not math.isfinite(used) or used < 0:
                continue
            item = {"label": row["label"].strip()[:40], "used_percentage": used}
            if need_reset:
                if not isinstance(reset, (int, float)) or isinstance(reset, bool) or \
                        not math.isfinite(reset) or reset <= 0:
                    continue
                item["resets_at"] = reset
            rows.append(item)
        if rows:
            clean[key] = rows
    return clean


def normalize_machine(d):
    for bucket in [d.get("totals", {})]:
        if isinstance(bucket, dict):
            for key in ("cw1", "cw5", "th"):
                bucket.setdefault(key, 0)
    for section in ("daily", "hourly", "models", "projects"):
        buckets = d.get(section, {})
        if not isinstance(buckets, dict):
            continue
        for bucket in buckets.values():
            if isinstance(bucket, dict):
                for key in ("cw1", "cw5", "th"):
                    bucket.setdefault(key, 0)
    recent = d.get("recent_sessions")
    clean = {}
    if isinstance(recent, dict):
        for project, entries in recent.items():
            kept = []
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict) or recent_time(entry) == datetime.min:
                    continue
                ctx, messages = entry.get("ctx"), entry.get("m")
                if (not isinstance(ctx, (int, float)) or isinstance(ctx, bool) or ctx < 0 or
                        not isinstance(messages, (int, float)) or isinstance(messages, bool) or messages < 0):
                    continue
                kept.append({"last": entry["last"], "ctx": int(ctx), "m": int(messages)})
            if kept:
                clean[str(project)] = sorted(kept, key=recent_time, reverse=True)[:5]
    if clean:
        d["recent_sessions"] = clean
    else:
        d.pop("recent_sessions", None)
    limits = normalize_claude_limits(d.get("claude_limits"))
    if limits:
        d["claude_limits"] = limits
    else:
        d.pop("claude_limits", None)
    # 한도에 걸린 순간의 빈 Codex 보고(창 없음)는 최신값으로 뽑히면 미터가 사라진다.
    codex = d.get("codex")
    if isinstance(codex, dict) and isinstance(codex.get("limits"), dict) and not codex["limits"].get("windows"):
        codex.pop("limits", None)
    return d


def load_machines(paths):
    """머신 id별로 가장 최신 스냅샷만 남긴다."""
    best = {}
    for p in paths:
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f"  ! 건너뜀 {p}: {e}", file=sys.stderr)
            continue
        if d.get("schema") not in (1, 2) or "machine" not in d:
            print(f"  ! 형식 불일치, 건너뜀: {p}", file=sys.stderr)
            continue
        normalize_machine(d)
        mid = d["machine"]["id"]
        prev = best.get(mid)
        if prev is None or d.get("generated_at", "") > prev.get("generated_at", ""):
            best[mid] = d
    return list(best.values())


def merge(machines):
    daily = defaultdict(dict)
    hourly = defaultdict(dict)
    daily_by_machine = defaultdict(dict)
    models = defaultdict(dict)
    projects = defaultdict(dict)
    hours = [0] * 24
    weekday_hour = [[0] * 24 for _ in range(7)]
    totals = {k: 0 for k in KEYS}
    totals["sessions"] = 0
    codex_daily = defaultdict(dict)
    codex_limits = None
    claude_limits = None
    limit_hits = {}
    recent_sessions = defaultdict(list)

    for d in machines:
        label = d["machine"]["label"]
        for day, b in d.get("daily", {}).items():
            merge_bucket(daily[day], b)
            daily[day]["s"] = daily[day].get("s", 0) + b.get("s", 0)
            daily_by_machine[day][label] = (
                daily_by_machine[day].get(label, 0)
                + sum(b.get(k, 0) for k in ("i", "o", "cw", "cr"))
            )
        for hour, b in d.get("hourly", {}).items():
            merge_bucket(hourly[hour], b)
        for name, b in d.get("models", {}).items():
            merge_bucket(models[name], b)
        for name, b in d.get("projects", {}).items():
            tgt = projects[f"{name}"]
            merge_bucket(tgt, b)
            if b.get("last") and b["last"] > tgt.get("last", ""):
                tgt["last"] = b["last"]
        for name, entries in d.get("recent_sessions", {}).items():
            for entry in entries:
                item = dict(entry)
                item["machine"] = label
                recent_sessions[name].append(item)
        for i, v in enumerate(d.get("hours", [])[:24]):
            hours[i] += v
        for wd, row in enumerate(d.get("weekday_hour", [])[:7]):
            for h, v in enumerate(row[:24]):
                weekday_hour[wd][h] += v
        for k in KEYS:
            totals[k] += d.get("totals", {}).get(k, 0)
        totals["sessions"] += d.get("totals", {}).get("sessions", 0)
        codex = d.get("codex")
        if isinstance(codex, dict):
            for day, b in codex.get("daily", {}).items():
                merge_bucket(codex_daily[day], b)
            limits = codex.get("limits")
            if limits and (codex_limits is None or
                           limits.get("at", "") > codex_limits.get("at", "")):
                codex_limits = limits
        limits = d.get("claude_limits")
        if limits and (claude_limits is None or
                       recent_time({"last": limits["recorded_at"]}) >
                       recent_time({"last": claude_limits["recorded_at"]})):
            claude_limits = limits
        for hit in d.get("limit_hits") or []:
            key = (hit.get("requestId"), hit.get("timestamp"))
            item = dict(hit)
            item["machine"] = label
            limit_hits[key] = item

    days = sorted(daily.keys())
    totals["total"] = sum(totals[k] for k in ("i", "o", "cw", "cr"))
    totals["active_days"] = len(days)

    cur = best = 0
    if days:
        dates = [datetime.strptime(x, "%Y-%m-%d").date() for x in days]
        run = best = 1
        for a, b in zip(dates, dates[1:]):
            run = run + 1 if (b - a).days == 1 else 1
            best = max(best, run)
        cur = run if (datetime.now().date() - dates[-1]).days <= 1 else 0

    out = {
        "schema": SCHEMA_VERSION,
        "kind": "merged",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "machines": machines,                  # 대시보드 ingest() 가 머신마다 원본 payload 를 요구한다
        "range": {"first": days[0] if days else None, "last": days[-1] if days else None},
        "totals": totals,
        "streak": {"current": cur, "max": best},
        "peak_hour": max(range(24), key=lambda h: hours[h]) if any(hours) else None,
        "top_model": (
            max(models.items(), key=lambda kv: sum(kv[1].get(k, 0) for k in ("i", "o", "cw", "cr")))[0]
            if models else None
        ),
        "daily": dict(daily),
        "daily_by_machine": {d: v for d, v in daily_by_machine.items()},
        "models": dict(models),
        "projects": dict(projects),
        "hours": hours,
        "weekday_hour": weekday_hour,
    }
    if hourly:
        out["hourly"] = dict(hourly)
    if claude_limits:
        out["claude_limits"] = claude_limits
    if recent_sessions:
        out["recent_sessions"] = {
            project: sorted(entries, key=recent_time, reverse=True)[:5]
            for project, entries in recent_sessions.items()
        }
    if codex_daily or codex_limits:
        codex_totals = {k: 0 for k in KEYS}
        for b in codex_daily.values():
            merge_bucket(codex_totals, b)
        codex_totals["total"] = sum(codex_totals[k] for k in ("i", "o", "cw", "cr"))
        out["codex"] = {"daily": dict(codex_daily), "totals": codex_totals}
        if codex_limits:
            out["codex"]["limits"] = codex_limits
    if limit_hits:
        out["limit_hits"] = sorted(
            limit_hits.values(), key=lambda x: x.get("timestamp", ""), reverse=True)[:200]
    return out


def main():
    ap = argparse.ArgumentParser(description="머신별 수집 JSON을 하나로 병합")
    ap.add_argument("inputs", nargs="+", help="JSON 파일 또는 폴더")
    ap.add_argument("-o", "--output", default="merged.json")
    args = ap.parse_args()

    paths = []
    for i in args.inputs:
        p = Path(i).expanduser()
        if p.is_dir():
            paths += [x for x in sorted(p.glob("*.json")) if x.name != Path(args.output).name]
        elif p.is_file():
            paths.append(p)

    machines = load_machines(paths)
    if not machines:
        raise SystemExit("병합할 수집 파일이 없습니다.")

    out = merge(machines)
    Path(args.output).expanduser().parent.mkdir(parents=True, exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(
        f"머신 {len(machines)}대 병합 → {args.output}  "
        f"({out['totals']['total']:,} tokens, {out['totals']['active_days']}일)",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
