"""P4 tests: Muse bridge 3737 protocol replay, spawn message parsing, profile gating, and tunnel safety."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from yoyo.actions import ACTIONS, ensure_actions_registered
from yoyo.actions.generation import build_image_spawn_message, build_video_spawn_message
from yoyo.bridge.admin import parse_cloudflared_config, register_bridge_admin_routes
from yoyo.bridge.endpoints import create_bridge_app
from yoyo.bridge.profiles import activate_profile, add_profile
from yoyo.bridge.spawn_message import parse_spawn_message
from yoyo.bridge.tunnel import (
    build_config_yml,
    classify_dns,
    is_valid_hostname,
    parse_cloudflare_error_code,
    parse_service_state,
    parse_tunnel_list,
    parse_version_output,
)
from yoyo.db import reset_db_cache


def _png_bytes(w: int = 128, h: int = 96) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color=(50, 180, 90)).save(buf, format="PNG")
    return buf.getvalue()


class TestMuseBridgeP4(unittest.TestCase):
    def setUp(self) -> None:
        ensure_actions_registered()
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = os.environ.get("YOYO_CANVAS_DATA_DIR")
        os.environ["YOYO_CANVAS_DATA_DIR"] = self._tmp.name
        os.environ.pop("YOYO_BRIDGE_TOKEN", None)
        reset_db_cache()

    def tearDown(self) -> None:
        reset_db_cache()
        if self._old_env is None:
            os.environ.pop("YOYO_CANVAS_DATA_DIR", None)
        else:
            os.environ["YOYO_CANVAS_DATA_DIR"] = self._old_env
        self._tmp.cleanup()

    def test_spawn_message_parse_roundtrip(self) -> None:
        proj_dir = Path(self._tmp.name) / "yoyo-canvas-projects" / "demo-12345678"
        ref_path = str(proj_dir / "ref1.png")
        msg = build_video_spawn_message(
            node_id="node-v-1",
            node_title="镜头1",
            prompt="夕阳下的海浪缓缓拍打沙滩",
            ratio="16:9",
            duration=8,
            refs=[{"title": "角色A", "filePath": ref_path}],
            missing_count=0,
            workspace_dir=str(proj_dir),
        )
        parsed = parse_spawn_message(msg)
        self.assertEqual(parsed["prompt"], "夕阳下的海浪缓缓拍打沙滩")
        self.assertEqual(parsed["ratio"], "16:9")
        self.assertEqual(parsed["durationSeconds"], 8)
        self.assertEqual(len(parsed["refs"]), 1)
        self.assertEqual(parsed["refs"][0]["title"], "角色A")
        self.assertEqual(parsed["refs"][0]["relPath"], "demo-12345678/ref1.png")

    def test_cloudflared_ingress_safety_parser(self) -> None:
        safe_yml = Path(self._tmp.name) / "safe.yml"
        safe_yml.write_text(
            "tunnel: abc\ningress:\n  - hostname: yoyo.example.com\n    path: ^/bridge/.*\n    service: http://localhost:3737\n  - service: http_status:404\n",
            encoding="utf-8",
        )
        r_safe = parse_cloudflared_config(safe_yml)
        self.assertTrue(r_safe["ingressOk"])
        self.assertEqual(r_safe["hostname"], "yoyo.example.com")

        # Unsafe: exposes ComfyUI 8188
        unsafe_yml = Path(self._tmp.name) / "unsafe.yml"
        unsafe_yml.write_text(
            "tunnel: abc\ningress:\n  - hostname: yoyo.example.com\n    path: ^/bridge/.*\n    service: http://localhost:3737\n  - hostname: comfy.example.com\n    service: http://localhost:8188\n  - service: http_status:404\n",
            encoding="utf-8",
        )
        r_unsafe = parse_cloudflared_config(unsafe_yml)
        self.assertFalse(r_unsafe["ingressOk"])

    def test_tunnel_parsers_and_7_layer_admin_state(self) -> None:
        self.assertTrue(is_valid_hostname("yoyo-bridge.ck971.cc.cd"))
        self.assertFalse(is_valid_hostname("-bad.example.com"))
        self.assertEqual(parse_version_output("cloudflared version 2026.11.1 (built 2026)"), "2026.11.1")
        self.assertEqual(
            parse_tunnel_list('[{"id":"0fffe624-ea89-4d5d-86f9-9f710dbecf21","name":"yoyo-bridge"}]', "yoyo-bridge"),
            {"id": "0fffe624-ea89-4d5d-86f9-9f710dbecf21", "name": "yoyo-bridge"},
        )
        self.assertEqual(
            classify_dns(
                {"cname": ["0fffe624-ea89-4d5d-86f9-9f710dbecf21.cfargotunnel.com."], "a": [], "aaaa": []},
                "0fffe624-ea89-4d5d-86f9-9f710dbecf21",
            ),
            "created",
        )
        self.assertEqual(
            classify_dns(
                {"cname": ["11111111-1111-1111-1111-111111111111.cfargotunnel.com"], "a": [], "aaaa": []},
                "0fffe624-ea89-4d5d-86f9-9f710dbecf21",
            ),
            "mismatch",
        )
        self.assertEqual(parse_service_state("STATE : 4 RUNNING"), "running")
        self.assertEqual(parse_cloudflare_error_code("Error 1033 Ray ID"), 1033)

        yml = build_config_yml("0fffe624-ea89-4d5d-86f9-9f710dbecf21", "yoyo-bridge.ck971.cc.cd", "C:/cf/cred.json")
        tmp_yml = Path(self._tmp.name) / "gen.yml"
        tmp_yml.write_text(yml, encoding="utf-8")
        self.assertTrue(parse_cloudflared_config(tmp_yml)["ingressOk"])

        # Verify /yoyo_canvas/bridge-admin/api/state & profiles/add return full YoYo-Local-For-Muse contract
        from aiohttp import web
        from unittest import mock

        fake_status = {
            "installed": {"ok": True, "version": "2026.11.1"},
            "authorized": True,
            "tunnel": {"ok": True, "id": "0fffe624-ea89-4d5d-86f9-9f710dbecf21", "name": "yoyo-bridge", "existsRemote": True, "hasCredentials": True},
            "dns": {"state": "created", "detail": "该子域名已创建（已指向当前隧道）"},
            "config": {"ok": True, "detail": "config.yml 已写入且与当前隧道/主机名一致"},
            "running": {"ok": True, "detail": "由本页托管运行中"},
            "service": {"state": "stopped", "detail": "Cloudflared 服务已装、当前未运行"},
            "e2e": {"ok": True, "httpStatus": 200, "detail": "公网桥端到端已连通（HTTP 200，令牌校验通过）", "needsDnsOverwrite": False},
        }

        async def _check_admin() -> None:
            app = web.Application()
            routes = web.RouteTableDef()
            register_bridge_admin_routes(routes)
            app.add_routes(routes)
            with mock.patch("yoyo.bridge.tunnel.tunnel_wizard.status", return_value=fake_status):
                async with TestClient(TestServer(app)) as client:
                    r_add = await client.post("/yoyo_canvas/bridge-admin/api/profiles/add", json={"label": "zwbigi"})
                    self.assertEqual(r_add.status, 200)
                    add_json = await r_add.json()
                    self.assertIn("plainToken", add_json)
                    self.assertEqual(add_json["profile"]["label"], "zwbigi")

                    r_state = await client.get("/yoyo_canvas/bridge-admin/api/state")
                    self.assertEqual(r_state.status, 200)
                    st_json = await r_state.json()
                    self.assertIn("diagnosis", st_json)
                    self.assertEqual(len(st_json["diagnosis"]["layers"]), 7)
                    self.assertEqual([l["id"] for l in st_json["diagnosis"]["layers"]], ["L1", "L2", "L3", "L4", "L5", "L6", "L7"])
                    self.assertIn("jobs", st_json)
                    self.assertIn("tunnelLogTail", st_json)
                    self.assertIn("counts", st_json)

        asyncio.run(_check_admin())

    def test_bridge_full_protocol_flow(self) -> None:
        async def _flow() -> None:
            app = create_bridge_app()
            async with TestClient(TestServer(app)) as client:
                # 1. /healthz returns yoyo-comfy-bridge (NOT yoyo-local)
                hz = await client.get("/healthz")
                self.assertEqual(hz.status, 200)
                hz_json = await hz.json()
                self.assertEqual(hz_json, {"ok": True, "app": "yoyo-comfy-bridge"})

                # 2. Unconfigured -> 503
                r503 = await client.get("/bridge/pending")
                self.assertEqual(r503.status, 503)

                # 3. Create 2 profiles; p1 active, p2 inactive
                p1 = add_profile("主号")
                p2 = add_profile("副号")
                activate_profile(p1["id"])

                # Invalid token -> 401
                r401 = await client.get("/bridge/pending", headers={"x-bridge-token": "wrong"})
                self.assertEqual(r401.status, 401)

                # Inactive profile pending -> {jobs: [], inactive: true}
                r_inact = await client.get("/bridge/pending", headers={"x-bridge-token": p2["token"]})
                self.assertEqual(r_inact.status, 200)
                self.assertEqual(await r_inact.json(), {"jobs": [], "inactive": True})

                # 4. Create project + image node + trigger Muse generation
                proj = await ACTIONS["createProject"]({"name": "BridgeProj"})
                pid = proj["id"]
                await ACTIONS["addNode"](
                    {
                        "projectId": pid,
                        "node": {
                            "id": "img-gen-1",
                            "type": "image",
                            "title": "测试生图",
                            "x": 0,
                            "y": 0,
                            "width": 320,
                            "height": 180,
                            "content": "",
                            "prompt": "赛博朋克雨夜街道",
                            "status": "idle",
                            "hidden": False,
                            "groupId": None,
                            "color": None,
                            "genRatio": "16:9",
                        },
                    }
                )
                gen = await ACTIONS["generateImage"]({"nodeId": "img-gen-1"})
                self.assertEqual(gen["status"], "working")

                # 5. Active profile fetches pending job
                rp = await client.get("/bridge/pending", headers={"Authorization": f"Bearer {p1['token']}"})
                self.assertEqual(rp.status, 200)
                jobs = (await rp.json())["jobs"]
                self.assertEqual(len(jobs), 1)
                job_id = jobs[0]["jobId"]

                # Inactive profile ack-claim -> inactive
                rc_inact = await client.post(
                    "/bridge/ack-claim",
                    headers={"x-bridge-token": p2["token"]},
                    json={"jobId": job_id},
                )
                self.assertEqual((await rc_inact.json())["status"], "inactive")

                # Active profile ack-claim -> claimed
                rc = await client.post(
                    "/bridge/ack-claim",
                    headers={"x-bridge-token": p1["token"]},
                    json={"jobId": job_id},
                )
                self.assertEqual((await rc.json())["status"], "claimed")

                # 6. Upload result in 2 chunks with sha256 (even via p2, in-flight allowed!)
                png = _png_bytes(128, 96)
                sha = hashlib.sha256(png).hexdigest()
                mid = len(png) // 2
                c0, c1 = png[:mid], png[mid:]

                # Out-of-order chunk 1 before 0 -> 409
                r409 = await client.post(
                    "/bridge/result",
                    headers={
                        "x-bridge-token": p2["token"],
                        "x-job-id": job_id,
                        "x-file-name": "out.png",
                        "x-chunk-index": "1",
                        "x-chunk-total": "2",
                        "x-content-sha256": sha,
                    },
                    data=c1,
                )
                self.assertEqual(r409.status, 409)

                # Chunk 0 -> chunk_received
                r_c0 = await client.post(
                    "/bridge/result",
                    headers={
                        "x-bridge-token": p2["token"],
                        "x-job-id": job_id,
                        "x-file-name": "out.png",
                        "x-chunk-index": "0",
                        "x-chunk-total": "2",
                        "x-content-sha256": sha,
                    },
                    data=c0,
                )
                self.assertEqual(r_c0.status, 200)
                self.assertEqual((await r_c0.json())["status"], "chunk_received")

                # Duplicate chunk 0 -> duplicate: true
                r_dup = await client.post(
                    "/bridge/result",
                    headers={
                        "x-bridge-token": p2["token"],
                        "x-job-id": job_id,
                        "x-file-name": "out.png",
                        "x-chunk-index": "0",
                        "x-chunk-total": "2",
                        "x-content-sha256": sha,
                    },
                    data=c0,
                )
                self.assertTrue((await r_dup.json()).get("duplicate"))

                # Chunk 1 -> done & landed!
                r_c1 = await client.post(
                    "/bridge/result",
                    headers={
                        "x-bridge-token": p2["token"],
                        "x-job-id": job_id,
                        "x-file-name": "out.png",
                        "x-chunk-index": "1",
                        "x-chunk-total": "2",
                        "x-content-sha256": sha,
                    },
                    data=c1,
                )
                self.assertEqual(r_c1.status, 200)
                res_json = await r_c1.json()
                self.assertEqual(res_json["status"], "done")
                self.assertEqual(res_json["resultNodeId"], "img-gen-1")

                # Verify landed node has measured genSize = 128x96 and /bridge/files Range works!
                g = await ACTIONS["getProject"]({"id": pid})
                landed = g["nodes"][0]
                self.assertEqual(landed["genStatus"], "done")
                self.assertEqual(landed["genSize"], "128x96")

                rel = os.path.relpath(
                    landed["filePath"], Path(self._tmp.name) / "yoyo-canvas-projects"
                ).replace("\\", "/")
                rf = await client.get(
                    f"/bridge/files/{rel}",
                    headers={"x-bridge-token": p1["token"], "Range": "bytes=0-15"},
                )
                self.assertEqual(rf.status, 206)
                self.assertEqual(len(await rf.read()), 16)

                # Path traversal rejected
                r_bad = await client.get(
                    "/bridge/files/../../bridge.json",
                    headers={"x-bridge-token": p1["token"]},
                )
                self.assertIn(r_bad.status, (400, 404))

        asyncio.run(_flow())

    def test_security_ingress_and_empty_workspace_blocked(self) -> None:
        from yoyo.bridge.tunnel import validate_cloudflared_ingress
        from yoyo.bridge.profiles import add_profile
        from yoyo.bridge.endpoints import create_bridge_app
        from yoyo.db import db_transaction, now_ms
        from aiohttp.test_utils import TestClient, TestServer

        # Bypass attempts like ?3737 on port 8188 or catch-all path must be rejected
        bad_yml = (
            "ingress:\n"
            "  - hostname: a.example.com\n"
            "    path: ^/bridge/.*\n"
            "    service: http://localhost:8188/?3737\n"
            "  - service: http_status:404\n"
        )
        self.assertFalse(validate_cloudflared_ingress(bad_yml)["ingressOk"])
        bad_path = (
            "ingress:\n"
            "  - hostname: a.example.com\n"
            "    path: ^/.*\n"
            "    service: http://localhost:3737\n"
            "  - service: http_status:404\n"
        )
        self.assertFalse(validate_cloudflared_ingress(bad_path)["ingressOk"])

        prof = add_profile("sec")
        ts = now_ms()
        with db_transaction() as conn:
            conn.execute(
                "INSERT INTO projects (id, name, workspace_dir, created_at, updated_at) VALUES ('p-empty', 'E', '', ?, ?)",
                (ts, ts),
            )

        async def _check() -> None:
            async with TestClient(TestServer(create_bridge_app())) as client:
                r = await client.get(
                    "/bridge/files/_bridge/p-empty/pyproject.toml",
                    headers={"x-bridge-token": prof["token"]},
                )
                self.assertEqual(r.status, 403)

        asyncio.run(_check())


if __name__ == "__main__":
    unittest.main()
