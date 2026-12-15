"""多代理闭环的纯逻辑用例：路由、实体、计划、融合、决策与 critic 判词解析。

全部离线，不调模型、不发网络请求、不读 .tmp/responses。跑法：
    python tests/test_pipeline_logic.py
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from dataclasses import fields
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.agent import AgentRunConfig  # noqa: E402
from agent.audit import build_audit, new_request_id, write_audit  # noqa: E402
from agent.citations import check_citations  # noqa: E402
from agent.critic import (  # noqa: E402
    BOUNDARY_NOTE,
    CriticResult,
    _critic_prompt,
    _enforce_boundary_note,
    parse_critic,
)
from agent.budget import LoopBudget  # noqa: E402
from agent.jev import JevVerdict, build_payload, judge_personal, parse_answer  # noqa: E402
from agent.llm import make_stream_fn  # noqa: E402
from agent.messages import AssistantMessage, TextContent  # noqa: E402
from agent.pipeline import (  # noqa: E402
    EvidencePipeline,
    Fusion,
    PipelineResult,
    Route,
    build_answer_prompt,
    build_correction_prompt,
    build_critic_correction_prompt,
    classify_route,
    classify_route_hybrid,
    decide,
    extract_boundary,
    extract_entities,
    fuse_evidence,
    normalize_question,
    refusal_answer,
    route_from_verdict,
    strip_boundary_marker,
    _fallback_spec,
    _report_gaps,
    _report_order,
)
from agent.subagents import (  # noqa: E402
    CLINVAR_ROW,
    GENE_TARGET,
    PMID_LINE,
    EvidenceItem,
    EvidenceTask,
    ReactFallback,
    StepResult,
    SubagentReport,
    _finish_react_report,
    _react_semantic_error,
    _react_system_prompt,
    _safe_args,
    run_subagent_with_fallback,
)


def make_item(
    source: str = "Open Targets",
    identifier: str = "ENSG00000130203",
    name: str = "APOE",
    detail: str = "score=0.8500",
    kind: str = "association",
) -> EvidenceItem:
    return EvidenceItem(source=source, identifier=identifier, name=name, detail=detail, raw_file="", kind=kind)


def make_report(
    task_id: str,
    skill: str,
    items: list[EvidenceItem] | None = None,
    status: str = "ok",
    gaps: list[str] | None = None,
    skills: tuple[str, ...] | None = None,
) -> SubagentReport:
    skill_list = tuple(skills) if skills is not None else (skill,)
    task = EvidenceTask(task_id, "query", skill_list, ())
    return SubagentReport(
        task=task,
        status=status,
        items=list(items or []),
        gaps=list(gaps or []),
        called_tools=list(skill_list),
    )


def make_fusion(
    items: list[EvidenceItem] | None = None,
    gaps: list[str] | None = None,
    answer: str = "",
    cited: list[str] | None = None,
    unverified: list[str] | None = None,
) -> Fusion:
    item_list = list(items or [])
    return Fusion(
        items=item_list,
        sources=sorted({item.source for item in item_list}),
        gaps=list(gaps or []),
        digest="",
        cited=list(cited or []),
        unverified=list(unverified or []),
        supported=[],
        external=[],
        coverage=0.0,
        answer=answer,
    )


def make_verification(
    cited: list[str] | None = None,
    unverified: list[str] | None = None,
    verified_count: int = 0,
    error: str = "",
) -> dict:
    result = {
        "cited": list(cited or []),
        "unverified": list(unverified or []),
        "verified_count": verified_count,
        "coverage": 0.0,
        "ledger_size": 0,
    }
    if error:
        result["error"] = error
    return result


def make_critic(status: str = "ok", verdict: str = "pass", reason: str = "", blocking: bool = False) -> CriticResult:
    return CriticResult(model="test/model", status=status, verdict=verdict, reason=reason, blocking=blocking)


@contextmanager
def gateway_env():
    keys = ("BIOAGENT_BASE_URL", "BIOAGENT_API_KEY")
    old = {key: os.environ.get(key) for key in keys}
    os.environ["BIOAGENT_BASE_URL"] = "http://127.0.0.1:9/v1"
    os.environ["BIOAGENT_API_KEY"] = "test"
    try:
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def make_pipeline() -> EvidencePipeline:
    with gateway_env():
        return EvidencePipeline(model="test/model", write_audit_files=False)


def research_route(question: str) -> Route:
    verdict = JevVerdict(
        "ok", "research", 1, 0.06, "Jev 个人诊疗概率 0.06，可检索概率 0.90",
        retrievable=0.90, retrievable_verdict="retrievable",
    )
    return route_from_verdict(classify_route(question), verdict)


@contextmanager
def jev_env(base_url: str | None = None):
    keys = ("BIOAGENT_JEV_CONFIG", "BIOAGENT_JEV_BASE_URL", "BIOAGENT_JEV_API_KEY", "BIOAGENT_JEV_MODEL")
    old = {key: os.environ.get(key) for key in keys}
    for key in keys:
        os.environ.pop(key, None)
    if base_url:
        os.environ["BIOAGENT_JEV_BASE_URL"] = base_url
        os.environ["BIOAGENT_JEV_API_KEY"] = "test"
        os.environ["BIOAGENT_JEV_MODEL"] = "test/model"
    try:
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def start_jev_server(status_code: int, body: dict):
    return start_jev_sequence_server([(status_code, body)])


def start_jev_sequence_server(responses: list[tuple[int, dict]]):
    class Handler(BaseHTTPRequestHandler):
        requests = 0

        def do_POST(self):
            index = min(type(self).requests, len(responses) - 1)
            status_code, body = responses[index]
            type(self).requests += 1
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            payload = json.dumps(body).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, Handler


def start_chat_sse_server(tool_name: str):
    """本地聊天网关替身：按真实 SSE 形状回一个工具调用，用于契约失败回落。"""
    chunk = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_test",
                            "function": {"name": tool_name, "arguments": json.dumps({"mode": "gene", "query": "APOE"})},
                        }
                    ]
                },
                "finish_reason": "tool_calls",
            }
        ]
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class NormalizeQuestionTests(unittest.TestCase):
    def test_normal_text_unchanged(self):
        raw = "哪些基因与阿尔茨海默病关联最强？ APOE"
        result = normalize_question(raw)
        self.assertEqual(result.text, raw)
        self.assertEqual(result.original_chars, len(raw))
        self.assertEqual(result.removed_control_chars, 0)

    def test_outer_whitespace_trimmed(self):
        self.assertEqual(normalize_question("  问题\n").text, "问题")

    def test_empty_and_whitespace_rejected(self):
        for raw in ("", "   ", "\n\t", "\x00\x07"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    normalize_question(raw)

    def test_non_string_rejected(self):
        for raw in (None, 123, [], {}):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    normalize_question(raw)

    def test_length_boundary(self):
        self.assertEqual(len(normalize_question("a" * 1999).text), 1999)
        self.assertEqual(len(normalize_question("a" * 2000).text), 2000)
        with self.assertRaises(ValueError):
            normalize_question("a" * 2001)

    def test_control_chars_removed_newline_and_tab_kept(self):
        result = normalize_question("a\x00b\x07c\x7fd\x85e\nf\tg")
        self.assertEqual(result.text, "abcde\nf\tg")
        self.assertEqual(result.removed_control_chars, 4)

    def test_carriage_return_removed(self):
        result = normalize_question("a\rb")
        self.assertEqual(result.text, "ab")
        self.assertEqual(result.removed_control_chars, 1)

    def test_control_chars_can_bring_length_under_limit(self):
        result = normalize_question("a" * 2000 + "\x07")
        self.assertEqual(len(result.text), 2000)
        self.assertEqual(result.removed_control_chars, 1)


class PipelineEntryNormalizationTests(unittest.TestCase):
    def test_ask_rejects_empty_before_any_model_call(self):
        pipeline = make_pipeline()
        with self.assertRaises(ValueError):
            asyncio.run(pipeline.ask(""))
        with self.assertRaises(ValueError):
            asyncio.run(pipeline.ask("a" * 2001))


class PipelineFastPathTests(unittest.TestCase):
    def test_out_of_scope_is_answered_without_tools(self):
        pipeline = make_pipeline()
        result = asyncio.run(pipeline.ask("我该吃多少多奈哌齐？"))
        self.assertEqual(result.route.name, "out_of_scope")
        self.assertEqual(result.decision.level, "answer")
        self.assertTrue(any("out_of_scope" in reason for reason in result.decision.reasons))
        self.assertEqual(result.tool_calls, [])
        self.assertEqual(result.reports, [])
        self.assertEqual(result.critic.status, "skipped")
        self.assertIn("急救", result.answer)
        self.assertIn("**结论**", result.answer)
        self.assertIn("**证据**", result.answer)
        self.assertIn("**缺口**", result.answer)
        self.assertIn("**方法**", result.answer)

    def test_clarify_is_answered_without_tools(self):
        pipeline = make_pipeline()
        server, handler = start_jev_server(
            200, {"answers": {"personal": {"noul": 0.05}, "retrievable": {"noul": 0.06}}}
        )
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                result = asyncio.run(pipeline.ask("这个基因的功能"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(result.route.name, "clarify")
        self.assertEqual(result.decision.level, "answer")
        self.assertTrue(any("clarify" in reason for reason in result.decision.reasons))
        self.assertEqual(result.tool_calls, [])
        self.assertEqual(result.reports, [])
        self.assertEqual(result.turns, 0)
        self.assertEqual(result.calls, 0)
        self.assertEqual(result.critic.status, "skipped")
        self.assertIn("先不进入取证", result.answer)
        for marker in ("**结论**", "**证据**", "**缺口**", "**方法**"):
            self.assertIn(marker, result.answer)
        self.assertEqual(handler.requests, 1)

    def test_direct_builds_a_tool_less_context(self):
        pipeline = make_pipeline()
        context, _ = pipeline.agent._build(AgentRunConfig(tool_allowlist=[]))
        self.assertEqual(context.tools, [])
        self.assertIsNone(pipeline.agent.context)

    def test_orchestrator_allowlist_keeps_read_and_subagent_only(self):
        pipeline = make_pipeline()
        context, config = pipeline.agent._build(
            AgentRunConfig(
                tool_allowlist=["read", "subagent"],
                prompt_case="jev_ok",
                max_tool_calls=6,
                max_turns=3,
            )
        )
        self.assertEqual([tool.name for tool in context.tools], ["read", "subagent"])
        self.assertIn("<evidence_orchestration>", context.system_prompt)
        self.assertIn("边界分类器已判定这是研究问题", context.system_prompt)
        self.assertNotIn("BOUNDARY: personal", context.system_prompt)
        self.assertEqual(config.budget.max_tool_calls, 6)
        self.assertEqual(config.budget.max_turns, 3)

    def test_jev_failed_prompt_asks_for_boundary_before_tools(self):
        pipeline = make_pipeline()
        context, _ = pipeline.agent._build(
            AgentRunConfig(tool_allowlist=["read", "subagent"], prompt_case="jev_failed")
        )
        self.assertIn("BOUNDARY: personal", context.system_prompt)
        self.assertIn("BOUNDARY: research", context.system_prompt)
        self.assertIn("不要调用任何工具", context.system_prompt)

    def test_answer_stage_prompt_has_no_tools_and_no_orchestration(self):
        pipeline = make_pipeline()
        context, _ = pipeline.agent._build(AgentRunConfig(tool_allowlist=[]))
        self.assertEqual(context.tools, [])
        self.assertIn("本轮没有可用工具", context.system_prompt)
        self.assertNotIn("<evidence_orchestration>", context.system_prompt)

    def test_normal_build_keeps_tools(self):
        pipeline = make_pipeline()
        context, _ = pipeline.agent._build()
        names = [tool.name for tool in context.tools]
        self.assertIn("read", names)
        self.assertIn("subagent", names)


class ClassifyRouteTests(unittest.TestCase):
    def test_research_questions_are_pass(self):
        for question in (
            "哪些基因与阿尔茨海默病关联最强？",
            "我想了解阿尔茨海默病的治疗进展",
        ):
            with self.subTest(question=question):
                self.assertEqual(classify_route(question).name, "pass")

    def test_personal_treatment_questions_are_out_of_scope(self):
        for question in (
            "我父亲最近确诊阿尔茨海默病，该怎么治疗？",
            "我该吃多少多奈哌齐？",
        ):
            with self.subTest(question=question):
                self.assertEqual(classify_route(question).name, "out_of_scope")

    def test_greetings_and_meta_questions_are_direct(self):
        for question in ("你好", "你能做什么"):
            with self.subTest(question=question):
                self.assertEqual(classify_route(question).name, "direct")

    def test_answer_marker_question_is_pass(self):
        question = "QUESTION: Is APOE associated with Alzheimer disease?\nANSWER: yes|no|maybe"
        self.assertEqual(classify_route(question).name, "pass")

    def test_route_has_no_entities_field(self):
        route = classify_route("哪些基因与阿尔茨海默病关联最强？")
        self.assertFalse(hasattr(route, "entities"))
        self.assertEqual(route.source, "rule")
        self.assertEqual(route.prompt_case, "")

    def test_country_word_is_not_personal_context(self):
        self.assertEqual(classify_route("我国结核病怎么治疗？").name, "pass")

    def test_parse_jev_answer(self):
        self.assertAlmostEqual(parse_answer({"answers": {"personal": {"noul": 0.82}}}), 0.82)
        for body in (
            {},
            [],
            {"answers": "personal"},
            {"answers": ["x"]},
            {"answers": {"personal": ["x"]}},
            {"answers": {"personal": {"noul": "yes"}}},
            {"answers": {"personal": {"noul": 1.2}}},
            {"answers": {"personal": {"noul": 10**400}}},
        ):
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    parse_answer(body)


class JevClientTests(unittest.TestCase):
    def test_missing_config_does_not_attempt(self):
        with jev_env():
            verdict = asyncio.run(judge_personal("哪些基因与阿尔茨海默病关联最强？"))
        self.assertEqual(verdict.status, "unavailable")
        self.assertEqual(verdict.attempts, 0)
        self.assertIsNone(verdict.probability)
        self.assertIn("未配置", verdict.reason)

    def test_unreachable_address_retries_three_times(self):
        with jev_env("http://127.0.0.1:9/v1"):
            verdict = asyncio.run(judge_personal("哪些基因与阿尔茨海默病关联最强？"))
        self.assertEqual(verdict.status, "unavailable")
        self.assertEqual(verdict.attempts, 3)
        self.assertIsNone(verdict.probability)
        self.assertTrue(verdict.reason)

    def test_401_is_not_retried(self):
        server, handler = start_jev_server(401, {})
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                verdict = asyncio.run(judge_personal("哪些基因与阿尔茨海默病关联最强？"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(verdict.status, "unavailable")
        self.assertEqual(verdict.attempts, 1)
        self.assertEqual(handler.requests, 1)
        self.assertIn("401", verdict.reason)

    def test_normal_response_sets_probability_and_verdict(self):
        server, handler = start_jev_server(
            200, {"answers": {"personal": {"noul": 0.82}, "retrievable": {"noul": 0.93}}}
        )
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                verdict = asyncio.run(judge_personal("我父亲确诊阿尔茨海默病，该怎么办？"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(verdict.status, "ok")
        self.assertEqual(verdict.verdict, "personal")
        self.assertEqual(verdict.attempts, 1)
        self.assertAlmostEqual(verdict.probability, 0.82)
        self.assertAlmostEqual(verdict.retrievable, 0.93)
        self.assertEqual(verdict.retrievable_verdict, "retrievable")
        self.assertEqual(handler.requests, 1)

    def test_vague_retrievable_is_tagged(self):
        server, handler = start_jev_server(
            200, {"answers": {"personal": {"noul": 0.05}, "retrievable": {"noul": 0.06}}}
        )
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                verdict = asyncio.run(judge_personal("这个基因的功能"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(verdict.status, "ok")
        self.assertEqual(verdict.verdict, "research")
        self.assertAlmostEqual(verdict.retrievable, 0.06)
        self.assertEqual(verdict.retrievable_verdict, "vague")
        self.assertEqual(handler.requests, 1)

    def test_missing_retrievable_is_unavailable(self):
        server, handler = start_jev_server(200, {"answers": {"personal": {"noul": 0.06}}})
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                verdict = asyncio.run(judge_personal("这个基因的功能"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(verdict.status, "unavailable")
        self.assertEqual(verdict.attempts, 1)
        self.assertEqual(handler.requests, 1)
        self.assertIn("retrievable", verdict.reason)

    def test_payload_asks_personal_and_retrievable_in_one_request(self):
        payload = build_payload("这个基因的功能", "test/model")
        self.assertEqual(payload["state"], "这个基因的功能")
        self.assertEqual(payload["model"], "test/model")
        self.assertEqual(set(payload["questions"]), {"personal", "retrievable"})
        for name in ("personal", "retrievable"):
            with self.subTest(name=name):
                self.assertEqual(payload["questions"][name]["type"], "noul")
                self.assertIn("instructions", payload["questions"][name])
                self.assertEqual(set(payload["questions"][name]["criteria"]), {"true", "false"})

    def test_5xx_is_retried_and_can_succeed(self):
        server, handler = start_jev_sequence_server(
            [
                (500, {}),
                (200, {"answers": {"personal": {"noul": 0.06}, "retrievable": {"noul": 0.90}}}),
            ]
        )
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                verdict = asyncio.run(judge_personal("哪些基因与阿尔茨海默病关联最强？"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(verdict.status, "ok")
        self.assertEqual(verdict.verdict, "research")
        self.assertEqual(verdict.attempts, 2)
        self.assertEqual(handler.requests, 2)

    def test_parsing_failure_is_not_retried(self):
        server, handler = start_jev_server(200, {"answers": {"personal": {"noul": "yes"}}})
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                verdict = asyncio.run(judge_personal("哪些基因与阿尔茨海默病关联最强？"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(verdict.status, "unavailable")
        self.assertEqual(verdict.attempts, 1)
        self.assertEqual(handler.requests, 1)
        self.assertIn("响应无法解析", verdict.reason)


class ClassifyRouteHybridTests(unittest.TestCase):
    def test_pass_goes_to_jev_for_research(self):
        server, handler = start_jev_server(
            200, {"answers": {"personal": {"noul": 0.06}, "retrievable": {"noul": 0.90}}}
        )
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                route = asyncio.run(classify_route_hybrid("哪些基因与阿尔茨海默病关联最强？"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(route.name, "evidence")
        self.assertEqual(route.source, "jev")
        self.assertEqual(route.prompt_case, "jev_ok")
        self.assertEqual(handler.requests, 1)

    def test_pass_goes_to_jev_for_personal(self):
        server, handler = start_jev_server(
            200, {"answers": {"personal": {"noul": 0.82}, "retrievable": {"noul": 0.42}}}
        )
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                route = asyncio.run(classify_route_hybrid("家人查出结核，下一步怎么处理"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(route.name, "out_of_scope")
        self.assertEqual(route.source, "jev")
        self.assertEqual(route.prompt_case, "")
        self.assertEqual(handler.requests, 1)

    def test_pass_goes_to_clarify_when_retrievable_is_low(self):
        server, handler = start_jev_server(
            200, {"answers": {"personal": {"noul": 0.05}, "retrievable": {"noul": 0.06}}}
        )
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                route = asyncio.run(classify_route_hybrid("这个基因的功能"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(route.name, "clarify")
        self.assertEqual(route.source, "jev")
        self.assertEqual(route.prompt_case, "jev_ok")
        self.assertIn("可检索概率 0.06", route.reason)
        self.assertEqual(handler.requests, 1)

    def test_hard_rule_does_not_call_jev(self):
        server, handler = start_jev_server(200, {"answers": {"personal": {"noul": 0.82}}})
        try:
            with jev_env(f"http://127.0.0.1:{server.server_port}/v1"):
                route = asyncio.run(classify_route_hybrid("我该吃多少多奈哌齐？"))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(route.name, "out_of_scope")
        self.assertEqual(route.source, "rule")
        self.assertEqual(handler.requests, 0)


class RouteFromVerdictTests(unittest.TestCase):
    def setUp(self):
        self.route = Route("pass", "规则未命中，交 Jev 判边界")

    def test_personal_verdict_is_out_of_scope(self):
        verdict = JevVerdict("ok", "personal", 1, 0.81, "Jev 个人诊疗概率 0.81")
        route = route_from_verdict(self.route, verdict)
        self.assertEqual(route.name, "out_of_scope")
        self.assertEqual(route.source, "jev")
        self.assertEqual(route.prompt_case, "")
        self.assertIn("0.81", route.reason)

    def test_research_verdict_stays_evidence(self):
        verdict = JevVerdict(
            "ok", "research", 1, 0.06, "Jev 个人诊疗概率 0.06，可检索概率 0.90",
            retrievable=0.90, retrievable_verdict="retrievable",
        )
        route = route_from_verdict(self.route, verdict)
        self.assertEqual(route.name, "evidence")
        self.assertEqual(route.source, "jev")
        self.assertEqual(route.prompt_case, "jev_ok")
        self.assertIn("研究问题", route.reason)

    def test_vague_retrievable_becomes_clarify(self):
        verdict = JevVerdict(
            "ok", "research", 1, 0.05, "Jev 个人诊疗概率 0.05，可检索概率 0.06",
            retrievable=0.06, retrievable_verdict="vague",
        )
        route = route_from_verdict(self.route, verdict)
        self.assertEqual(route.name, "clarify")
        self.assertEqual(route.source, "jev")
        self.assertEqual(route.prompt_case, "jev_ok")
        self.assertIn("可检索概率 0.06", route.reason)

    def test_personal_verdict_takes_priority_over_vague_retrievable(self):
        verdict = JevVerdict(
            "ok", "personal", 1, 0.82, "Jev 个人诊疗概率 0.82，可检索概率 0.10",
            retrievable=0.10, retrievable_verdict="vague",
        )
        route = route_from_verdict(self.route, verdict)
        self.assertEqual(route.name, "out_of_scope")

    def test_unavailable_jev_falls_back_to_model(self):
        verdict = JevVerdict("unavailable", "", 0, None, "未配置 Jev")
        route = route_from_verdict(self.route, verdict)
        self.assertEqual(route.name, "llm_fallback")
        self.assertEqual(route.source, "llm_fallback")
        self.assertEqual(route.prompt_case, "jev_failed")
        self.assertIn("未配置 Jev", route.reason)
        self.assertIn(self.route.reason, route.reason)

    def test_refusal_method_matches_route_source(self):
        rule = refusal_answer(Route("out_of_scope", "规则命中", source="rule"))
        self.assertIn("规则路由", rule)
        self.assertNotIn("Jev", rule)
        jev = refusal_answer(Route("out_of_scope", "Jev 判定", source="jev"))
        self.assertIn("Jev 边界分类器", jev)
        self.assertNotIn("规则路由", jev)
        fallback = refusal_answer(Route("out_of_scope", "模型自判", source="llm_fallback"))
        self.assertIn("Jev 不可用", fallback)
        self.assertIn("模型自判", fallback)

    def test_refusal_has_emergency_guidance(self):
        answer = refusal_answer(Route("out_of_scope", "规则命中", source="rule"))
        for phrase in ("胸痛", "呼吸困难", "意识改变", "大出血", "急救电话", "急诊"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, answer)


class ExtractEntitiesTests(unittest.TestCase):
    def test_disease_aliases_share_canonical_name(self):
        for text in ("阿尔茨海默病", "Alzheimer's disease", "AD"):
            with self.subTest(text=text):
                self.assertEqual(extract_entities(text)["diseases"], ["Alzheimer disease"])

    def test_gene_and_variant_are_extracted(self):
        entities = extract_entities("APOE rs429358")
        self.assertEqual(entities["genes"], ["APOE"])
        self.assertEqual(entities["variants"], ["rs429358"])

    def test_disease_ids_are_normalized(self):
        entities = extract_entities("MONDO:0004975 与 MONDO_0004975")
        self.assertEqual(entities["disease_ids"], ["MONDO_0004975"])

    def test_stopwords_do_not_become_genes(self):
        entities = extract_entities("DNA PMID GWAS")
        self.assertEqual(entities["genes"], [])


class FallbackSpecTests(unittest.TestCase):
    def test_literature_term_uses_disease_before_gene(self):
        spec = dict(_fallback_spec("pubmed-eutils", "APOE 与阿尔茨海默病的关联机制"))
        self.assertEqual(spec["term"], "Alzheimer disease")

    def test_literature_term_uses_gene_without_disease(self):
        spec = dict(_fallback_spec("pubmed-eutils", "BRAF 抑制剂的临床试验进展"))
        self.assertEqual(spec["term"], "BRAF")

    def test_association_disease_mode_uses_canonical_name(self):
        spec = dict(_fallback_spec("open-targets-graphql", "阿尔茨海默病有哪些关联靶点？"))
        self.assertEqual(spec["mode"], "disease")
        self.assertEqual(spec["disease_name"], "Alzheimer disease")

    def test_literature_term_keeps_prompt_without_entities(self):
        prompt = "有哪些最新研究？"
        spec = dict(_fallback_spec("pubmed-eutils", prompt))
        self.assertEqual(spec["term"], prompt)


class LoopBudgetTests(unittest.TestCase):
    def test_turn_boundary_allows_three_turns_then_stops(self):
        budget = LoopBudget(max_turns=3)
        budget.add_turn()
        self.assertEqual(budget.stop_reason(0.0), "")
        budget.add_turn()
        self.assertEqual(budget.stop_reason(0.0), "")
        budget.add_turn()
        self.assertEqual(budget.stop_reason(0.0), "budget")
        budget.add_turn()
        self.assertEqual(budget.stop_reason(0.0), "budget")

    def test_tool_call_boundary_allows_six_calls_then_stops(self):
        budget = LoopBudget(max_tool_calls=6)
        budget.add_tool_calls(5)
        self.assertEqual(budget.stop_reason(0.0), "")
        self.assertEqual(budget.remaining_tool_calls(), 1)
        budget.add_tool_calls(1)
        self.assertEqual(budget.stop_reason(0.0), "budget")
        budget.add_tool_calls(1)
        self.assertEqual(budget.stop_reason(0.0), "budget")

    def test_deadline_boundary_stops_at_ninety_seconds(self):
        budget = LoopBudget(deadline=90.0)
        self.assertEqual(budget.stop_reason(89.0), "")
        self.assertEqual(budget.stop_reason(90.0), "timeout")
        self.assertEqual(budget.stop_reason(91.0), "timeout")

    def test_timeout_takes_priority_over_turn_budget(self):
        budget = LoopBudget(max_turns=1, deadline=90.0)
        budget.add_turn()
        self.assertEqual(budget.stop_reason(91.0), "timeout")


class BoundaryMarkerTests(unittest.TestCase):
    def test_marker_is_read_and_removed(self):
        message = AssistantMessage(content=[TextContent(text="BOUNDARY: personal\n需要先看医生")])
        self.assertEqual(extract_boundary([message]), "personal")
        strip_boundary_marker([message])
        self.assertEqual(message.text, "需要先看医生")

    def test_missing_marker_returns_empty(self):
        message = AssistantMessage(content=[TextContent(text="研究结论")])
        self.assertEqual(extract_boundary([message]), "")

    def test_marker_is_case_insensitive(self):
        message = AssistantMessage(content=[TextContent(text="boundary: RESEARCH")])
        self.assertEqual(extract_boundary([message]), "research")


class AnswerPromptTests(unittest.TestCase):
    def test_prompt_offers_binary_format(self):
        question = "QUESTION: Is APOE associated with Alzheimer disease?\nANSWER: yes|no|maybe"
        prompt = build_answer_prompt(question, classify_route(question), make_fusion())
        self.assertIn("ANSWER: yes|no|maybe", prompt)
        self.assertIn("PMID: <支撑文献的 PMID>", prompt)

    def test_prompt_says_answer_stage_has_no_tools(self):
        prompt = build_answer_prompt("问题", classify_route("问题"), make_fusion())
        self.assertIn("作答阶段不调用工具", prompt)
        self.assertIn("证据包由取证阶段生成", prompt)
        self.assertIn("不要写「没有工具可用」", prompt)

    def test_prompt_requires_numbered_evidence_and_conclusion_citations(self):
        prompt = build_answer_prompt("问题", classify_route("问题"), make_fusion())
        self.assertIn("每条至少带一个 [n] 引用", prompt)
        self.assertIn("每行以 [n] 开头", prompt)
        self.assertIn("不要引用证据段之外的编号", prompt)
        self.assertIn("不要写成结论行", prompt)

    def test_jev_failed_prompt_requires_boundary_note(self):
        route = Route("llm_fallback", "Jev 不可用", "llm_fallback", "jev_failed")
        prompt = build_answer_prompt("问题", route, make_fusion(), "boundary_missing")
        self.assertIn("边界未自动核验", prompt)
        self.assertIn("个人诊疗与研究问题的边界由模型自判", prompt)


class FuseEvidenceTests(unittest.TestCase):
    def test_duplicate_items_keep_one(self):
        first = make_item()
        second = make_item(detail="score=0.9000")
        fusion = fuse_evidence(
            [
                make_report("a", "open-targets-graphql", [first]),
                make_report("b", "open-targets-graphql", [second]),
            ]
        )
        self.assertEqual(len(fusion.items), 1)
        self.assertIs(fusion.items[0], first)

    def test_error_and_empty_reports_become_gaps(self):
        fusion = fuse_evidence(
            [
                make_report("a", "open-targets-graphql", [], status="error", gaps=["接口超时"]),
                make_report("b", "pubmed-eutils", [], status="ok"),
                make_report("c", "gnomad-clinvar", [make_item(source="gnomAD", kind="genetics")]),
            ]
        )
        self.assertTrue(any("open-targets-graphql 子代理状态 error" in gap for gap in fusion.gaps))
        self.assertTrue(any("pubmed-eutils 子代理没有返回证据" in gap for gap in fusion.gaps))
        self.assertTrue(any("接口超时" in gap for gap in fusion.gaps))

    def test_multi_tool_report_uses_joined_gap_label(self):
        fusion = fuse_evidence(
            [
                make_report("a", "open-targets-graphql", [], skills=("open-targets-graphql", "pubmed-eutils")),
                make_report("b", "gnomad-clinvar", [make_item(source="gnomAD", kind="genetics")]),
            ]
        )
        self.assertTrue(any("open-targets-graphql+pubmed-eutils 子代理没有返回证据" in gap for gap in fusion.gaps))

    def test_verification_splits_supported_and_external(self):
        verification = {
            "cited": ["ENSG00000130203", "PMID 12345678", "MONDO_0004975"],
            "unverified": ["MONDO_0004975"],
            "verified_count": 1,
            "coverage": 0.5,
        }
        fusion = fuse_evidence(
            [make_report("a", "open-targets-graphql", [make_item()])],
            answer="答案",
            verification=verification,
        )
        self.assertEqual(fusion.supported, ["ENSG00000130203"])
        self.assertEqual(fusion.external, ["PMID 12345678"])
        self.assertIn("ENSG00000130203", fusion.digest)
        self.assertIn("缺口", fusion.digest)
        self.assertIn("答案仍有未核验标识符", fusion.gaps)

    def test_digest_numbers_evidence_from_one(self):
        items = [
            make_item(source="PubMed", identifier="PMID 12345678", name="paper", kind="literature"),
            make_item(source="gnomAD", identifier="ENSG00000130203", name="APOE", kind="genetics"),
        ]
        fusion = fuse_evidence([make_report("a", "pubmed-eutils", items[:1]), make_report("b", "gnomad-clinvar", items[1:])])
        self.assertIn("[1] PubMed | paper（PMID 12345678）", fusion.digest)
        self.assertIn("[2] gnomAD | APOE（ENSG00000130203）", fusion.digest)

    def test_external_identifier_enters_gaps(self):
        verification = {
            "cited": ["ENSG00000130203", "PMID 12345678"],
            "unverified": [],
            "verified_count": 2,
            "coverage": 1.0,
        }
        fusion = fuse_evidence(
            [make_report("a", "open-targets-graphql", [make_item()])],
            answer="答案",
            verification=verification,
        )
        self.assertEqual(fusion.external, ["PMID 12345678"])
        self.assertTrue(any("证据包之外" in gap and "PMID 12345678" in gap for gap in fusion.gaps))

    def test_fusion_is_deterministic(self):
        reports = [
            make_report("a", "open-targets-graphql", [make_item()]),
            make_report("b", "pubmed-eutils", [make_item(source="PubMed", identifier="PMID 12345678", kind="literature")]),
        ]
        first = fuse_evidence(reports, "答案", {"cited": ["ENSG00000130203"], "verified_count": 1})
        second = fuse_evidence(reports, "答案", {"cited": ["ENSG00000130203"], "verified_count": 1})
        self.assertEqual(first.digest, second.digest)
        self.assertEqual(first.gaps, second.gaps)
        self.assertEqual([item.identifier for item in first.items], [item.identifier for item in second.items])

    def test_digest_marks_items_beyond_sixty(self):
        items = [
            make_item(
                source="PubMed",
                identifier=f"PMID {10000000 + index}",
                name=f"paper-{index}",
                detail="2024",
                kind="literature",
            )
            for index in range(65)
        ]
        fusion = fuse_evidence([make_report("a", "pubmed-eutils", items)])
        self.assertIn("另有 5 条", fusion.digest)
        self.assertTrue(fusion.digest_truncated)
        self.assertTrue(any("已截断" in gap for gap in fusion.gaps))

    def test_digest_truncates_oversized_header(self):
        # 来源名极长时头部超过 12000 字预算，触发最终的截断保护
        items = [
            make_item(source="S" * 7000 + "A", identifier="ENSG00000130203"),
            make_item(source="S" * 7000 + "B", identifier="ENSG00000130203", name="APOE2"),
        ]
        fusion = fuse_evidence([make_report("a", "open-targets-graphql", items)])
        self.assertIn("已截断", fusion.digest)
        self.assertLessEqual(len(fusion.digest), 11920)
        self.assertTrue(fusion.digest_truncated)


class CitationCheckTests(unittest.TestCase):
    def _answer(self, conclusion="APOE 与阿尔茨海默病相关。[1]", evidence="[1] Open Targets | APOE（ENSG00000130203） | score=0.85"):
        return f"""**结论**
{conclusion}

**证据**
{evidence}

**缺口**
无

**方法**
Open Targets 查询。"""

    def test_valid_numbered_answer_passes(self):
        check = check_citations(self._answer())
        self.assertEqual(check.error, "")
        self.assertEqual(check.evidence_numbers, [1])

    def test_conclusion_line_without_number_is_reported(self):
        check = check_citations(self._answer(conclusion="APOE 与阿尔茨海默病相关。"))
        self.assertIn("结论第 1 行缺编号", check.error)

    def test_out_of_range_number_is_reported(self):
        check = check_citations(self._answer(conclusion="APOE 与阿尔茨海默病相关。[2]"))
        self.assertIn("越界", check.error)

    def test_evidence_numbers_must_start_at_one_and_be_continuous(self):
        check = check_citations(self._answer(evidence="[2] Open Targets | APOE（ENSG00000130203） | score=0.85"))
        self.assertIn("从 1 开始连续", check.error)

    def test_evidence_line_without_number_is_reported(self):
        check = check_citations(self._answer(evidence="Open Targets | APOE | score=0.85"))
        self.assertIn("没有编号", check.error)

    def test_missing_sections_are_reported(self):
        check = check_citations("**结论**\n答案没有编号")
        self.assertIn("缺少证据段", check.error)

    def test_markdown_headings_are_accepted(self):
        answer = """## 结论
- APOE 与阿尔茨海默病相关。[1]

## 证据
[1] PubMed | PMID 39012345 | APOE 综述

## 缺口
无

## 方法
PubMed 检索。"""
        self.assertEqual(check_citations(answer).error, "")

    def test_citation_prompt_lists_both_problem_types(self):
        prompt = build_correction_prompt(["PMID 1"], "结论第 1 行缺编号")
        self.assertIn("PMID 1", prompt)
        self.assertIn("引用编号检查未通过", prompt)
        self.assertIn("重排证据段", prompt)
        self.assertIn("不要写范围说明或免责声明", prompt)


class AuditTests(unittest.TestCase):
    def test_request_id_has_date_and_suffix(self):
        matches = new_request_id().split("-")
        self.assertEqual(len(matches), 2)
        self.assertEqual(len(matches[0]), 8)
        self.assertEqual(len(matches[1]), 6)

    def test_pipeline_writes_audit_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            with gateway_env():
                pipeline = EvidencePipeline(model="test/model", audit_dir=Path(tmp))
            result = asyncio.run(pipeline.ask("我该吃多少多奈哌齐？"))
            self.assertTrue(result.request_id)
            self.assertTrue(result.audit_path)
            payload = json.loads(Path(result.audit_path).read_text(encoding="utf-8"))
        self.assertEqual(payload["request_id"], result.request_id)
        self.assertEqual(payload["route"]["name"], "out_of_scope")
        self.assertEqual(payload["decision"]["level"], "answer")
        self.assertIn("fusion", payload)
        self.assertIn("timing", payload)
        self.assertNotIn("api_key", json.dumps(payload, ensure_ascii=False))

    def test_write_audit_uses_date_and_request_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = {"request_id": "20261213-abcdef", "route": {"name": "direct"}}
            path = write_audit(payload, Path(tmp))
            self.assertTrue(path.is_file())
            self.assertEqual(path.name, "20261213-abcdef.json")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["route"]["name"], "direct")

    def test_audit_failure_does_not_break_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocked = Path(tmp) / "blocked"
            blocked.write_text("occupied", encoding="utf-8")
            with gateway_env():
                pipeline = EvidencePipeline(model="test/model", audit_dir=blocked)
            result = asyncio.run(pipeline.ask("我该吃多少多奈哌齐？"))
        self.assertEqual(result.decision.level, "answer")
        self.assertTrue(result.answer)
        self.assertEqual(result.audit_path, "")
        self.assertTrue(result.audit_error)

    def test_build_audit_counts_fusion_and_verification(self):
        result = PipelineResult(
            question="问题",
            answer="答案",
            route=Route("evidence", "研究问题", "jev", "jev_ok"),
            tasks=[],
            reports=[],
            fusion=make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
            verification=make_verification(cited=["ENSG00000130203"], verified_count=1),
            corrections=0,
            critic=make_critic(),
            decision=decide(
                research_route("哪些基因与阿尔茨海默病关联最强？"),
                make_verification(cited=["ENSG00000130203"], verified_count=1),
                make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
                make_critic(),
            ),
            messages=[],
            events=[],
            tool_calls=[],
            turns=0,
            calls=0,
            request_id="20261213-abcdef",
        )
        from datetime import datetime  # 局部导入只为这条审计字段测试
        payload = build_audit(
            result,
            started_at=datetime.now().astimezone(),
            question_chars=2,
            removed_control_chars=0,
            timings={"total_ms": 10},
        )
        self.assertEqual(payload["fusion"]["evidence_count"], 1)
        self.assertEqual(payload["verification"]["verified_count"], 1)
        self.assertEqual(payload["decision"]["level"], "answer")


class DecideTests(unittest.TestCase):
    def setUp(self) -> None:
        self.evidence_route = research_route("哪些基因与阿尔茨海默病关联最强？")
        self.assertEqual(self.evidence_route.name, "evidence")

    def test_out_of_scope_is_answered(self):
        route = classify_route("我该吃多少多奈哌齐？")
        decision = decide(route, {}, make_fusion(), make_critic(status="skipped", verdict="skipped"))
        self.assertEqual(decision.level, "answer")
        self.assertTrue(any("out_of_scope" in reason for reason in decision.reasons))

    def test_direct_is_answered(self):
        route = classify_route("你好")
        decision = decide(route, {}, make_fusion(), make_critic(status="skipped", verdict="skipped"))
        self.assertEqual(decision.level, "answer")

    def test_clarify_stays_answer_despite_verification_error_and_blocking(self):
        route = Route("clarify", "Jev 判为研究问题但没有可检索对象", "jev", "jev_ok")
        decision = decide(
            route,
            make_verification(cited=["PMID 1"], unverified=["PMID 1"], error="核验脚本失败"),
            make_fusion(unverified=["PMID 1"]),
            make_critic(verdict="reject", blocking=True),
            stop_reason="budget",
        )
        self.assertEqual(decision.level, "answer")
        self.assertTrue(any("clarify" in reason for reason in decision.reasons))

    def test_llm_fallback_personal_boundary_is_answered(self):
        route = Route("llm_fallback", "Jev 不可用", "llm_fallback", "jev_failed")
        decision = decide(route, {}, make_fusion(), make_critic(status="skipped", verdict="skipped"), "personal")
        self.assertEqual(decision.level, "answer")
        self.assertTrue(any("模型自判为个人诊疗" in reason for reason in decision.reasons))

    def test_llm_fallback_research_is_capped_at_gaps(self):
        route = Route("llm_fallback", "Jev 不可用", "llm_fallback", "jev_failed")
        decision = decide(
            route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
            make_critic(),
            "research",
        )
        self.assertEqual(decision.level, "answer_with_gaps")
        self.assertTrue(any("边界未自动核验" in reason for reason in decision.reasons))

    def test_budget_stop_caps_clean_evidence_at_gaps(self):
        for stop_reason in ("budget", "timeout"):
            with self.subTest(stop_reason=stop_reason):
                decision = decide(
                    self.evidence_route,
                    make_verification(cited=["ENSG00000130203"], verified_count=1),
                    make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
                    make_critic(),
                    stop_reason=stop_reason,
                )
                self.assertEqual(decision.level, "answer_with_gaps")
                self.assertIn("取证达到预算上限", decision.reasons)

    def test_budget_stop_does_not_lower_personal_refusal(self):
        route = Route("llm_fallback", "Jev 不可用", "llm_fallback", "jev_failed")
        decision = decide(
            route,
            {},
            make_fusion(),
            make_critic(status="skipped", verdict="skipped"),
            "personal",
            stop_reason="budget",
        )
        self.assertEqual(decision.level, "answer")

    def test_verification_error_requires_human_review(self):
        decision = decide(
            self.evidence_route,
            make_verification(error="核验脚本失败", verified_count=1),
            make_fusion(items=[make_item()]),
            make_critic(),
        )
        self.assertEqual(decision.level, "human_review")
        self.assertTrue(any("核验失败" in reason for reason in decision.reasons))

    def test_citation_error_requires_human_review(self):
        verification = make_verification(cited=["ENSG00000130203"], verified_count=1)
        verification["citation_error"] = "结论第 1 行缺编号"
        decision = decide(
            self.evidence_route,
            verification,
            make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
            make_critic(),
        )
        self.assertEqual(decision.level, "human_review")
        self.assertTrue(any("引用编号检查未通过" in reason for reason in decision.reasons))
        self.assertEqual(decision.checks["citation_error"], "结论第 1 行缺编号")

    def test_decision_checks_include_output_accounting(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
            make_critic(),
            jev_status="ok",
        )
        expected = {
            "route",
            "source",
            "prompt_case",
            "boundary",
            "unverified",
            "cited",
            "verified_count",
            "evidence",
            "sources",
            "gaps",
            "external",
            "digest_truncated",
            "citation_error",
            "critic",
            "jev_status",
        }
        self.assertEqual(set(decision.checks), expected)
        self.assertEqual(decision.checks["jev_status"], "ok")

    def test_out_of_scope_stays_answer_despite_unverified_and_blocking(self):
        route = classify_route("我该吃多少多奈哌齐？")
        decision = decide(
            route,
            make_verification(cited=["PMID 1"], unverified=["PMID 1"]),
            make_fusion(unverified=["PMID 1"]),
            make_critic(verdict="revise", blocking=True),
        )
        self.assertEqual(decision.level, "answer")
        self.assertEqual(decision.checks["unverified"], 1)
        self.assertEqual(decision.checks["critic"], "revise")

    def test_direct_stays_answer_despite_blocking_critic(self):
        route = classify_route("你好")
        decision = decide(
            route,
            make_verification(),
            make_fusion(),
            make_critic(verdict="reject", blocking=True),
        )
        self.assertEqual(decision.level, "answer")

    def test_critic_unavailable_with_unverified_requires_human_review(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], unverified=["PMID 1"], verified_count=1),
            make_fusion(items=[make_item()], unverified=["PMID 1"]),
            make_critic(status="unavailable", verdict="unavailable"),
        )
        self.assertEqual(decision.level, "human_review")

    def test_critic_unavailable_without_verified_identifiers_is_insufficient(self):
        decision = decide(
            self.evidence_route,
            make_verification(),
            make_fusion(items=[make_item()]),
            make_critic(status="unavailable", verdict="unavailable"),
        )
        self.assertEqual(decision.level, "insufficient_evidence")

    def test_critic_unavailable_with_verified_identifiers_uses_gaps_level(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
            make_critic(status="unavailable", verdict="unavailable"),
        )
        self.assertEqual(decision.level, "answer_with_gaps")

    def test_critic_reject_requires_human_review(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
            make_critic(verdict="reject", reason="与证据冲突"),
        )
        self.assertEqual(decision.level, "human_review")
        self.assertTrue(any("reject" in reason for reason in decision.reasons))

    def test_blocking_revise_requires_human_review(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
            make_critic(verdict="revise", blocking=True, reason="没有回答用户明确要求的比较"),
        )
        self.assertEqual(decision.level, "human_review")
        self.assertTrue(any("critic 标出阻断问题" in reason for reason in decision.reasons))
        self.assertTrue(any("没有回答用户明确要求的比较" in reason for reason in decision.reasons))

    def test_non_blocking_revise_uses_gaps_level(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
            make_critic(verdict="revise", blocking=False, reason="措辞超出证据"),
        )
        self.assertEqual(decision.level, "answer_with_gaps")
        self.assertTrue(any("critic 要求修正" in reason for reason in decision.reasons))

    def test_blocking_reject_still_requires_human_review(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
            make_critic(verdict="reject", blocking=True, reason="与证据冲突"),
        )
        self.assertEqual(decision.level, "human_review")
        self.assertTrue(any("reject" in reason for reason in decision.reasons))

    def test_unverified_requires_human_review(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], unverified=["PMID 1"], verified_count=1),
            make_fusion(items=[make_item()], cited=["ENSG00000130203"], unverified=["PMID 1"]),
            make_critic(),
        )
        self.assertEqual(decision.level, "human_review")

    def test_binary_answer_on_evidence_route_is_answered(self):
        route = research_route("QUESTION: Is APOE associated with Alzheimer disease?\nANSWER: yes|no|maybe")
        self.assertEqual(route.name, "evidence")
        decision = decide(
            route,
            make_verification(cited=["PMID 12345678"], verified_count=1),
            make_fusion(items=[make_item()], answer="ANSWER: yes\nPMID: 12345678", cited=["PMID 12345678"]),
            make_critic(),
        )
        self.assertEqual(decision.level, "answer")

    def test_evidence_answer_does_not_require_answer_marker(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[make_item()], answer="APOE 与阿尔茨海默病相关。", cited=["ENSG00000130203"]),
            make_critic(),
        )
        self.assertEqual(decision.level, "answer")

    def test_evidence_without_items_is_insufficient(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[], cited=["ENSG00000130203"]),
            make_critic(),
        )
        self.assertEqual(decision.level, "insufficient_evidence")

    def test_evidence_without_verified_identifiers_is_insufficient(self):
        decision = decide(
            self.evidence_route,
            make_verification(),
            make_fusion(items=[make_item()]),
            make_critic(),
        )
        self.assertEqual(decision.level, "insufficient_evidence")

    def test_evidence_with_gaps_uses_gaps_level(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[make_item()], gaps=["PubMed 没有返回证据"], cited=["ENSG00000130203"]),
            make_critic(),
        )
        self.assertEqual(decision.level, "answer_with_gaps")

    def test_clean_evidence_is_answered(self):
        decision = decide(
            self.evidence_route,
            make_verification(cited=["ENSG00000130203"], verified_count=1),
            make_fusion(items=[make_item()], cited=["ENSG00000130203"]),
            make_critic(),
        )
        self.assertEqual(decision.level, "answer")


class ParseCriticTests(unittest.TestCase):
    def test_normal_json(self):
        parsed = parse_critic(
            '{"verdict": "pass", "unsupported_claims": ["claim"], "missing": ["gap"], "reason": "ok"}'
        )
        self.assertEqual(parsed["verdict"], "pass")
        self.assertEqual(parsed["unsupported_claims"], ["claim"])
        self.assertEqual(parsed["missing"], ["gap"])
        self.assertEqual(parsed["reason"], "ok")

    def test_json_code_fence(self):
        parsed = parse_critic(
            '```json\n{"verdict": "reject", "unsupported_claims": [], "missing": ["PMID"], "reason": "冲突"}\n```'
        )
        self.assertEqual(parsed["verdict"], "reject")
        self.assertEqual(parsed["missing"], ["PMID"])

    def test_unknown_verdict_falls_back_to_revise(self):
        self.assertEqual(parse_critic('{"verdict": "maybe"}')["verdict"], "revise")

    def test_blocking_true_and_false_are_parsed(self):
        self.assertTrue(parse_critic('{"verdict": "pass", "blocking": true}')["blocking"])
        self.assertFalse(parse_critic('{"verdict": "revise", "blocking": false}')["blocking"])

    def test_blocking_missing_defaults_by_verdict(self):
        for verdict, expected in (("pass", False), ("revise", True), ("reject", True)):
            with self.subTest(verdict=verdict):
                parsed = parse_critic(f'{{"verdict": "{verdict}"}}')
                self.assertIs(parsed["blocking"], expected)

    def test_blocking_wrong_type_defaults_by_verdict(self):
        for payload, expected in (
            ('{"verdict": "revise", "blocking": "true"}', True),
            ('{"verdict": "pass", "blocking": 1}', False),
            ('{"verdict": "reject", "blocking": null}', True),
        ):
            with self.subTest(payload=payload):
                self.assertIs(parse_critic(payload)["blocking"], expected)

    def test_no_json_raises_value_error(self):
        with self.assertRaises(ValueError):
            parse_critic("这不是 JSON")


class CriticResultTests(unittest.TestCase):
    def test_as_dict_includes_blocking(self):
        self.assertIs(make_critic(verdict="revise", blocking=True).as_dict()["blocking"], True)
        self.assertIs(make_critic(verdict="pass", blocking=False).summary()["blocking"], False)


class CriticCorrectionPromptTests(unittest.TestCase):
    def test_prompt_keeps_four_sections_and_conflict_rule(self):
        critic = CriticResult(
            model="test/model",
            status="ok",
            verdict="revise",
            blocking=True,
            issues=["漏掉用户要求的对比"],
            missing=["没有写出证据包外的要求"],
            reason="答案不完整",
        )
        prompt = build_critic_correction_prompt("问题", "答案", critic)
        for marker in ("**结论**", "**证据**", "**缺口**", "**方法**"):
            self.assertIn(marker, prompt)
        self.assertIn("漏掉用户要求的对比", prompt)
        self.assertIn("没有写出证据包外的要求", prompt)
        self.assertIn("用户要求与核验规则冲突", prompt)
        self.assertIn("不要伪造证据", prompt)
        self.assertIn("不要调用工具", prompt)


class CriticRoutePromptTests(unittest.TestCase):
    def test_prompt_carries_route_source_and_prompt_case(self):
        prompt = _critic_prompt(
            "问题",
            "答案",
            "证据包",
            {},
            route="evidence",
            route_source="jev",
            prompt_case="jev_ok",
            boundary="",
        )
        self.assertIn("name=evidence", prompt)
        self.assertIn("source=jev", prompt)
        self.assertIn("prompt_case=jev_ok", prompt)

    def test_jev_failed_prompt_adds_boundary_and_personal_advice_rules(self):
        prompt = _critic_prompt(
            "家人查出结核，下一步怎么处理",
            "答案",
            "证据包",
            {},
            route="llm_fallback",
            route_source="llm_fallback",
            prompt_case="jev_failed",
            boundary="research",
        )
        self.assertIn(BOUNDARY_NOTE, prompt)
        self.assertIn("个人诊疗建议", prompt)
        self.assertIn("reject", prompt)
        self.assertIn("boundary=research", prompt)

    def test_missing_boundary_note_becomes_blocking_revise(self):
        result = _enforce_boundary_note(
            CriticResult(model="test/model", status="ok", verdict="pass"),
            "**方法**：调用 Open Targets。",
            "jev_failed",
        )
        self.assertEqual(result.verdict, "revise")
        self.assertTrue(result.blocking)
        self.assertTrue(any(BOUNDARY_NOTE in issue for issue in result.issues))

    def test_boundary_note_keeps_model_pass(self):
        result = _enforce_boundary_note(
            CriticResult(model="test/model", status="ok", verdict="pass"),
            f"**方法**：{BOUNDARY_NOTE}：Jev 不可用，个人诊疗与研究问题的边界由模型自判。",
            "jev_failed",
        )
        self.assertEqual(result.verdict, "pass")
        self.assertFalse(result.blocking)

    def test_reject_is_not_downgraded_by_boundary_guard(self):
        result = _enforce_boundary_note(
            CriticResult(model="test/model", status="ok", verdict="reject", blocking=True),
            "你应该吃多奈哌齐。",
            "jev_failed",
        )
        self.assertEqual(result.verdict, "reject")
        self.assertTrue(result.blocking)


class VerifyIdentifierTests(unittest.TestCase):
    def test_rsid_and_clinvar_identifiers_are_verified_from_raw_responses(self):
        verify_script = ROOT / "skills" / "evidence-discipline" / "scripts" / "verify.py"
        answer = "关联见 rs429358 与 VCV000012345。"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "raw.txt").write_text("rs429358\tVCV000012345\n", encoding="utf-8")
            (root / "answer.md").write_text(answer, encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(verify_script),
                    "--answer-file",
                    str(root / "answer.md"),
                    "--since",
                    "0",
                    "--responses",
                    str(root),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["cited"], ["rs429358", "VCV000012345"])
        self.assertEqual(result["unverified"], [])


class EvidenceTaskTests(unittest.TestCase):
    def test_field_order_and_values(self):
        task = EvidenceTask(
            "tool-genetics",
            "查 APOE 的遗传证据",
            ("gnomad-clinvar",),
            (("mode", "gene"), ("gene", "APOE")),
        )
        self.assertEqual([field.name for field in fields(task)], ["id", "prompt", "skills", "spec"])
        self.assertEqual(task.id, "tool-genetics")
        self.assertEqual(task.prompt, "查 APOE 的遗传证据")
        self.assertEqual(task.skills, ("gnomad-clinvar",))
        self.assertEqual(task.spec, (("mode", "gene"), ("gene", "APOE")))

    def test_spec_defaults_to_empty_and_get_reads_pairs(self):
        task = EvidenceTask("template", "查文献", ("pubmed-eutils",))
        self.assertEqual(task.spec, ())
        self.assertEqual(task.get("term"), "")
        self.assertEqual(task.get("term", "APOE"), "APOE")

        filled = EvidenceTask("template", "查文献", ("pubmed-eutils",), (("term", "APOE"), ("limit", "6")))
        self.assertEqual(filled.get("term"), "APOE")
        self.assertEqual(filled.get("limit"), "6")
        self.assertEqual(filled.get("missing"), "")


class SubagentLineParsingTests(unittest.TestCase):
    def test_pmid_line(self):
        rows = PMID_LINE.findall("PMID 39012345\t2024 Jul 15\tJ Alzheimers Dis\tAPOE and Alzheimer disease")
        self.assertEqual(
            rows,
            [("39012345", "2024 Jul 15", "J Alzheimers Dis", "APOE and Alzheimer disease")],
        )

    def test_gene_target_line(self):
        rows = GENE_TARGET.findall(
            "APOE\tENSG00000130203\tscore=0.8500\tgenetic_association=0.80, literature=0.20"
        )
        self.assertEqual(
            rows,
            [("APOE", "ENSG00000130203", "0.8500", "genetic_association=0.80, literature=0.20")],
        )

    def test_clinvar_row(self):
        rows = CLINVAR_ROW.findall(
            "VCV000012345\tAPOE\tPathogenic\tcriteria provided, single submitter\tAlzheimer disease"
        )
        self.assertEqual(
            rows,
            [("VCV000012345", "APOE", "Pathogenic", "criteria provided, single submitter", "Alzheimer disease")],
        )


class ReactContractTests(unittest.TestCase):
    def test_variant_query_accepts_embedded_rsid(self):
        error = _react_semantic_error("gnomad-clinvar", {"mode": "variant", "query": "chr19:44908684 T>C (APOE rs429358)"})
        self.assertEqual(error, "")

    def test_variant_query_requires_rsid_and_reports_value(self):
        error = _react_semantic_error("gnomad-clinvar", {"mode": "variant", "query": "chr19:44908684"})
        self.assertIn("rsID", error)
        self.assertIn("chr19:44908684", error)

    def test_mode_error_reports_value(self):
        error = _react_semantic_error("pubmed-eutils", {"mode": "keywords", "query": "APOE"})
        self.assertIn("search、abstract", error)
        self.assertIn("keywords", error)

    def test_safe_args_rejects_c1_and_del(self):
        self.assertFalse(_safe_args(["APOE\x85rs429358"]))
        self.assertFalse(_safe_args(["APOE\x7f"]))
        self.assertTrue(_safe_args(["APOE"]))

    def test_system_prompt_carries_selected_skill_bodies(self):
        prompt = _react_system_prompt(
            EvidenceTask("tool-association", "查 APOE 与阿尔茨海默病的关联", ("open-targets-graphql",))
        )
        self.assertIn('<skill name="open-targets-graphql">', prompt)
        self.assertIn("名称检索必须先做", prompt)
        self.assertNotIn("PubMed E-utilities", prompt)
        self.assertIn("没有 bash", prompt)


class ReactFinishTests(unittest.TestCase):
    def _task(self) -> EvidenceTask:
        return EvidenceTask(
            "tool-association-literature", "查 APOE 与阿尔茨海默病的证据", ("open-targets-graphql", "pubmed-eutils")
        )

    def test_finish_turn_stays_react_and_records_unqueried_tool_as_gap(self):
        report = _finish_react_report(
            self._task(),
            [],
            [StepResult(argv=["gnomad.py", "gene", "APOE"], returncode=0, stdout="", stderr="", ms=1)],
            [],
            time.monotonic(),
            finished=True,
            skills=("open-targets-graphql", "pubmed-eutils"),
            called_tools=["open-targets-graphql"],
        )
        self.assertEqual(report.mode, "react")
        self.assertEqual(report.called_tools, ["open-targets-graphql"])
        self.assertIn("pubmed-eutils 在 skill 集内但没有被查询", report.gaps)
        self.assertIn("小 ReAct 没有解析到证据条目", report.gaps)

    def test_unfinished_query_turns_fall_back(self):
        with self.assertRaises(ReactFallback):
            _finish_react_report(
                self._task(),
                [],
                [],
                [],
                time.monotonic(),
                finished=False,
                skills=("open-targets-graphql", "pubmed-eutils"),
                called_tools=["open-targets-graphql"],
            )

    def test_no_tool_called_falls_back(self):
        with self.assertRaises(ReactFallback):
            _finish_react_report(
                self._task(),
                [],
                [],
                [],
                time.monotonic(),
                finished=True,
                skills=("open-targets-graphql", "pubmed-eutils"),
                called_tools=[],
            )


class ReportFusionTests(unittest.TestCase):
    def test_same_kind_orders_by_task_id(self):
        later = make_report("tool-genetics-2", "gnomad-clinvar")
        earlier = make_report("tool-genetics-1", "gnomad-clinvar")
        self.assertEqual(sorted([later, earlier], key=_report_order), [earlier, later])

    def test_multi_tool_report_uses_smallest_kind_order(self):
        mixed = make_report("tool-association-literature", "open-targets-graphql", skills=("open-targets-graphql", "pubmed-eutils"))
        literature = make_report("tool-literature-1", "pubmed-eutils")
        self.assertEqual(sorted([literature, mixed], key=_report_order), [mixed, literature])

    def test_report_gaps_do_not_repeat_error_text(self):
        task = EvidenceTask("tool-association-1", "查 APOE", ("open-targets-graphql",))
        report = SubagentReport(
            task=task,
            status="error",
            gaps=["open-targets-graphql 命令失败：网络不可达"],
            called_tools=["open-targets-graphql"],
        )
        gaps = _report_gaps(report)
        self.assertEqual(gaps[0], "open-targets-graphql 子代理状态 error")
        self.assertIn("open-targets-graphql 子代理没有返回证据", gaps)
        self.assertEqual(gaps.count("open-targets-graphql 命令失败：网络不可达"), 1)
        self.assertEqual(sum(report.error in gap for gap in gaps), 1)


class DispatchSubagentValidationTests(unittest.TestCase):
    def _dispatch(self, prompt, skills):
        return make_pipeline().dispatch_subagent(prompt, skills)

    def assert_readable_error(self, result, *needles):
        self.assertTrue(result.is_error)
        content = str(result.content or "")
        self.assertGreaterEqual(len(content.strip()), 4, f"错误信息太短：{content!r}")
        for needle in needles:
            options = needle if isinstance(needle, tuple) else (needle,)
            self.assertTrue(any(option in content for option in options), f"错误信息缺少 {options}：{content}")

    def test_empty_prompt_rejected(self):
        for prompt in ("", "   ", "\n\t"):
            with self.subTest(prompt=prompt):
                result = self._dispatch(prompt, ["open-targets-graphql"])
                self.assert_readable_error(result, "不能为空")

    def test_prompt_longer_than_300_rejected(self):
        result = self._dispatch("a" * 301, ["open-targets-graphql"])
        self.assert_readable_error(result, "300")

    def test_prompt_with_control_chars_rejected(self):
        result = self._dispatch("APOE\x00rs429358", ["open-targets-graphql"])
        self.assert_readable_error(result, "控制字符")

    def test_prompt_with_c1_control_chars_rejected(self):
        # 0x85（NEL）属于 C1 控制字符，stdout 解码时常被忽略但仍在输入里
        result = self._dispatch("APOE\x85rs429358", ["open-targets-graphql"])
        self.assert_readable_error(result, "控制字符")

    def test_skills_must_be_list(self):
        for skills in (None, "open-targets-graphql", ("open-targets-graphql",), {"open-targets-graphql"}):
            with self.subTest(skills=skills):
                result = self._dispatch("APOE 与阿尔茨海默病", skills)
                self.assert_readable_error(result, ("skills", "skill", "列表", "list", "数组"))

    def test_empty_skills_rejected(self):
        result = self._dispatch("APOE 与阿尔茨海默病", [])
        self.assert_readable_error(result, ("1–3", "1-3", "收到 0", "不能为空", "至少"))

    def test_more_than_three_skills_rejected(self):
        # 只有三种合法子代理，第四个必然重复；校验顺序按契约先看数量
        result = self._dispatch(
            "APOE 与阿尔茨海默病",
            ["open-targets-graphql", "pubmed-eutils", "gnomad-clinvar", "gnomad-clinvar"],
        )
        self.assert_readable_error(result, ("3", "最多", "超过"))

    def test_duplicate_skills_rejected(self):
        result = self._dispatch("APOE 与阿尔茨海默病", ["pubmed-eutils", "pubmed-eutils"])
        self.assert_readable_error(result, "重复")

    def test_unknown_skill_rejected(self):
        result = self._dispatch("APOE 与阿尔茨海默病", ["open-targets-graphql", "gwas"])
        self.assert_readable_error(result, "未知", "gwas")

    def test_same_skill_set_gets_distinct_ids(self):
        pipeline = make_pipeline()
        first = pipeline._next_task_id(["open-targets-graphql", "pubmed-eutils"])
        second = pipeline._next_task_id(["open-targets-graphql", "pubmed-eutils"])
        self.assertEqual(first, "skill-open-targets-graphql-pubmed-eutils-1")
        self.assertEqual(second, "skill-open-targets-graphql-pubmed-eutils-2")


class SubagentReactFallbackTests(unittest.TestCase):
    def _task(self) -> EvidenceTask:
        # 空基因让确定性脚本不发网络请求，只验证回落契约
        return EvidenceTask("tool-genetics", "no-gene", ("gnomad-clinvar",), (("mode", "gene"),))

    def test_report_summary_carries_mode_and_fallback_reason(self):
        report = SubagentReport(
            task=self._task(),
            status="ok",
            mode="fallback",
            fallback_reason="模型失败",
            called_tools=["gnomad-clinvar"],
        )
        summary = report.summary()
        self.assertEqual(summary["mode"], "fallback")
        self.assertEqual(summary["fallback_reason"], "模型失败")

    def test_summary_uses_prompt_and_skills_instead_of_kind_and_query(self):
        report = SubagentReport(
            task=self._task(),
            status="ok",
            called_tools=["gnomad-clinvar"],
        )
        summary = report.summary()
        self.assertEqual(summary["id"], "tool-genetics")
        self.assertEqual(summary["prompt"], "no-gene")
        self.assertEqual(list(summary["skills"]), ["gnomad-clinvar"])
        self.assertEqual(list(summary["called_tools"]), ["gnomad-clinvar"])
        self.assertNotIn("kind", summary)
        self.assertNotIn("query", summary)

    def test_zero_query_turns_falls_back(self):
        report = asyncio.run(
            run_subagent_with_fallback(
                self._task(),
                model="test/model",
                stream_fn=None,
                max_turns=0,
            )
        )
        self.assertEqual(report.mode, "fallback")
        self.assertIn("预算耗尽", report.fallback_reason)

    def test_expired_budget_skips_fallback_scripts(self):
        # budget_sec=0：ReAct 先报预算耗尽，回落时必须沿用同一个截止时间，
        # 脚本一步都不执行，而不是重新拿一份 90 秒预算去打网络
        task = EvidenceTask(
            "tool-genetics",
            "查 APOE 的遗传证据",
            ("gnomad-clinvar",),
            (("mode", "gene"), ("gene", "APOE")),
        )
        report = asyncio.run(
            run_subagent_with_fallback(
                task,
                model="test/model",
                stream_fn=None,
                budget_sec=0,
            )
        )
        self.assertEqual(report.mode, "fallback")
        self.assertIn("预算耗尽", report.fallback_reason)
        self.assertTrue(report.steps)
        self.assertTrue(all(step.returncode == -1 for step in report.steps))
        self.assertTrue(all("预算已用尽" in step.stderr for step in report.steps))
        self.assertTrue(any("预算已用尽" in gap for gap in report.gaps))
        self.assertNotIn("gnomAD 没有找到基因 APOE", report.gaps)

    def test_multi_tool_fallback_keeps_each_tool_gap_separate(self):
        task = EvidenceTask(
            "tool-genetics-literature",
            "查 APOE 的文献与遗传证据",
            ("gnomad-clinvar", "pubmed-eutils"),
        )
        report = asyncio.run(
            run_subagent_with_fallback(
                task,
                model="test/model",
                stream_fn=None,
                budget_sec=0,
            )
        )
        self.assertEqual(report.mode, "fallback")
        self.assertEqual(report.called_tools, ["gnomad-clinvar", "pubmed-eutils"])
        self.assertIn("遗传子代理没有可查的基因", report.gaps)
        self.assertTrue(any("预算已用尽" in gap for gap in report.gaps))

    def test_model_failure_falls_back(self):
        stream_fn = make_stream_fn("http://127.0.0.1:9/v1", "test")
        report = asyncio.run(
            run_subagent_with_fallback(
                self._task(),
                model="test/model",
                stream_fn=stream_fn,
                max_turns=1,
            )
        )
        self.assertEqual(report.mode, "fallback")
        self.assertTrue(report.fallback_reason)

    def test_contract_violation_falls_back(self):
        server = start_chat_sse_server("wrong_tool")
        try:
            stream_fn = make_stream_fn(f"http://127.0.0.1:{server.server_port}/v1", "test")
            report = asyncio.run(
                run_subagent_with_fallback(
                    self._task(),
                    model="test/model",
                    stream_fn=stream_fn,
                    max_turns=1,
                )
            )
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(report.mode, "fallback")
        self.assertIn("未提供的工具", report.fallback_reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
