"""一键 CVE 的用户导向配置

用户可以在启动前指定：
- 自由文本提示词（本次想挖什么方向、什么要求）
- 结构化筛选条件（stars 下限、语言、关键词、CVSS 下限、是否必须有 advisory）

这里负责规范化这些输入，并把它们渲染成两段内容：
1. GitHub 搜索查询片段（影响「找哪些项目」）
2. Agent 初始提示词片段（影响「怎么挖」）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# 允许选择的目标漏洞等级，与 Finding 报告的 severity 对齐
VALID_MIN_SEVERITY = ("critical", "high", "medium", "low", "info")

SEVERITY_ORDER = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}

SEVERITY_LABEL_ZH = {
    "critical": "严重 (Critical)",
    "high": "高危 (High)",
    "medium": "中危 (Medium)",
    "low": "低危 (Low)",
    "info": "信息 (Info)",
}


@dataclass
class OneClickCveGuidance:
    """一键 CVE 的用户导向配置"""

    prompt: str = ""
    min_stars: int | None = None
    language: str | None = None
    keywords: list[str] = field(default_factory=list)
    min_cvss: float | None = None
    min_severity: str | None = None

    def is_empty(self) -> bool:
        return not (
            self.prompt.strip()
            or self.min_stars is not None
            or self.language
            or self.keywords
            or self.min_cvss is not None
            or self.min_severity
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "prompt": self.prompt.strip(),
            "min_stars": self.min_stars,
            "language": self.language,
            "keywords": list(self.keywords),
            "min_cvss": self.min_cvss,
            "min_severity": self.min_severity,
        }

    def search_query_pieces(self) -> list[str]:
        """拼进 GitHub 搜索语句的条件。"""
        pieces: list[str] = []
        if self.min_stars and self.min_stars > 0:
            pieces.append(f"stars:>={int(self.min_stars)}")
        if self.language:
            pieces.append(f"language:{self.language}")
        for keyword in self.keywords:
            cleaned = keyword.strip()
            if cleaned:
                pieces.append(cleaned)
        return pieces

    def agent_prompt_block(self) -> str:
        """注入到 Agent 初始提示词中的用户要求。"""
        lines: list[str] = []
        if self.prompt.strip():
            lines.append("用户本次的审计方向与要求：")
            lines.append(self.prompt.strip())

        constraints: list[str] = []
        if self.min_cvss is not None:
            constraints.append(f"只关注 CVSS 评分不低于 {self.min_cvss:g} 的漏洞。")
        if self.min_severity:
            label = SEVERITY_LABEL_ZH.get(self.min_severity, self.min_severity)
            constraints.append(f"漏洞严重级别必须达到 {label} 及以上，低于该等级的候选直接放弃。")
        if self.language:
            constraints.append(f"优先关注 {self.language} 相关代码路径。")
        if self.keywords:
            constraints.append(f"优先覆盖与这些关键词相关的模块：{', '.join(self.keywords)}。")

        if constraints:
            lines.append("必须满足的硬性约束：")
            lines.extend(f"- {item}" for item in constraints)

        if not lines:
            return ""
        return "\n".join(lines)


def _coerce_int(value: Any, *, minimum: int = 0, maximum: int = 10_000_000) -> int | None:
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed < minimum:
        return None
    return min(parsed, maximum)


def _coerce_float(value: Any, *, minimum: float = 0.0, maximum: float = 10.0) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed < minimum:
        return None
    return min(parsed, maximum)


def _coerce_keywords(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    if isinstance(value, str):
        raw_items = value.replace("，", ",").split(",")
    elif isinstance(value, (list, tuple, set)):
        raw_items = [str(item) for item in value]
    else:
        return []

    keywords: list[str] = []
    for item in raw_items:
        cleaned = str(item).strip()
        # GitHub 搜索语法里的分隔符会破坏查询，这里直接过滤掉
        if not cleaned or any(char in cleaned for char in '"():'):
            continue
        if cleaned not in keywords:
            keywords.append(cleaned)
    return keywords[:8]


def _coerce_severity(value: Any) -> str | None:
    if value in (None, ""):
        return None
    normalized = str(value).strip().lower()
    return normalized if normalized in VALID_MIN_SEVERITY else None


def parse_guidance(payload: Any) -> OneClickCveGuidance:
    """把请求里的原始数据解析成 Guidance。"""
    if payload is None:
        return OneClickCveGuidance()
    if isinstance(payload, OneClickCveGuidance):
        return payload
    if not isinstance(payload, dict):
        return OneClickCveGuidance()

    prompt = str(payload.get("prompt") or "").strip()
    if len(prompt) > 4000:
        prompt = prompt[:4000]

    language = payload.get("language")
    language = str(language).strip() if language not in (None, "") else None

    return OneClickCveGuidance(
        prompt=prompt,
        min_stars=_coerce_int(payload.get("min_stars")),
        language=language or None,
        keywords=_coerce_keywords(payload.get("keywords")),
        min_cvss=_coerce_float(payload.get("min_cvss")),
        min_severity=_coerce_severity(payload.get("min_severity")),
    )


def saved_guidance(batch: Any) -> OneClickCveGuidance:
    """Read dedicated fields first, falling back to legacy snapshots without writes."""
    summary = batch.summary_json if isinstance(batch.summary_json, dict) else {}
    legacy = summary.get("guidance")
    payload = dict(legacy) if isinstance(legacy, dict) else {}
    filters = getattr(batch, "filters_json", None)
    if isinstance(filters, dict):
        payload.update(filters)
    prompt = getattr(batch, "user_prompt", None)
    if prompt is not None:
        payload["prompt"] = prompt
    return parse_guidance(payload)
