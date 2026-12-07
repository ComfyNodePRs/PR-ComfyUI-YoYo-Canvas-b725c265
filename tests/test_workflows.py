"""P3 tests: ComfyUI marker nodes, workflow publish/port parsing, and input injection."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import nodes as yoyo_nodes
from yoyo.db import reset_db_cache
from yoyo.workflow_compiler import analyze_workflow, compile_ui_to_api
from yoyo.workflows import (
    _extract_history_outputs,
    get_comfy_progress,
    get_workflow_by_id,
    import_workflow,
    list_workflows_summary,
    parse_workflow_ports,
    prepare_api_prompt,
    prepare_workflow_execution,
    publish_workflow,
    record_comfy_progress_event,
)


SAMPLE_API = {
    "1": {"class_type": "YoYoInputImage", "inputs": {"name": "参考图", "image": "a.png"}},
    "2": {"class_type": "YoYoInputText", "inputs": {"name": "提示词", "text": "hello"}},
    "3": {"class_type": "YoYoInputNumber", "inputs": {"name": "步数", "value": 20.0}},
    "4": {"class_type": "YoYoOutput", "inputs": {"name": "成图"}},
}


class TestWorkflowsP3(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._local_wf_tmp = tempfile.TemporaryDirectory()
        self._old_env = os.environ.get("YOYO_CANVAS_DATA_DIR")
        self._old_local_env = os.environ.get("YOYO_LOCAL_WORKFLOWS_DIR")
        os.environ["YOYO_CANVAS_DATA_DIR"] = self._tmp.name
        os.environ["YOYO_LOCAL_WORKFLOWS_DIR"] = self._local_wf_tmp.name
        reset_db_cache()

    def tearDown(self) -> None:
        reset_db_cache()
        if self._old_env is None:
            os.environ.pop("YOYO_CANVAS_DATA_DIR", None)
        else:
            os.environ["YOYO_CANVAS_DATA_DIR"] = self._old_env
        if self._old_local_env is None:
            os.environ.pop("YOYO_LOCAL_WORKFLOWS_DIR", None)
        else:
            os.environ["YOYO_LOCAL_WORKFLOWS_DIR"] = self._old_local_env
        self._tmp.cleanup()
        self._local_wf_tmp.cleanup()

    def test_port_parsing_and_duplicate_rejection(self) -> None:
        ports, outputs = parse_workflow_ports(SAMPLE_API)
        self.assertEqual([p["name"] for p in ports], ["参考图", "提示词", "步数"])
        self.assertEqual([p["kind"] for p in ports], ["image", "text", "number"])
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0]["name"], "成图")

        dup_api = {
            "1": {"class_type": "YoYoInputText", "inputs": {"name": "提示词", "text": "a"}},
            "2": {"class_type": "YoYoInputText", "inputs": {"name": "提示词", "text": "b"}},
        }
        with self.assertRaises(ValueError) as ctx:
            parse_workflow_ports(dup_api)
        self.assertIn("重复", str(ctx.exception))

        with self.assertRaises(ValueError):
            parse_workflow_ports({"1": {"class_type": "KSampler", "inputs": {}}})

    def test_publish_overwrite_and_summary(self) -> None:
        r1 = publish_workflow("图生图V1", {"nodes": []}, SAMPLE_API)
        r2 = publish_workflow("图生图V1", {"nodes": [1]}, SAMPLE_API)
        self.assertEqual(r1["id"], r2["id"])

        summary = list_workflows_summary()
        self.assertEqual(len(summary), 1)
        self.assertNotIn("ui", summary[0])
        self.assertNotIn("api", summary[0])

        full = get_workflow_by_id(r1["id"])
        self.assertIsNotNone(full)
        assert full is not None
        self.assertEqual(full["ui"], {"nodes": [1]})

    def test_prepare_api_prompt_injection_and_missing_port(self) -> None:
        wf = get_workflow_by_id(publish_workflow("InjectTest", {}, SAMPLE_API)["id"])
        assert wf is not None

        # Missing image binding -> human-readable error
        with self.assertRaises(ValueError) as ctx:
            prepare_api_prompt(wf, "node-wf-1", {}, {"提示词": "cat", "步数": 15}, {})
        self.assertIn("参考图", str(ctx.exception))

        # Valid bindings + values
        img_file = Path(self._tmp.name) / "src.png"
        Image.new("RGB", (64, 64), color=(10, 20, 30)).save(img_file)
        injected = prepare_api_prompt(
            wf,
            "node-wf-1",
            {"参考图": "up-img"},
            {"提示词": "一只橘猫", "步数": 25},
            {"up-img": {"id": "up-img", "filePath": str(img_file)}},
        )
        self.assertTrue(injected["1"]["inputs"]["image"].startswith("yoyo_canvas/"))
        self.assertEqual(injected["2"]["inputs"]["text"], "一只橘猫")
        self.assertEqual(injected["3"]["inputs"]["value"], 25.0)

    def test_marker_nodes_execution(self) -> None:
        self.assertEqual(yoyo_nodes.YoYoInputText().run("p", "abc"), ("abc",))
        self.assertEqual(yoyo_nodes.YoYoInputNumber().run("n", 3.6), (3.6, 4))
        self.assertEqual(yoyo_nodes.YoYoInputMedia().run("m", "/tmp/a.mp4"), ("/tmp/a.mp4",))

        out_node = yoyo_nodes.YoYoOutput()
        fake_batch = np.zeros((1, 16, 16, 3), dtype=np.float32)
        res = out_node.emit("成图", images=fake_batch, text="done")
        items = res["ui"]["yoyo"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["kind"], "image")
        self.assertTrue(Path(items[0]["path"]).is_file())
        self.assertEqual(items[1], {"name": "成图", "kind": "text", "text": "done"})
        Path(items[0]["path"]).unlink(missing_ok=True)

    def test_ui_compile_subgraph_setget_and_ports(self) -> None:
        ui_wf = {
            "nodes": [
                {
                    "id": 1,
                    "type": "LoadImage",
                    "title": "主图",
                    "mode": 0,
                    "inputs": [{"name": "image", "type": "COMBO", "link": None, "widget": {"name": "image"}}],
                    "outputs": [{"name": "IMAGE", "type": "IMAGE", "links": [1]}],
                    "widgets_values": ["preset.png", "image"],
                },
                {
                    "id": 2,
                    "type": "SetNode",
                    "mode": 0,
                    "inputs": [{"name": "IMAGE", "type": "IMAGE", "link": 1}],
                    "outputs": [],
                    "widgets_values": ["main_img"],
                },
                {
                    "id": 3,
                    "type": "GetNode",
                    "mode": 0,
                    "inputs": [],
                    "outputs": [{"name": "IMAGE", "type": "IMAGE", "links": [2]}],
                    "widgets_values": ["main_img"],
                },
                {
                    "id": 4,
                    "type": "PrimitiveStringMultiline",
                    "title": "正向提示词",
                    "mode": 0,
                    "inputs": [{"name": "value", "type": "STRING", "link": None, "widget": {"name": "value"}}],
                    "outputs": [{"name": "STRING", "type": "STRING", "links": [3]}],
                    "widgets_values": ["默认描述"],
                },
                {
                    "id": 10,
                    "type": "sg-uuid-1",
                    "mode": 0,
                    "inputs": [
                        {"name": "img", "type": "IMAGE", "link": 2},
                        {"name": "prompt", "type": "STRING", "link": 3, "widget": {"name": "prompt"}},
                    ],
                    "outputs": [{"name": "IMAGE", "type": "IMAGE", "links": [4]}],
                    "widgets_values": [""],
                },
                {
                    "id": 20,
                    "type": "SaveImage",
                    "mode": 0,
                    "inputs": [
                        {"name": "images", "type": "IMAGE", "link": 4},
                        {"name": "filename_prefix", "type": "STRING", "link": None, "widget": {"name": "filename_prefix"}},
                    ],
                    "outputs": [],
                    "widgets_values": ["ComfyUI"],
                },
                {
                    "id": 30,
                    "type": "PreviewAny",
                    "mode": 0,
                    "inputs": [{"name": "source", "type": "*", "link": 3}],
                    "outputs": [],
                    "widgets_values": [],
                },
            ],
            "links": [
                [1, 1, 0, 2, 0, "IMAGE"],
                [2, 3, 0, 10, 0, "IMAGE"],
                [3, 4, 0, 10, 1, "STRING"],
                [4, 10, 0, 20, 0, "IMAGE"],
            ],
            "definitions": {
                "subgraphs": [
                    {
                        "id": "sg-uuid-1",
                        "name": "Sub",
                        "inputs": [{"name": "img", "type": "IMAGE"}, {"name": "prompt", "type": "STRING"}],
                        "outputs": [{"name": "IMAGE", "type": "IMAGE"}],
                        "nodes": [
                            {
                                "id": 101,
                                "type": "TextEncodeQwenImage21",
                                "mode": 0,
                                "inputs": [
                                    {"name": "images.image_1", "type": "IMAGE", "link": 100},
                                    {"name": "prompt", "type": "STRING", "link": 101, "widget": {"name": "prompt"}},
                                ],
                                "outputs": [{"name": "IMAGE", "type": "IMAGE", "links": [102]}],
                                "widgets_values": [""],
                            }
                        ],
                        "links": [
                            {"id": 100, "origin_id": -10, "origin_slot": 0, "target_id": 101, "target_slot": 0, "type": "IMAGE"},
                            {"id": 101, "origin_id": -10, "origin_slot": 1, "target_id": 101, "target_slot": 1, "type": "STRING"},
                            {"id": 102, "origin_id": 101, "origin_slot": 0, "target_id": -20, "target_slot": 0, "type": "IMAGE"},
                        ],
                    }
                ]
            },
        }
        api, warnings = compile_ui_to_api(ui_wf, object_info={})
        self.assertEqual(warnings, [])
        self.assertIn("10:101", api)
        self.assertEqual(api["10:101"]["inputs"]["images.image_1"], ["1", 0])
        self.assertEqual(api["10:101"]["inputs"]["prompt"], ["4", 0])
        self.assertEqual(api["20"]["inputs"]["images"], ["10:101", 0])

        # Write to local workflows dir and verify discovery + execution prep
        wf_path = Path(self._local_wf_tmp.name) / "sub_test.json"
        import json as _json
        wf_path.write_text(_json.dumps(ui_wf), encoding="utf-8")

        summaries = list_workflows_summary()
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["id"], "local:sub_test.json")
        # SaveImage defaultEnabled=True, PreviewAny defaultEnabled=False
        outs = {o["nodeId"]: o for o in summaries[0]["outputs"]}
        self.assertTrue(outs["20"]["defaultEnabled"])
        self.assertFalse(outs["30"]["defaultEnabled"])

        wf = get_workflow_by_id("local:sub_test.json")
        assert wf is not None
        img_file = Path(self._tmp.name) / "ref.png"
        Image.new("RGB", (32, 32), color=(1, 2, 3)).save(img_file)
        port_img = next(p for p in wf["ports"] if p["kind"] == "image")
        port_txt = next(p for p in wf["ports"] if p["kind"] == "text")
        api_out, eff_prompt = prepare_workflow_execution(
            wf,
            "canvas-wf-1",
            {port_img["key"]: "up-img", port_txt["key"]: "up-txt"},
            {},
            {
                "up-img": {"id": "up-img", "title": "角色图", "filePath": str(img_file)},
                "up-txt": {"id": "up-txt", "title": "描述", "prompt": "参考 @[node:up-img] 画一只猫", "content": ""},
            },
        )
        self.assertTrue(api_out["1"]["inputs"]["image"].startswith("yoyo_canvas/"))
        self.assertEqual(api_out["4"]["inputs"]["value"], "参考 @角色图 画一只猫")
        self.assertEqual(eff_prompt, "参考 @角色图 画一只猫")

        # Also verify import_workflow
        imp = import_workflow("外部导入", ui_wf)
        self.assertEqual(imp["source"], "saved")
        self.assertIsNotNone(get_workflow_by_id(imp["id"]))

    def test_extract_history_outputs_for_mixed_nodes(self) -> None:
        out_dir = Path(self._tmp.name) / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        img_p = out_dir / "a.png"
        vid_p = out_dir / "b.mp4"
        aud_p = out_dir / "c.mp3"
        img_p.write_bytes(b"png")
        vid_p.write_bytes(b"mp4")
        aud_p.write_bytes(b"mp3")

        from unittest.mock import patch
        with patch("yoyo.workflows._get_comfy_dir", return_value=out_dir):
            items = _extract_history_outputs(
                {
                    "10": {"images": [{"filename": "a.png", "subfolder": "", "type": "output"}]},
                    "11": {"images": [{"filename": "b.mp4", "subfolder": "", "type": "output"}], "animated": [True]},
                    "12": {"audio": [{"filename": "c.mp3", "subfolder": "", "type": "output"}]},
                    "13": {"text": ["hello world"]},
                },
                {
                    "10": {"name": "成图"},
                    "11": {"name": "视频"},
                    "12": {"name": "音频"},
                    "13": {"name": "文本"},
                },
                {"10", "11", "12"},
            )
        self.assertEqual([i["kind"] for i in items], ["image", "video", "audio"])
        self.assertEqual(items[1]["path"], str(vid_p.resolve()))

    def test_ref_image_vs_first_last_resolution_duration_and_progress(self) -> None:
        ui_wf = {
            "nodes": [
                {
                    "id": 1,
                    "type": "LoadImage",
                    "title": "首帧输入",
                    "mode": 0,
                    "inputs": [{"name": "image", "type": "COMBO", "link": None, "widget": {"name": "image"}}],
                    "outputs": [{"name": "IMAGE", "type": "IMAGE", "links": [1]}],
                    "widgets_values": ["a.png", "image"],
                },
                {
                    "id": 2,
                    "type": "ResolutionSelector",
                    "mode": 0,
                    "inputs": [
                        {"name": "aspect_ratio", "type": "COMBO", "link": None, "widget": {"name": "aspect_ratio"}},
                        {"name": "megapixels", "type": "FLOAT", "link": None, "widget": {"name": "megapixels"}},
                        {"name": "multiple", "type": "INT", "link": None, "widget": {"name": "multiple"}},
                    ],
                    "outputs": [{"name": "width", "type": "INT", "links": [2]}, {"name": "height", "type": "INT", "links": [3]}],
                    "widgets_values": ["16:9 (Widescreen)", 0.6, 32],
                },
                {
                    "id": 3,
                    "type": "PrimitiveFloat",
                    "mode": 0,
                    "inputs": [{"name": "value", "type": "FLOAT", "link": None, "widget": {"name": "value"}}],
                    "outputs": [{"name": "FLOAT", "type": "FLOAT", "links": [4]}],
                    "widgets_values": [5],
                },
                {
                    "id": 4,
                    "type": "ComfyMathExpression",
                    "mode": 0,
                    "inputs": [
                        {"name": "values.a", "type": "FLOAT", "link": 4},
                        {"name": "expression", "type": "STRING", "link": None, "widget": {"name": "expression"}},
                    ],
                    "outputs": [{"name": "INT", "type": "INT", "links": [5]}],
                    "widgets_values": ["round(a * 24)"],
                },
                {
                    "id": 5,
                    "type": "MiniMaxH3ReferenceToVideo",
                    "mode": 0,
                    "inputs": [
                        {"name": "ref_images.ref_image_0", "type": "IMAGE", "link": 1},
                        {"name": "width", "type": "INT", "link": 2, "widget": {"name": "width"}},
                        {"name": "height", "type": "INT", "link": 3, "widget": {"name": "height"}},
                        {"name": "length", "type": "INT", "link": 5, "widget": {"name": "length"}},
                    ],
                    "outputs": [],
                    "widgets_values": ["", 1344, 768, 124, "match"],
                },
            ],
            "links": [
                [1, 1, 0, 5, 0, "IMAGE"],
                [2, 2, 0, 5, 1, "INT"],
                [3, 2, 1, 5, 2, "INT"],
                [4, 3, 0, 4, 0, "FLOAT"],
                [5, 4, 0, 5, 3, "INT"],
            ],
        }
        analyzed = analyze_workflow(ui_wf, object_info={})
        names = {p["role"]: p["name"] for p in analyzed["ports"]}
        self.assertEqual(names["reference_image"], "参考图 1")
        self.assertEqual(names["aspect_ratio"], "宽高比")
        self.assertEqual(names["megapixels"], "分辨率 (MP)")
        self.assertEqual(names["duration"], "时长（秒）")

        record_comfy_progress_event("execution_start", {"prompt_id": "p-1"})
        record_comfy_progress_event("progress", {"prompt_id": "p-1", "value": 5, "max": 20})
        prog = get_comfy_progress("p-1")
        self.assertIsNotNone(prog)
        assert prog is not None
        self.assertEqual(prog["percent"], 25)

        record_comfy_progress_event(
            "progress_state",
            {
                "prompt_id": "p-2",
                "nodes": {
                    "3": {"state": "finished", "value": 1, "max": 1, "display_node_id": "3"},
                    "8": {"state": "running", "value": 6, "max": 12, "display_node_id": "8"},
                },
            },
        )
        prog2 = get_comfy_progress("p-2")
        self.assertIsNotNone(prog2)
        assert prog2 is not None
        self.assertEqual(prog2["percent"], 50)
        self.assertEqual(prog2["node"], "8")

    def test_subgraph_slot_override_and_layout_studio_json_path(self) -> None:
        sg_id = "sg-1234"
        ui_wf = {
            "nodes": [
                {
                    "id": 91,
                    "type": "IdeogramLayoutStudio",
                    "mode": 0,
                    "inputs": [
                        {"name": "width", "type": "INT", "link": None, "widget": {"name": "width"}},
                        {"name": "height", "type": "INT", "link": None, "widget": {"name": "height"}},
                        {"name": "state_json", "type": "STRING", "link": None, "widget": {"name": "state_json"}},
                    ],
                    "outputs": [{"name": "ming_caption", "type": "STRING", "links": [1]}],
                    "widgets_values": [
                        896,
                        1152,
                        json.dumps(
                            {
                                "high_level_description": "old desc",
                                "boxes": [{"id": "01", "x": 10}],
                            },
                            ensure_ascii=False,
                        ),
                    ],
                },
                {
                    "id": 80,
                    "type": sg_id,
                    "mode": 0,
                    "inputs": [
                        {"name": "prompt", "type": "STRING", "link": 1},
                        {"name": "steps", "type": "INT", "link": None, "widget": {"name": "steps"}},
                    ],
                    "outputs": [],
                    "widgets_values": [12],
                },
            ],
            "links": [[1, 91, 0, 80, 0, "STRING"]],
            "definitions": {
                "subgraphs": [
                    {
                        "id": sg_id,
                        "inputs": [
                            {"name": "prompt", "type": "STRING"},
                            {"name": "steps", "type": "INT"},
                        ],
                        "outputs": [],
                        "nodes": [
                            {
                                "id": 21,
                                "type": "BasicScheduler",
                                "mode": 0,
                                "inputs": [
                                    {"name": "scheduler", "type": "COMBO", "link": None, "widget": {"name": "scheduler"}},
                                    {"name": "steps", "type": "INT", "link": 2, "widget": {"name": "steps"}},
                                    {"name": "denoise", "type": "FLOAT", "link": None, "widget": {"name": "denoise"}},
                                ],
                                "outputs": [],
                                "widgets_values": ["simple", 20, 1.0],
                            }
                        ],
                        "links": [[2, -10, 1, 21, 1, "INT"]],
                    }
                ]
            },
        }
        analyzed = analyze_workflow(ui_wf, object_info={})
        sched_inputs = analyzed["api"]["80:21"]["inputs"]
        self.assertEqual(sched_inputs["scheduler"], "simple")
        self.assertEqual(sched_inputs["steps"], 12)
        self.assertEqual(sched_inputs["denoise"], 1.0)

        studio_ports = [p for p in analyzed["ports"] if p.get("nodeId") == "91" and p.get("kind") == "text"]
        self.assertEqual(len(studio_ports), 1)
        sport = studio_ports[0]
        self.assertEqual(sport["defaultValue"], "old desc")
        self.assertEqual(sport["targets"][0]["jsonPath"], "high_level_description")
        self.assertTrue(any("交互式布局工作台" in w for w in analyzed["warnings"]))

        wf_record = {
            "id": "wf-studio",
            "name": "studio",
            "api": analyzed["api"],
            "ports": analyzed["ports"],
            "outputs": analyzed["outputs"],
        }
        prepared, effective_prompt = prepare_workflow_execution(
            wf_record,
            canvas_node_id="cn-1",
            bindings={},
            values={sport["key"]: "new desc"},
            upstream_by_id={},
        )
        self.assertEqual(effective_prompt, "new desc")
        injected_state = json.loads(prepared["91"]["inputs"]["state_json"])
        self.assertEqual(injected_state["high_level_description"], "new desc")
        self.assertEqual(injected_state["boxes"], [{"id": "01", "x": 10}])

    def test_none_widget_and_combo_index_filled_from_object_info(self) -> None:
        ui_wf = {
            "nodes": [
                {
                    "id": 42,
                    "type": "BlockSparseAttention",
                    "mode": 0,
                    "inputs": [
                        {"name": "start_percent", "type": "FLOAT", "link": None, "widget": {"name": "start_percent"}},
                        {"name": "sink_conditioning", "type": "COMBO", "link": None, "widget": {"name": "sink_conditioning"}},
                    ],
                    "outputs": [],
                    "widgets_values": [None, 0],
                }
            ],
            "links": [],
        }
        obj_info = {
            "BlockSparseAttention": {
                "input": {
                    "required": {
                        "start_percent": ["FLOAT", {"default": 0.2}],
                        "sink_conditioning": ["COMBO", {"options": ["exact_kv", "exact_kv_and_rows", "off"], "default": "exact_kv_and_rows"}],
                    }
                }
            }
        }
        res = analyze_workflow(ui_wf, object_info=obj_info)
        inp = res["api"]["42"]["inputs"]
        self.assertEqual(inp["start_percent"], 0.2)
        self.assertEqual(inp["sink_conditioning"], "exact_kv_and_rows")


if __name__ == "__main__":
    unittest.main()
