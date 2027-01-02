import sys
from typing import Optional

from moss.llm_client import LLMClient
from moss.models import ParsedResult
from moss.prompts import (
    INGEST_PROMPT_TEMPLATE,
    MEETING_PROMPT_TEMPLATE,
    SYSTEM_PROMPT,
    org_vocabulary_block,
)
from moss.skills import Skill


class Extractor:
    # 分块起点（字符）。输出尺寸无法先验知道（取决于决策密度与模型啰嗦程度）：块被 max_tokens
    # 截断就对半再试，直到放得下——固定块尺寸在契约字段（M6 P2）加入后必然失效。
    CHUNK_CHARS = 2000
    MAX_DEPTH = 6

    def __init__(self, llm_client: Optional[LLMClient] = None):
        self.llm = llm_client or LLMClient()

    def extract(self, text: str, existing_context: str = "", skill: Optional[Skill] = None) -> ParsedResult:
        sys_prompt = skill.system_prompt if skill and skill.system_prompt else SYSTEM_PROMPT
        if len(text) <= self.CHUNK_CHARS:
            return self._extract_adaptive(text, sys_prompt, existing_context)
        parts = [self._extract_adaptive(c, sys_prompt, existing_context) for c in self._chunks(text)]
        return self._merge(parts)

    def _extract_adaptive(self, text: str, sys_prompt: str, existing_context: str, depth: int = 0) -> ParsedResult:
        part, truncated = self._extract_chunk(text, sys_prompt, existing_context)
        if truncated and depth < self.MAX_DEPTH and "\n" in text.strip():
            return self._merge([self._extract_adaptive(h, sys_prompt, existing_context, depth + 1)
                                for h in self._halve(text)])
        return part

    def _halve(self, text: str) -> tuple[str, str]:
        lines = text.split("\n")
        mid = len(lines) // 2
        return "\n".join(lines[:mid]), "\n".join(lines[mid:])

    def _chunks(self, text: str) -> list[str]:
        """按段落边界切块，每块 ≤ CHUNK_CHARS；超长单段硬切。"""
        chunks: list[str] = []
        buf = ""
        for para in text.split("\n"):
            if len(para) > self.CHUNK_CHARS:
                if buf:
                    chunks.append(buf)
                    buf = ""
                chunks.extend(para[i:i + self.CHUNK_CHARS] for i in range(0, len(para), self.CHUNK_CHARS))
                continue
            if len(buf) + len(para) + 1 > self.CHUNK_CHARS and buf:
                chunks.append(buf)
                buf = para
            else:
                buf = f"{buf}\n{para}" if buf else para
        if buf:
            chunks.append(buf)
        return chunks

    def _merge(self, parts: list[ParsedResult]) -> ParsedResult:
        """合并分块结果：按标题去重；块内失败记入 extract_error（响亮但不丢其余块）。"""
        merged: dict = {"decisions": [], "issues": [], "assignments": [], "updates": [],
                        "risks": [], "candidate_matches": [], "governance_gaps": []}
        errors: list[str] = []
        seen: set[str] = set()
        for part in parts:
            if part.extract_error:
                errors.append(part.extract_error)
            for d in part.decisions:
                if d.get("title") not in seen:
                    seen.add(d.get("title"))
                    merged["decisions"].append(d)
            for key in ("issues", "assignments", "updates", "risks", "candidate_matches", "governance_gaps"):
                merged[key].extend(getattr(part, key))
        result = ParsedResult(**merged)
        if errors:
            result.extract_error = "；".join(dict.fromkeys(errors))
        return result

    def _extract_chunk(self, text: str, sys_prompt: str, existing_context: str) -> tuple[ParsedResult, bool]:
        """返回 (结果, 是否被截断)。截断的 JSON 必然解析失败——不静默归零，交上层对半重试。"""
        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": INGEST_PROMPT_TEMPLATE.format(
                text=text,
                existing_context=existing_context or "(No existing decisions or issues)",
                org_vocabulary=org_vocabulary_block(),
            )},
        ]
        try:
            raw = self._call_llm(messages)
            if getattr(self.llm, "last_finish_reason", None) == "length":
                return ParsedResult(extract_error="LLM 输出被截断（finish_reason=length）"), True
            return ParsedResult(**self._parse_json(raw)), False
        except Exception as e:
            print(f"[Extractor] LLM extraction failed: {e}", file=sys.stderr)
            return ParsedResult(extract_error=str(e)), False

    def meeting_extract(self, text: str, existing_decisions: list[dict]) -> dict:
        decision_summary = self._format_existing_decisions(existing_decisions)
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": MEETING_PROMPT_TEMPLATE.format(
                    text=text, existing_decisions=decision_summary
                ),
            },
        ]
        try:
            raw = self._call_llm(messages)
            return self._parse_json(raw)
        except Exception as e:
            print(f"[Extractor] Meeting extraction failed: {e}", file=sys.stderr)
            return {"extracted": {}, "candidate_matches": [], "governance_gaps": []}

    def _call_llm(self, messages: list[dict]) -> str:
        return self.llm.chat(messages)

    def _parse_json(self, raw: str) -> dict:
        return LLMClient._parse_json(raw)

    def _format_existing_decisions(self, decisions: list[dict]) -> str:
        if not decisions:
            return "(No existing decisions)"
        lines = []
        for d in decisions:
            owner = d.get("owner") or "Unassigned"
            status = d.get("status", "OPEN")
            lines.append(f"- {d['id']}: {d['title']} (Owner: {owner}, Status: {status})")
        return "\n".join(lines)
