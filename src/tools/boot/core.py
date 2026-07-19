"""
tools/boot/core.py — one-shot startup context.
"""

from __future__ import annotations

import json
import random
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from utils import count_tokens_approx, now_iso, parse_iso_datetime
from .. import _runtime as rt

_PINNED_CHARS = 2000
_RECENT_LIMIT = 5
_PLAN_LIMIT = 20
_TRIGGER_LIMIT = 20
_MAILBOX_MAX_CHARS = 4000


def _meta(bucket: dict) -> dict:
    return bucket.get("metadata", {}) or {}


def _content(bucket: dict) -> str:
    value = bucket.get("content", "")
    return value if isinstance(value, str) else str(value or "")


def _name(bucket: dict) -> str:
    meta = _meta(bucket)
    return str(meta.get("name") or bucket.get("id") or "")


def _clip(text: str, limit: int) -> str:
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated at {limit} chars]"


def _timestamp(bucket: dict) -> str:
    meta = _meta(bucket)
    return str(meta.get("last_active") or meta.get("created") or "")


def _mailbox_path() -> Path:
    base_dir = str(getattr(rt.bucket_mgr, "base_dir", "") or ".")
    return Path(base_dir) / "_mailbox" / "messages.jsonl"


def _append_mailbox_message(message: str) -> None:
    message = str(message or "").strip()
    if not message:
        return
    path = _mailbox_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "created": now_iso(),
        "message": message[:_MAILBOX_MAX_CHARS],
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def _latest_mailbox_message() -> str:
    path = _mailbox_path()
    if not path.exists():
        return "（信箱暂无留言）"
    latest: dict | None = None
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and item.get("message"):
                    latest = item
    except OSError:
        return "（信箱读取失败）"
    if not latest:
        return "（信箱暂无留言）"
    return f"{latest.get('created', '')}\n{latest.get('message', '')}"


def _render_bucket_line(bucket: dict, *, body_chars: int = 360) -> str:
    meta = _meta(bucket)
    bid = bucket.get("id", "")
    domains = ",".join(str(d) for d in (meta.get("domain") or []) if d)
    return (
        f"[{bid}] {_name(bucket)} | {domains or '未分类'} | "
        f"importance={meta.get('importance', '?')}\n"
        + _clip(_content(bucket).strip(), body_chars)
    )


def _parse_date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def _trigger_items(buckets: list[dict], today: date) -> list[dict]:
    items = []
    for bucket in buckets:
        meta = _meta(bucket)
        trigger_date = _parse_date(meta.get("trigger_date"))
        if not trigger_date or trigger_date > today:
            continue
        if meta.get("trigger_handled"):
            continue
        items.append(bucket)
    items.sort(key=lambda b: str(_meta(b).get("trigger_date") or ""))
    return items[:_TRIGGER_LIMIT]


def _older_feels(buckets: list[dict], min_age_days: int) -> list[dict]:
    cutoff = datetime.now() - timedelta(days=max(0, min_age_days))
    feels = []
    for bucket in buckets:
        meta = _meta(bucket)
        if meta.get("type") != "feel":
            continue
        try:
            created = parse_iso_datetime(meta.get("created") or "")
        except (TypeError, ValueError):
            continue
        if created <= cutoff:
            feels.append(bucket)
    return feels


async def boot_context(
    max_tokens: Optional[int] = 12000,
    pinned_chars: Optional[int] = _PINNED_CHARS,
    mailbox_message: Optional[str] = "",
    feel_min_age_days: Optional[int] = 7,
    include_sealed: Optional[bool] = False,
) -> str:
    if include_sealed is None:
        include_sealed = False
    try:
        max_tokens = max(2000, min(30000, int(max_tokens or 12000)))
    except (TypeError, ValueError, OverflowError):
        max_tokens = 12000
    try:
        pinned_chars = max(2000, min(8000, int(pinned_chars or _PINNED_CHARS)))
    except (TypeError, ValueError, OverflowError):
        pinned_chars = _PINNED_CHARS
    try:
        feel_min_age_days = max(0, min(3650, int(feel_min_age_days or 7)))
    except (TypeError, ValueError, OverflowError):
        feel_min_age_days = 7

    if mailbox_message:
        _append_mailbox_message(str(mailbox_message))

    await rt.decay_engine.ensure_started()
    try:
        active = await rt.bucket_mgr.list_all(
            include_archive=False,
            include_sealed=bool(include_sealed),
        )
        with_archive = await rt.bucket_mgr.list_all(
            include_archive=True,
            include_sealed=bool(include_sealed),
        )
    except Exception as exc:
        return f"boot 读取记忆失败: {exc}"

    pinned = [
        b for b in active
        if (
            _meta(b).get("pinned")
            or _meta(b).get("protected")
            or _meta(b).get("type") == "permanent"
        )
        and _meta(b).get("type") not in ("letter", "self", "i")
    ]
    pinned.sort(key=lambda b: (int(_meta(b).get("importance") or 0), _timestamp(b)), reverse=True)

    archived = [
        b for b in with_archive
        if _meta(b).get("type") == "archived" or _meta(b).get("deleted_at")
    ]
    archived.sort(key=_timestamp, reverse=True)

    plans = [
        b for b in active
        if _meta(b).get("type") == "plan"
        and _meta(b).get("status", "active") == "active"
    ]
    plans.sort(key=_timestamp, reverse=True)

    triggers = _trigger_items(active, date.today())
    feels = _older_feels(active, feel_min_age_days)
    feel_echo = random.choice(feels) if feels else None

    sections: list[str] = ["=== Boot ==="]
    if pinned:
        blocks = [
            f"[{b.get('id')}] {_name(b)}\n{_clip(_content(b).strip(), int(pinned_chars))}"
            for b in pinned
        ]
        sections.append("=== 钉选桶摘要 ===\n" + "\n---\n".join(blocks))
    else:
        sections.append("=== 钉选桶摘要 ===\n（暂无钉选/固化桶）")

    if archived:
        sections.append(
            "=== 最近归档/会话摘要 ===\n"
            + "\n---\n".join(_render_bucket_line(b, body_chars=300) for b in archived[:_RECENT_LIMIT])
        )
    else:
        sections.append("=== 最近归档/会话摘要 ===\n（暂无归档/会话摘要）")

    if plans:
        sections.append(
            "=== 未完结待办 ===\n"
            + "\n---\n".join(_render_bucket_line(b, body_chars=260) for b in plans[:_PLAN_LIMIT])
        )
    else:
        sections.append("=== 未完结待办 ===\n（暂无 active plan）")

    sections.append("=== 信箱最新一封 ===\n" + _latest_mailbox_message())

    if feel_echo:
        sections.append("=== 感受回声 ===\n" + _render_bucket_line(feel_echo, body_chars=700))
    else:
        sections.append("=== 感受回声 ===\n（暂无超过年龄阈值的感受类记忆）")

    if triggers:
        sections.append(
            "=== 今日浮现 ===\n"
            + "\n---\n".join(_render_bucket_line(b, body_chars=360) for b in triggers)
            + "\n\n处理后用 trace(bucket_id=\"...\", trigger_handled=1) 标记。"
        )
    else:
        sections.append("=== 今日浮现 ===\n（暂无到期或逾期未处理记忆）")

    output = "\n\n".join(sections)
    if count_tokens_approx(output) <= max_tokens:
        return output
    return _clip(output, max_tokens * 4)
