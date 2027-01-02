"""M14 · 演示就绪——现场条件下五条路径缺陷（本机实测暴露）。

客户现场与实验室的差异：代理剥离鉴权头 / SOCKS 环境变量、GBK 编码、docx/pdf 上传、
超长纪要、模型输出截断。每一条此前都是裸 traceback 或静默归零。
"""
from __future__ import annotations

import json

import pytest

from moss.extractor import Extractor
from moss.models import ParsedResult
from moss.sources.file_source import FileSource


class _StubLLM:
    """记录调用的桩：按 chunk 返回一条决策，或模拟截断。"""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.calls: list[str] = []

    def chat(self, messages: list, **kw) -> str:
        self.calls.append(messages[-1]["content"])
        n = len(self.calls)
        return json.dumps({"decisions": [{"title": f"决策 {n}"}], "issues": [], "assignments": [],
                           "updates": [], "risks": []}, ensure_ascii=False)


def test_t01_long_text_is_chunked_and_merged():
    text = "\n".join(f"第{i}段：会议决定推进第{i}号事项，负责人为经理{i}。" for i in range(400))   # ~12000 字
    stub = _StubLLM()

    r = Extractor(llm_client=stub).extract(text)

    assert len(stub.calls) >= 3, "超长文本必须分块，否则单次输出被 max_tokens 截断后静默归零"
    assert len(r.decisions) == len(stub.calls) and not r.extract_error
    assert all(len(c) <= Extractor.CHUNK_CHARS for c in Extractor(llm_client=stub)._chunks(text))


def test_t02_truncated_output_is_loud_not_empty():
    class _Truncated(_StubLLM):
        last_finish_reason = "length"

        def chat(self, messages, **kw):
            return '{"decisions": [{"title": "被截断的决策"'   # finish_reason=length 的典型形态

    r = Extractor(llm_client=_Truncated()).extract("会议决定推进X。")

    assert r.decisions == []
    assert "截断" in r.extract_error


def test_t03_file_source_reads_docx_and_gbk(tmp_path):
    import docx
    d = docx.Document()
    d.add_paragraph("会议决定Q4完成数据平台迁移，信息部牵头。")
    d.save(str(tmp_path / "t.docx"))
    (tmp_path / "g.txt").write_bytes("会议决定推进供应链改革，采购部牵头。".encode("gbk"))

    assert "数据平台迁移" in FileSource(tmp_path / "t.docx").fetch()[0].content
    assert "供应链改革" in FileSource(tmp_path / "g.txt").fetch()[0].content   # 不得乱码


def test_t04_cli_ingest_uses_file_source(tmp_path, monkeypatch):
    import docx
    from click.testing import CliRunner

    from moss.cli import main as cli_main
    from moss.engine import GovernanceEngine
    from moss.storage import Storage
    d = docx.Document()
    d.add_paragraph("会议决定Q4完成数据平台迁移，信息部牵头。")
    d.save(str(tmp_path / "t.docx"))
    eng = GovernanceEngine(Storage(str(tmp_path / "ws")))
    monkeypatch.setattr(cli_main, "get_engine", lambda: eng)
    monkeypatch.setattr(Extractor, "__init__", lambda self, llm_client=None: None)
    monkeypatch.setattr(Extractor, "extract", lambda self, content, existing_context="", skill=None: ParsedResult(decisions=[{"title": "数据平台迁移", "raw_statement": content[:20]}]))

    result = CliRunner().invoke(cli_main.main, ["ingest", "--file", str(tmp_path / "t.docx"), "--direct"])

    assert result.exit_code == 0, result.output
    assert "数据平台迁移" in result.output


def test_t05_socks_proxy_import_error_is_clear(monkeypatch):
    import httpx

    from moss.llm_client import LLMClient

    def _boom_import(*a, **k):
        raise ImportError("Using SOCKS proxy, but the 'socksio' package is not installed.")
    def _boom_scheme(*a, **k):
        raise ValueError("Unknown scheme for proxy URL URL('socks://127.0.0.1:1080')")
    for boom in (_boom_import, _boom_scheme):
        monkeypatch.setattr(httpx, "Client", boom)
        with pytest.raises(RuntimeError) as ei:
            LLMClient()
        assert "代理" in str(ei.value) and "socks" in str(ei.value).lower()


def test_t06_truncated_chunk_is_halved_and_retried():
    """输出尺寸无法先验知道：块被截断就对半再试，直到放得下。"""
    class _Density(_StubLLM):
        last_finish_reason = None

        def chat(self, messages, **kw):
            body = messages[-1]["content"]
            # 只看用户文本里「第N段」的数量：>8 条就截断（模拟高密度块撞 max_tokens）
            n = body.count("会议决定")
            self.calls.append(body)
            if n > 8:
                self.last_finish_reason = "length"
                return '{"decisions": [{"title": "截'
            self.last_finish_reason = "stop"
            return json.dumps({"decisions": [{"title": f"决策 {len(self.calls)}"}]})

    stub = _Density()
    text = "\n".join(f"第{i}段：会议决定推进第{i}号事项。" for i in range(30))   # 单块 ≤2000 字 → 30 条决策
    r = Extractor(llm_client=stub).extract(text)

    assert not r.extract_error
    assert len(r.decisions) >= 3 and len(stub.calls) >= 4          # 对半了至少两次


def test_t07_doctor_warns_on_proxy_and_open_dashboard(monkeypatch, tmp_path):
    from moss import doctor
    monkeypatch.setenv("MOSS_HOME", str(tmp_path))
    monkeypatch.setenv("all_proxy", "socks://127.0.0.1:1080")
    monkeypatch.setenv("APP_HOST", "0.0.0.0")
    monkeypatch.delenv("MOSS_API_TOKEN", raising=False)
    monkeypatch.setenv("MOSS_LLM_PROFILE", "ollama")
    monkeypatch.setenv("LLM_API_URL", "http://127.0.0.1:1/v1")

    details = [c.detail for c in doctor.run_checks() if c.name == "demo_hygiene"]

    assert any("代理" in d for d in details)
    assert any("MOSS_API_TOKEN" in d for d in details)
