# ComfyUI-YoYo-Canvas

Pure Python infinite visual canvas plugin for ComfyUI (runs in-process without Bun runtime), featuring:

- Top-bar drawer infinite visual canvas (`/yoyo_canvas/`)
- **ComfyUI Workflow Nodes**: Publish any ComfyUI workflow as a canvas node via `YoYoInput*` / `YoYoOutput` marker nodes
- **Muse Cloud Bridge**: Standalone `/bridge/*` listener on `127.0.0.1:3737`
- **Native Tool-Calling Canvas Agent**: Supports OpenAI-compatible, Anthropic, and Muse Bridge providers
- **Media Editing & Project Packages**: Crop, split, upscale, video frame extraction, audio extraction/composition, and `.yoyo-canvas.zip` import/export

## Installation (Comfy Registry / ComfyUI-Manager)

- **Comfy CLI**: `comfy node install comfyui-yoyo-canvas`
- **ComfyUI-Manager**: Search for **`ComfyUI YoYo Canvas`** and install.

---

纯 Python 后端的 **YoYo无限画布** ComfyUI 插件，运行在 ComfyUI 进程内（不依赖 Bun 运行时），集成：

- 顶部抽屉式无限画布（`/yoyo_canvas/`）
- **ComfyUI 工作流节点**：通过 `YoYoInput*` / `YoYoOutput` 标记节点将任意 ComfyUI 工作流发布为画布节点
- **Muse 云端桥**：在 `127.0.0.1:3737` 独立监听 `/bridge/*`，与云端「YoYo桥」逐字节协议兼容
- **原生工具调用画布 Agent**：支持 OpenAI 兼容 / Anthropic / Muse 桥三通道
- 媒体编辑（裁剪 / 切分 / 放大 / 视频抽帧 / 提取音频 / 配乐 / 合并）与 `.yoyo-canvas.zip` 项目包导入导出

## 安装与运行

1. 将本目录放入 `ComfyUI/custom_nodes/ComfyUI-YoYo-Canvas/`。
2. 正常启动 ComfyUI（插件加载异常仅记日志，不会影响 ComfyUI 启动）。
3. 点击 ComfyUI 顶栏 **「YoYo画布」** 按钮即可打开/收起画布抽屉。

> 注：前端已预编译在 `canvas_dist/` 中，运行期无需 Bun。如需修改前端源码，在 `frontend/` 目录下运行 `bun run build`。

## 数据目录与迁移

- 默认数据目录：`<ComfyUI>/user/yoyo_canvas/`（可通过环境变量 `YOYO_CANVAS_DATA_DIR` 覆盖）。
- ⚠ **请勿**将 `YOYO_CANVAS_DATA_DIR` 指向原导演台桌面端的 `canvas/data`：本插件新增的 `workflow` 节点类型会导致导演台 Bun 版的 zod 校验失败。
- 如需迁移导演台画布项目，请在导演台导出 `.yoyo-canvas.zip` 后在本插件画布中导入。

## 工作流节点用法

1. 在 ComfyUI 中打开任意工作流（可参考 `example_workflows/yoyo_txt2img_example.json`）。
2. 在分类 **`YoYo画布`** 下放置标记节点：
   - `YoYoInputImage`（图片输入，含 alpha → MASK）
   - `YoYoInputText`（文本输入）
   - `YoYoInputNumber`（数值输入）
   - `YoYoInputMedia`（视频/音频路径输入）
   - `YoYoOutput`（画布输出，支持 `images` / `file_path` / `text`）
3. 为每个输入节点设置唯一的 `name` 端口名，点击 ComfyUI 顶栏 **「发布到 YoYo画布」**。
4. 在 YoYo画布 中新建 **「工作流节点」**，选择已发布的工作流，连接上游画布节点或直接填值，点击 **「▶ 运行工作流」**。

## 3737 端口与 Cloudflared 隧道安全

- 插件会在 `127.0.0.1:3737` 启动独立 aiohttp 站点，**仅暴露** `/bridge/*` 五个端点和 `/healthz`（返回 `{"ok": true, "app": "yoyo-comfy-bridge"}`）。
- 如果 3737 已被导演台 Bun 画布占用，本插件会自动降级并在桥管理页提示“端口被占用”，不会影响画布其他功能。
- **隧道安全底线**：`cloudflared` 配置文件（默认 `%USERPROFILE%\.cloudflared\config.yml`，可用 `YOYO_CLOUDFLARED_CONFIG` 覆盖）必须仅包含 `path: ^/bridge/.*` 指向 `http://localhost:3737`，且最后一条规则必须是 `http_status:404`。校验不通过时，管理页会拒绝启动隧道，防止 ComfyUI（8188）暴露到公网。

## 上传大小限制

- 3737 桥结果上传上限为 256 MiB（流式分块写盘）。
- 8188 画布上传受 ComfyUI 启动参数 `--max-upload-size`（默认 100 MB）限制，上传超大视频时可在 ComfyUI 启动参数中调大该值。
