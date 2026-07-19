"""
========================================
tools/hold/core.py — hold 普通存入分支（含自动合并）
========================================

非 feel、非 pinned 时走这里：优先调 LLM 自动打标，失败则用本地中性元数据，
再用检索找近似桶，
超过 merge_threshold 则合并（hold 用 raw_merge=True 拼接原文，不压缩），
否则新建。

关键行为：
- analyze() 失败（API key/限流/网络不可用）时仍逐字保存正文，只降级元数据
- 她/他显式 valence/arousal 优先于 LLM 打标
- 调 _common.merge_or_create 走合并/新建
- iter 2.0：source_tool 写 ``hold``；合并到老桶时只更新 ``last_merged_by``
- embedding 失败时桶正常创建，返回追加向量化降级警告
- 写完 fire-and-forget：plan 自动闭环判断 + 新桶疑似重复扫描

不做什么（边界）：
- 不做 pinned 配额检查（那是 pinned 分支的事）
- 不做单桶字节上限校验（已在 dispatch 入口做过）

对外暴露：store_core(content, extra_tags, importance, valence, arousal,
                     why_remembered, meaning, media) → str
========================================
"""

import asyncio
import re

from .. import _runtime as rt
from .._common import merge_or_create, check_duplicate_for, check_plan_resolution

_CONFLICT_SCORE_THRESHOLD = 82.0
_CONFLICT_TOPK = 5
_DATE_RE = re.compile(
    r"\b(?:20\d{2}|19\d{2})[-/.](?:0?[1-9]|1[0-2])[-/.](?:0?[1-9]|[12]\d|3[01])\b"
)
_NUMBER_RE = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:%|[a-zA-Z\u4e00-\u9fff]{0,4})?")


def _facts_for_conflict(text: str) -> dict[str, set[str]]:
    dates = {m.group(0).replace("/", "-").replace(".", "-") for m in _DATE_RE.finditer(text)}
    without_dates = _DATE_RE.sub(" ", text)
    numbers = {
        m.group(0)
        for m in _NUMBER_RE.finditer(without_dates)
    }
    return {"dates": dates, "numbers": numbers}


def _conflict_points(new_text: str, old_text: str) -> list[str]:
    new_facts = _facts_for_conflict(new_text)
    old_facts = _facts_for_conflict(old_text)
    points: list[str] = []
    if new_facts["dates"] and old_facts["dates"] and not (
        new_facts["dates"] & old_facts["dates"]
    ):
        points.append(
            "日期不一致: 新="
            + ",".join(sorted(new_facts["dates"])[:3])
            + " / 旧="
            + ",".join(sorted(old_facts["dates"])[:3])
        )
    if new_facts["numbers"] and old_facts["numbers"] and not (
        new_facts["numbers"] & old_facts["numbers"]
    ):
        points.append(
            "数字不一致: 新="
            + ",".join(sorted(new_facts["numbers"])[:4])
            + " / 旧="
            + ",".join(sorted(old_facts["numbers"])[:4])
        )
    return points


async def _detect_hold_conflicts(content: str, domain: list) -> list[dict]:
    try:
        candidates = await rt.bucket_mgr.search(
            content,
            limit=_CONFLICT_TOPK,
            domain_filter=domain or None,
        )
    except Exception as exc:
        rt.logger.warning(f"hold conflict scan failed: {exc}")
        return []

    conflicts: list[dict] = []
    for bucket in candidates:
        try:
            score = float(bucket.get("score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        if score < _CONFLICT_SCORE_THRESHOLD:
            continue
        meta = bucket.get("metadata", {}) or {}
        if meta.get("type") in ("feel", "plan", "letter"):
            continue
        points = _conflict_points(content, str(bucket.get("content") or ""))
        if points:
            conflicts.append({
                "id": bucket.get("id", ""),
                "name": meta.get("name") or bucket.get("id", ""),
                "points": points,
            })
    return conflicts


def _format_conflict_warning(conflicts: list[dict]) -> str:
    if not conflicts:
        return ""
    lines = ["⚠️ 可能存在事实冲突，本次未合并旧桶，请人工裁决："]
    for item in conflicts[:3]:
        lines.append(
            f"- 旧桶 {item.get('id')}《{item.get('name')}》: "
            + "；".join(item.get("points") or [])
        )
    return "\n".join(lines)


async def store_core(
    content: str,
    extra_tags: list,
    importance: int,
    valence: float,
    arousal: float,
    why_remembered: str,
    meaning: str = "",
    media: list | str | None = None,
    test_data: bool = False,
    trigger_date: str = "",
) -> str:
    metadata_fallback = False
    try:
        analysis = await rt.dehydrator.analyze(content)
    except Exception as e:
        metadata_fallback = True
        rt.logger.warning(
            "hold metadata analysis failed; preserving raw content with local defaults / "
            f"hold 打标失败，使用本地默认元数据并原样保存正文: {type(e).__name__}: {e}"
        )
        default_analysis = getattr(rt.dehydrator, "_default_analysis", None)
        analysis = default_analysis() if callable(default_analysis) else {
            "domain": ["未分类"],
            "valence": 0.5,
            "arousal": 0.3,
            "tags": [],
            "suggested_name": "",
        }

    domain = analysis.get("domain") or ["未分类"]
    if not isinstance(domain, list):
        domain = ["未分类"]
    _v = analysis.get("valence", 0.5)
    _a = analysis.get("arousal", 0.3)
    final_valence = valence if 0 <= valence <= 1 else (float(_v) if _v is not None else 0.5)
    final_arousal = arousal if 0 <= arousal <= 1 else (float(_a) if _a is not None else 0.3)
    _raw_tags = analysis.get("tags") or []
    all_tags = list(dict.fromkeys((_raw_tags if isinstance(_raw_tags, list) else []) + extra_tags))
    suggested_name = analysis.get("suggested_name", "")
    conflicts = await _detect_hold_conflicts(content, domain)

    result_name, is_merged, embed_warn = await merge_or_create(
        content=content,
        tags=all_tags,
        importance=importance,
        domain=domain,
        valence=final_valence,
        arousal=final_arousal,
        name=suggested_name,
        raw_merge=True,
        why_remembered=why_remembered,
        source_tool="hold",
        meaning=meaning,
        media=media,
        test_data=test_data,
        trigger_date=trigger_date,
        skip_merge=bool(conflicts),
    )

    action = "合并→" if is_merged else "新建→"
    asyncio.create_task(check_plan_resolution(content, source_bucket_id=result_name))
    if not is_merged:
        asyncio.create_task(check_duplicate_for(result_name, content))
    result = f"{action}{result_name} {','.join(str(d) for d in domain if d is not None)}"
    if embed_warn:
        result += f"\n⚠️ {embed_warn}"
    if metadata_fallback:
        result += "\n⚠️ 打标 API 暂不可用：正文已逐字保存，未做任何压缩；元数据暂用本地中性值。"
    conflict_warning = _format_conflict_warning(conflicts)
    if conflict_warning:
        result += "\n" + conflict_warning
    return result
