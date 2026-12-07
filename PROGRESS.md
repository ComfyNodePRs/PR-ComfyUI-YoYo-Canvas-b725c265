# ComfyUI-YoYo-Canvas 实施进度

## P0 骨架 — 已完成
- 创建插件目录 `ComfyUI/custom_nodes/ComfyUI-YoYo-Canvas/`
- 复制 `drizzle/0001–0015_*.sql` 并新增 `0016_local_bridge_jobs.sql`
- 实现 `yoyo/config.py`、`yoyo/db.py`、`yoyo/blobs.py`、`yoyo/actions/__init__.py`、`yoyo/routes.py`、`__init__.py`
- 实现 ComfyUI 扩展 `web/yoyo_canvas.js`（顶栏「YoYo画布」抽屉切换 +「发布到 YoYo画布」+ 同源 postMessage）
- 复制并改造前端 `frontend/`：新增 `base.ts` 统一 `/yoyo_canvas` 前缀，删除 ComfySetupModal / ComfyNodeHoverCard / use-comfy，替换为 `use-node-engines.ts`（`muse` | `workflow`），Bun 编译产出 `canvas_dist/`
- 单元测试 `tests/test_migrations.py`（16 个迁移幂等 + blob 读写与路径穿越防护）全部通过
- 录制脚本 `tests/record_golden.ts` 就绪

## P1 增删改查 — 已完成
- 实现 `yoyo/media/files.py`（路径安全校验 `os.path.normcase`、目录迁移、PIL/ffprobe 尺寸探测）
- 实现 `yoyo/actions/{common,projects,graph,assets,prompts,records,media_edit}.py`
- 录制 20 步真实 Bun 后端 golden 契约 `tests/golden/crud.json`
- `tests/test_golden_crud.py` 全量回放结构比对通过

## P2 媒体工具 — 已完成
- 实现 `yoyo/media/ops.py`（PIL 裁剪/切分/放大 + ffmpeg 抽帧/提音/配乐/合并/海报/代理）
- 实现 `yoyo/actions/tools.py`（`preparePoster`、`runToolNode`、`deliver_generated_file`）及 `media_edit.py` 全部编辑动作
- `tests/test_media_tools.py` 覆盖图片裁剪/切分/放大、视频首帧/合并/提取音频/海报及 ffmpeg 缺失优雅报错

## P3 工作流节点 — 已完成
- 实现 ComfyUI 标记节点 `nodes.py`（`YoYoInputImage` / `YoYoInputText` / `YoYoInputNumber` / `YoYoInputMedia` / `YoYoOutput`，分类 `YoYo画布`）
- 实现 `yoyo/workflows.py` 与 `yoyo/actions/workflow.py`（发布/端口解析/重名校验/输入注入/HTTP 提交 `/prompt` 与轮询 `/history`/安全停止 `/queue`+`/interrupt`）
- 挂载 `/yoyo_canvas/workflows*` 路由，前端新增 `WorkflowNodeBody.tsx` 并接入节点栏、`NodeCard`、`use-generation`
- `tests/test_workflows.py` 全部通过，前端编译产出 `canvas_dist/`

## P4 Muse 桥 — 已完成
- 实现 `yoyo/bridge/{spawn_message,profiles,jobs,endpoints,admin}.py`：独立 `127.0.0.1:3737` aiohttp 站点（仅 `/bridge/*` + `/healthz`，返回 `app: "yoyo-comfy-bridge"`，256MB+ 流式分块上传、SHA-256 校验、Range 206 下载、多账号门控、端口占用优雅降级）
- 实现 `yoyo/actions/generation.py`（图像/视频/音频/配置生成、队列/孤儿回收、完成/失败/停止、中文 spawn 报文模板逐字兼容）
- 实现 `/yoyo_canvas/bridge-admin/api/{summary,state,profiles/*,tunnel}` 与 cloudflared 安全规则校验（`ingressOk` 不通过拒绝启动）
- 改造 `BridgeSetupModal.tsx`：移除隧道向导/诊断/修复，改为隧道状态卡片 + 账号档案管理
- `tests/test_bridge.py` 完整协议回放与安全校验测试全部通过

## P5 画布 Agent — 已完成
- 复制 `ComfyUI-LocalAgent/llm_client.py` 至 `yoyo/agent/llm_client.py`（独立副本，不 import LocalAgent）
- 实现 `yoyo/agent/{storage,tools,canvas_agent}.py`：原生 OpenAI/Anthropic 工具调用（最多 8 轮，读工具服务端执行、写工具收集为 `operations`）、SSE 流式事件、回合取消、历史会话、Skills、识图缩放编码及 Muse 桥 JSON 回退路径
- 前端 `AgentDrawer.tsx` 与 `App.tsx` 支持 `create_workflow_node` 和 `bind_workflow_port` 操作
- `tests/test_agent.py` 验证 API Key 脱敏与多轮原生工具调用建工作流节点并绑定端口流程通过

## P6 包与收尾 — 已完成
- 实现 `yoyo/actions/package.py`（标准库 `zipfile` 导出/导入 `.yoyo-canvas.zip`，兼容导演台 `manifest.json` v1 格式、导入自动重建 ID 与实测尺寸）
- 新增 `pyproject.toml`、`README.md`、`example_workflows/yoyo_txt2img_example.json`
- `tests/test_package.py` 验证导出→导入全链路（节点、连线、媒体字节与尺寸还原）通过
