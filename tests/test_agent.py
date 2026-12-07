"""P5 tests: Canvas Agent native tool calling, key masking, history, skills, and workflow operations."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yoyo.agent.canvas_agent import register_agent_routes
from yoyo.agent.llm_client import StreamEvent, ToolCallChunk
from yoyo.agent.storage import get_masked_config, upsert_agent_profile
from yoyo.db import reset_db_cache
from yoyo.workflows import publish_workflow


class TestCanvasAgentP5(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = os.environ.get("YOYO_CANVAS_DATA_DIR")
        os.environ["YOYO_CANVAS_DATA_DIR"] = self._tmp.name
        reset_db_cache()

    def tearDown(self) -> None:
        reset_db_cache()
        if self._old_env is None:
            os.environ.pop("YOYO_CANVAS_DATA_DIR", None)
        else:
            os.environ["YOYO_CANVAS_DATA_DIR"] = self._old_env
        self._tmp.cleanup()

    def test_api_key_never_leaked_in_plaintext(self) -> None:
        secret = "sk-super-secret-token-9876543210"
        upsert_agent_profile(
            {
                "name": "GPT Test",
                "provider": "openai",
                "baseUrl": "https://api.openai.com/v1",
                "model": "gpt-4o-mini",
                "apiKey": secret,
            }
        )
        masked = get_masked_config()
        dumped = json.dumps(masked)
        self.assertNotIn(secret, dumped)
        user_prof = next(p for p in masked["profiles"] if p["provider"] == "openai")
        self.assertTrue(user_prof["hasApiKey"])
        self.assertIn("••••", user_prof["apiKeyMasked"])

    def test_agent_native_tool_calling_workflow_flow(self) -> None:
        wf = publish_workflow(
            "图生图测试",
            {},
            {
                "1": {"class_type": "YoYoInputImage", "inputs": {"name": "参考图", "image": "a.png"}},
                "2": {"class_type": "YoYoOutput", "inputs": {"name": "成图"}},
            },
        )
        prof = upsert_agent_profile(
            {
                "name": "Mock OpenAI",
                "provider": "openai",
                "baseUrl": "https://api.example.com/v1",
                "model": "mock-model",
                "apiKey": "sk-mock-1234567890",
            }
        )

        # Simulate 2-round LLM tool calling:
        # Round 1: list_workflows -> read tool executed server-side
        # Round 2: create_workflow_node + bind_workflow_port + trigger_generate -> queued as operations
        # Round 3: final text reply
        call_count = {"n": 0}

        async def fake_stream_llm(_profile, _sys, _msgs, _tools, _cancel=None):
            call_count["n"] += 1
            if call_count["n"] == 1:
                yield StreamEvent(
                    kind="tool_call",
                    tool_call=ToolCallChunk(id="tc-1", name="list_workflows", arguments={}),
                )
            elif call_count["n"] == 2:
                yield StreamEvent(
                    kind="tool_call",
                    tool_call=ToolCallChunk(
                        id="tc-2",
                        name="create_workflow_node",
                        arguments={"tempId": "wf-tmp-1", "workflowId": wf["id"], "title": "图生图测试"},
                    ),
                )
                yield StreamEvent(
                    kind="tool_call",
                    tool_call=ToolCallChunk(
                        id="tc-3",
                        name="bind_workflow_port",
                        arguments={"nodeId": "wf-tmp-1", "port": "参考图", "sourceNodeId": "img-1"},
                    ),
                )
                yield StreamEvent(
                    kind="tool_call",
                    tool_call=ToolCallChunk(
                        id="tc-4",
                        name="trigger_generate",
                        arguments={"nodeId": "wf-tmp-1"},
                    ),
                )
            else:
                yield StreamEvent(kind="text_delta", text="已创建工作流节点并绑定参考图，开始运行。")
            yield StreamEvent(kind="done")

        async def _run() -> None:
            app = web.Application()
            routes = web.RouteTableDef()
            register_agent_routes(routes)
            app.add_routes(routes)
            async with TestClient(TestServer(app)) as client:
                with mock.patch("yoyo.agent.canvas_agent.stream_llm", side_effect=fake_stream_llm):
                    resp = await client.post(
                        "/yoyo_canvas/agent/chat",
                        json={
                            "projectId": "p1",
                            "profileId": prof["id"],
                            "canvasContext": "图片1(img-1)",
                            "messages": [{"role": "user", "content": "建一个工作流节点用图生图测试，把图1连进去并运行"}],
                        },
                    )
                    self.assertEqual(resp.status, 200)
                    raw = await resp.text()
                    self.assertIn("event: done", raw)
                    # Extract done event payload
                    done_data = None
                    lines = raw.splitlines()
                    for i, line in enumerate(lines):
                        if line == "event: done" and i + 1 < len(lines):
                            done_data = json.loads(lines[i + 1][len("data: ") :])
                    self.assertIsNotNone(done_data)
                    assert done_data is not None
                    self.assertIn("已创建工作流节点", done_data["reply"])
                    ops = done_data["operations"]
                    self.assertEqual([o["op"] for o in ops], ["create_workflow_node", "bind_workflow_port", "trigger_generate"])
                    self.assertEqual(ops[0]["workflowId"], wf["id"])
                    self.assertEqual(ops[1]["port"], "参考图")

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
