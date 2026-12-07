"""100% Python port of the standalone /bridge-admin HTML console from G:/YoYo-Local-For-Muse/local/bridge-admin.ts."""

from __future__ import annotations

import asyncio
import html
from datetime import datetime
from typing import Any

from aiohttp import web

from ..db import db_transaction
from .jobs import bridge_job_counts
from .profiles import (
    activate_profile,
    add_profile,
    delete_profile,
    effective_profiles,
    mask_token,
    profile_last_seen_at,
    read_profiles_file,
    rename_profile,
)
from .tunnel import is_valid_hostname, tunnel_wizard

PREFIX = "/yoyo_canvas/bridge-admin"

PAGE_STYLE = """
  :root {
    color-scheme: light;
    --bg: #e9e6df;
    --board: #e3ded4;
    --dot: #c9c2b2;
    --surface: #faf8f3;
    --surface-2: #fffdf8;
    --surface-3: #e9e4d8;
    --text: #262319;
    --dim: #6f6a5c;
    --border: #d5cfc0;
    --accent: #b97a1e;
    --accent-ink: #fffaf0;
    --accent-soft: #f3e3c2;
    --teal: #22705e;
    --teal-soft: #d3e8e0;
    --danger: #b3372c;
    --danger-soft: rgba(179, 55, 44, 0.12);
    --ok: #2f9e5f;
    --hover: rgba(38, 35, 25, 0.06);
    --shadow: 0 10px 30px rgba(38, 35, 25, 0.10);
    --radius: 12px;
    --font: "Avenir Next", system-ui, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      color-scheme: dark;
      --bg: #101114;
      --board: #17181c;
      --dot: #26272e;
      --surface: #202228;
      --surface-2: #23242b;
      --surface-3: #2e3038;
      --text: #eceef2;
      --dim: #9aa0ad;
      --border: #2e3038;
      --accent: #e8a33d;
      --accent-ink: #241a08;
      --accent-soft: #3d2f16;
      --teal: #3fa08c;
      --teal-soft: #17332c;
      --danger: #e0655a;
      --danger-soft: rgba(224, 101, 90, 0.14);
      --ok: #4ec97d;
      --hover: rgba(255, 255, 255, 0.06);
      --shadow: 0 12px 32px rgba(0, 0, 0, 0.35);
    }
  }
  * { box-sizing: border-box; }
  body {
    font-family: var(--font);
    margin: 0;
    padding: 28px 16px 48px;
    color: var(--text);
    background-color: var(--board);
    background-image: radial-gradient(var(--dot) 1px, transparent 1px);
    background-size: 24px 24px;
    line-height: 1.55;
    font-size: 14px;
  }
  .shell {
    max-width: 960px;
    margin: 0 auto;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    box-shadow: var(--shadow);
    padding: 22px 26px 26px;
  }
  .topbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding-bottom: 14px;
    margin-bottom: 16px;
    border-bottom: 1px solid var(--border);
  }
  .back-link {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    height: 32px;
    padding: 0 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface-2);
    color: var(--text);
    text-decoration: none;
    font-size: 13px;
    font-weight: 500;
  }
  .back-link:hover { background: var(--hover); }
  h1 { font-size: 18px; font-weight: 700; margin: 0 0 8px; letter-spacing: -0.01em; }
  h2 {
    font-size: 15px;
    font-weight: 600;
    margin: 26px 0 10px;
    padding-top: 18px;
    border-top: 1px solid var(--border);
  }
  h3 { font-size: 13.5px; font-weight: 600; margin: 16px 0 8px; color: var(--dim); }
  p { margin: 8px 0; }
  a { color: var(--accent); }
  table {
    border-collapse: separate;
    border-spacing: 0;
    width: 100%;
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
    background: var(--surface-2);
    margin: 10px 0;
  }
  th, td {
    border-bottom: 1px solid var(--border);
    border-right: 1px solid var(--border);
    padding: 9px 12px;
    text-align: left;
    vertical-align: top;
    font-size: 13px;
    overflow-wrap: anywhere;
  }
  th:last-child, td:last-child { border-right: none; }
  tr:last-child td { border-bottom: none; }
  td:nth-child(2) { white-space: nowrap; }
  @media (max-width: 680px) {
    body { padding: 12px 8px 32px; }
    .shell { padding: 14px 12px 18px; }
    table { display: block; overflow-x: auto; -webkit-overflow-scrolling: touch; }
  }
  th {
    background: var(--surface-3);
    color: var(--dim);
    font-weight: 600;
    font-size: 12px;
  }
  .banner {
    border: 1px solid var(--accent);
    background: var(--accent-soft);
    color: var(--text);
    border-radius: 10px;
    padding: 10px 14px;
    margin: 12px 0;
    font-size: 13px;
  }
  .error {
    border: 1px solid var(--danger);
    background: var(--danger-soft);
    color: var(--danger);
    border-radius: 10px;
    padding: 10px 14px;
    margin: 12px 0;
    font-size: 13px;
  }
  .token {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 15px;
    background: var(--surface-3);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
    word-break: break-all;
    margin: 10px 0;
  }
  code {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 12.5px;
    background: var(--surface-3);
    padding: 2px 6px;
    border-radius: 5px;
  }
  pre {
    background: var(--surface-3);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
    font-size: 12px;
    overflow-x: auto;
    margin: 6px 0 0;
  }
  details { margin-top: 6px; }
  summary { cursor: pointer; color: var(--dim); font-size: 12px; }
  form.inline { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  input[type="text"] {
    height: 30px;
    max-width: 100%;
    min-width: 0;
    padding: 0 10px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text);
    font-family: inherit;
    font-size: 13px;
    outline: none;
  }
  input[type="text"]:focus { border-color: var(--accent); }
  button {
    height: 30px;
    padding: 0 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface-3);
    color: var(--text);
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease;
  }
  button:hover:not(:disabled) {
    background: var(--accent-soft);
    border-color: var(--accent);
  }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .muted { color: var(--dim); font-size: 12.5px; }
  .current { color: var(--ok); font-weight: 600; font-size: 12.5px; }
"""

JOB_LABELS = {
    "install": "安装 cloudflared",
    "login": "授权（tunnel login）",
    "create": "建隧道",
    "route": "写子域名解析",
    "config": "写 config.yml",
    "service": "装 Windows 服务（开机自启）",
    "auto": "一键自动配置（4–8 步）",
}


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def _fmt_time(ts: int | float | None) -> str:
    if not ts:
        return "从未"
    return datetime.fromtimestamp(float(ts) / 1000.0).strftime("%Y/%m/%d %H:%M:%S")


def _badge(ok: bool | None, ok_text: str = "已完", no_text: str = "未完") -> str:
    if ok is None:
        return '<span class="muted">未知</span>'
    return f'<span class="current">✓ {ok_text}</span>' if ok else f'<span class="muted">✗ {no_text}</span>'


def _page(title: str, body: str, head_extra: str = "") -> web.Response:
    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title><style>{PAGE_STYLE}</style>{head_extra}</head>
<body><main class="shell">
  <div class="topbar">
    <a class="back-link" href="/yoyo_canvas/">← 返回画布</a>
    <span class="muted">YoYo画布 · 本地桥控制台</span>
  </div>
  {body}
</main></body></html>"""
    return web.Response(text=doc, content_type="text/html", charset="utf-8")


def _profile_row(profile: dict[str, Any], is_active: bool) -> str:
    last_seen = _fmt_time(profile_last_seen_at(profile["id"]))
    active_mark = '<div class="current">● 当前账号</div>' if is_active else ""
    activate_btn = (
        ""
        if is_active
        else f"""<form class="inline" method="post" action="{PREFIX}/activate">
      <input type="hidden" name="id" value="{_esc(profile['id'])}">
      <button type="submit">设为当前</button>
    </form>"""
    )
    return f"""<tr data-profile-id="{_esc(profile['id'])}">
  <td>
    <form class="inline" method="post" action="{PREFIX}/rename">
      <input type="hidden" name="id" value="{_esc(profile['id'])}">
      <input type="text" name="label" value="{_esc(profile['label'])}" size="14">
      <button type="submit">改备注</button>
    </form>
    {active_mark}
  </td>
  <td><code>{_esc(mask_token(profile['token']))}</code></td>
  <td>{_esc(last_seen)}</td>
  <td>{_esc(_fmt_time(profile.get('createdAt')))}</td>
  <td>
    {activate_btn}
    <form class="inline" method="post" action="{PREFIX}/delete">
      <input type="hidden" name="id" value="{_esc(profile['id'])}">
      <button type="submit">删除</button>
    </form>
  </td>
</tr>"""


def _tunnel_section(status: dict[str, Any], hostname: str, active_label: str | None) -> str:
    jobs = tunnel_wizard.list_jobs()
    job_rows = "\n".join(
        f"<tr><td>{_esc(JOB_LABELS.get(j['kind'], j['kind']))}</td>"
        f"<td>{'进行中…' if j['status'] == 'running' else '完成' if j['status'] == 'done' else '失败'}</td>"
        f"<td>{_esc(j.get('message') or '')}"
        f"{'<details><summary>输出</summary><pre>' + _esc(j['output']) + '</pre></details>' if j.get('output') else ''}</td></tr>"
        for j in jobs
    )
    log_tail = tunnel_wizard.tunnel_log_tail(20)
    dis = lambda cond: " disabled" if cond else ""
    any_running = tunnel_wizard.any_job_running()
    t_info = status["tunnel"]
    remote_no_cred = bool(t_info["existsRemote"] and not t_info["hasCredentials"])
    need_overwrite = bool(
        status["dns"]["state"] == "mismatch" or status["e2e"].get("needsDnsOverwrite")
    )
    tunnel_detail = (
        f"已就绪，ID：<code>{_esc(t_info.get('id'))}</code>（本地凭据 .json 已就位）"
        if t_info["ok"]
        else (
            f"<strong>云端已存在同名隧道（ID：<code>{_esc(t_info.get('id'))}</code>），但本机缺少凭据 .json！</strong>请回第 3 步换一个新的子域名（例如加 <code>-pc2</code>）再建隧道。"
            if remote_no_cred
            else "尚未创建"
        )
    )
    public_url = f"https://{hostname}"
    if t_info["ok"]:
        hostname_cell = f"""<form class="inline" method="post" action="{PREFIX}/tunnel/hostname" id="hostname-form" onsubmit="return confirm('确认修改子域名？修改后需重新执行第 4–7 步（建隧道、写解析、写配置、重启服务），并同步更新云端 YoYo 桥里的隧道地址。')">
      <input type="text" id="hostname-input" name="hostname" value="{_esc(hostname)}" data-orig="{_esc(hostname)}" size="30" readonly style="opacity:0.75;cursor:not-allowed">
      <button type="button" id="hostname-edit-btn"{dis(any_running)} onclick="var i=document.getElementById('hostname-input');i.readOnly=false;i.style.opacity='1';i.style.cursor='text';i.focus();i.select();this.style.display='none';document.getElementById('hostname-save-btn').style.display='';document.getElementById('hostname-cancel-btn').style.display='';document.getElementById('hostname-warn').style.display='block';">修改</button>
      <button type="submit" id="hostname-save-btn" style="display:none"{dis(any_running)}>保存并检测</button>
      <button type="button" id="hostname-cancel-btn" style="display:none" onclick="var i=document.getElementById('hostname-input');i.value=i.getAttribute('data-orig')||'';i.readOnly=true;i.style.opacity='0.75';i.style.cursor='not-allowed';this.style.display='none';document.getElementById('hostname-save-btn').style.display='none';document.getElementById('hostname-edit-btn').style.display='';document.getElementById('hostname-warn').style.display='none';">取消</button>
    </form>
    <div id="hostname-warn" class="banner" style="display:none;margin-top:6px">⚠ 提醒：当前子域名已建好隧道。修改子域名后需要重新执行第 4–7 步（新建对应隧道、写解析、写配置、重启服务），并同步更新云端 YoYo 桥设置页里的隧道地址。</div>"""
    else:
        hostname_cell = f"""<form class="inline" method="post" action="{PREFIX}/tunnel/hostname">
      <input type="text" name="hostname" value="{_esc(hostname)}" size="30">
      <button type="submit"{dis(any_running)}>保存并检测</button></form>"""

    auto_hint = (
        "需先完成第 1 步安装"
        if not status["installed"]["ok"]
        else "需先完成第 2 步授权"
        if not status["authorized"]
        else "当前子域名对应的隧道名已被旧机占用，请先在第 3 步更换子域名"
        if remote_no_cred
        else "将自动执行：建隧道 → 覆盖写解析 → 写 config.yml → 装服务 → 端到端体检"
    )
    svc_running = status["service"]["state"] == "running" or status["running"]["ok"]
    svc_badge = _badge(
        True if svc_running else None if status["service"]["state"] == "unknown" else False
    )
    dns_badge = _badge(
        True
        if status["dns"]["state"] == "created"
        else None
        if status["dns"]["state"] == "unknown"
        else False
    )
    active_hint = (
        f'<span class="muted">（当前启用账号：{_esc(active_label)}）</span>'
        if active_label
        else '<span class="muted">（请先在上方新增并启用一个桥账号）</span>'
    )
    ow_btn = (
        f'<form class="inline" method="post" action="{PREFIX}/tunnel/route-overwrite">'
        f'<button type="submit"{dis(not t_info["ok"] or any_running)}>一键覆盖解析修复 530</button></form>'
        if status["e2e"].get("needsDnsOverwrite")
        else ""
    )

    return f"""
<h2>隧道向导（cloudflared 把本地画布接到公网，只放 /bridge/*）</h2>
<p class="muted">按 1 → 8 顺序操作：前 3 步完成后，可直接点下方「一键完成 4–8 步」自动串联建隧道、写解析、写配置、装服务与公网体检。</p>
<div class="banner">
  <form class="inline" method="post" action="{PREFIX}/tunnel/auto">
    <button type="submit"{dis(not status['installed']['ok'] or not status['authorized'] or remote_no_cred or any_running)}>一键完成 4–8 步</button>
  </form>
  <span class="muted">{auto_hint}</span>
</div>
<table><thead><tr><th>步骤</th><th>状态</th><th>详情与操作</th></tr></thead><tbody>
<tr><td>1. cloudflared 安装</td>
  <td>{_badge(status['installed']['ok'])}</td>
  <td>{f"已安装（版本 {_esc(status['installed'].get('version') or '?')}）" if status['installed']['ok'] else '未安装'}
    <form class="inline" method="post" action="{PREFIX}/tunnel/install">
      <button type="submit"{dis(status['installed']['ok'] or any_running)}>安装</button></form></td></tr>
<tr><td>2. Cloudflare 授权</td>
  <td>{_badge(status['authorized'])}</td>
  <td>{'cert.pem 已存在（通行证就位）' if status['authorized'] else '尚未授权：点按钮后浏览器会打开 Cloudflare 登录页，选中域名并点授权'}
    <form class="inline" method="post" action="{PREFIX}/tunnel/login">
      <button type="submit"{dis(not status['installed']['ok'] or any_running)}>授权</button></form></td></tr>
<tr><td>3. 设定本机子域名</td>
  <td>{_badge(is_valid_hostname(hostname), '已设', '未设')}</td>
  <td>{hostname_cell}
    <div class="muted">将使用子域名前缀作为本机独立隧道名：<code>{_esc(t_info['name'])}</code>（每台机器填不同子域名即可互不冲突）</div></td></tr>
<tr><td>4. 隧道 {_esc(t_info['name'])}</td>
  <td>{_badge(t_info['ok'])}</td>
  <td>{tunnel_detail}
    <form class="inline" method="post" action="{PREFIX}/tunnel/create">
      <button type="submit"{dis(not status['authorized'] or t_info['ok'] or remote_no_cred or any_running)}>{'已就绪' if t_info['ok'] else '建隧道'}</button></form></td></tr>
<tr><td>5. 子域名解析（DNS）</td>
  <td>{dns_badge}</td>
  <td>{_esc(status['dns']['detail'])}
    <form class="inline" method="post" action="{PREFIX}/tunnel/{'route-overwrite' if need_overwrite else 'route'}">
      <button type="submit"{dis(not t_info['ok'] or (not need_overwrite and status['dns']['state'] == 'created') or any_running)}>{'覆盖写解析（--overwrite-dns）' if need_overwrite else '写解析（route dns）'}</button></form></td></tr>
<tr><td>6. config.yml</td>
  <td>{_badge(status['config']['ok'])}</td>
  <td>{_esc(status['config']['detail'])}
    <form class="inline" method="post" action="{PREFIX}/tunnel/config">
      <button type="submit"{dis(not t_info['ok'] or any_running)}>写配置</button></form>
    <span class="muted">写入 ~/.cloudflared/config.yml，已有文件先备份为 .bak</span></td></tr>
<tr><td>7. 隧道运行 / 开机自启</td>
  <td>{svc_badge}</td>
  <td><div>运行态：{_esc(status['running']['detail'])} · Windows 服务：{_esc(status['service']['detail'])}</div>
    <form class="inline" method="post" action="{PREFIX}/tunnel/service">
      <button type="submit"{dis(not status['config']['ok'] or any_running)}>装服务（开机自启）</button></form>
    <form class="inline" method="post" action="{PREFIX}/tunnel/run">
      <button type="submit"{dis(not status['config']['ok'] or any_running)}>前台运行</button></form>
    <form class="inline" method="post" action="{PREFIX}/tunnel/stop">
      <button type="submit">停止（本页托管）</button></form>
    <span class="muted">装服务会弹 UAC，点「是」</span></td></tr>
<tr><td>8. 端到端公网体检</td>
  <td>{_badge(status['e2e']['ok'], '已通', '未通')}</td>
  <td><div>{_esc(status['e2e']['detail'])}</div>
    <div>云端 YoYo 桥填写地址：<code>{_esc(public_url)}</code>
      <button type="button" onclick="navigator.clipboard&&navigator.clipboard.writeText('{_esc(public_url)}').then(()=>{{this.textContent='已复制';setTimeout(()=>{{this.textContent='复制地址'}},1500)}})">复制地址</button>
      {active_hint}
    </div>
    {ow_btn}
    <a href="{PREFIX}"><button type="button">重新体检</button></a></td></tr>
</tbody></table>
{f'<h3>隧道运行日志（最近）</h3><pre>{_esc(chr(10).join(log_tail))}</pre>' if log_tail else ''}
{f'<h3>向导操作记录</h3><table><thead><tr><th>操作</th><th>状态</th><th>结果</th></tr></thead><tbody>{job_rows}</tbody></table>' if jobs else ''}"""


async def render_admin_list(notice: str = "") -> web.Response:
    file_data = read_profiles_file()
    eff = effective_profiles()
    with db_transaction() as conn:
        counts = bridge_job_counts(conn)
    rows_html = "\n".join(
        _profile_row(p, (not eff["envDriven"]) and p["id"] == file_data["activeProfileId"])
        for p in file_data["profiles"]
    )
    env_banner = (
        '<div class="banner">当前由环境变量 <code>YOYO_BRIDGE_TOKEN</code> 临时接管。'
        "桥端点只认环境变量里的令牌，下方文件档案暂时让位；增删改照常落盘；移除环境变量并重启后生效。</div>"
        if eff["envDriven"]
        else ""
    )
    hostname = tunnel_wizard.saved_hostname()
    active_prof = next(
        (p for p in eff["profiles"] if p["id"] == eff["activeProfileId"]), None
    )
    t_status = await tunnel_wizard.status(hostname, active_prof["token"] if active_prof else None)
    auto_heal_notice = ""
    if (
        t_status["tunnel"]["ok"]
        and t_status["config"]["ok"]
        and not t_status["running"]["ok"]
        and t_status["service"]["state"] != "running"
        and not tunnel_wizard.any_job_running()
        and not tunnel_wizard.is_manually_stopped()
    ):
        asyncio.create_task(tunnel_wizard.ensure_running(hostname))
        auto_heal_notice = '<div class="banner">检测到本地隧道未运行，正在后台自动重连，页面将自动刷新…</div>'

    tunnel_html = _tunnel_section(t_status, hostname, active_prof["label"] if active_prof else None)
    busy = (
        tunnel_wizard.any_job_running()
        or (tunnel_wizard.child_running() and not t_status["e2e"]["ok"])
        or bool(auto_heal_notice)
    )
    profiles_table = (
        "<p>还没有任何档案。先在下方新增一个，拿到令牌后去那个账号的「YoYo桥」设置页配对。</p>"
        if not file_data["profiles"]
        else f"""<table><thead><tr><th>备注名</th><th>令牌（掩码）</th><th>最近在线</th><th>创建时间</th><th>操作</th></tr></thead>
<tbody>{rows_html}</tbody></table>"""
    )
    body = f"""
<h1>桥账号管理 · 多账号手动切换</h1>
<p class="muted">本地可保存多个 Muse 账号的桥配置，手动选一个为当前账号。只有当前账号的桥能领新任务；其余账号的桥来拉任务时拿到空列表、安静空转。切换时若有任务在途，原桥仍可把结果送回来（结果/失败/参考文件对任何已配对账号放行）。</p>
<p>桥任务现状：排队中 {counts['queued']} 个 · 在途（已领走未回送） {counts['claimed']} 个。</p>
{notice}{auto_heal_notice}
{env_banner}
<h2>账号档案（{len(file_data['profiles'])} 个）</h2>
{profiles_table}
<h2>新增档案</h2>
<form method="post" action="{PREFIX}/add">
  <input type="text" name="label" placeholder="备注名（可空，如：备用账号）" size="24">
  <button type="submit">生成新档案</button>
</form>
<p class="muted">新令牌只在生成后显示一次全文，之后只显示掩码，请当场复制保存。每个账号一个档案：在那个账号的「YoYo桥」设置页填同一个隧道地址 + 该档案的令牌，回到本页把它「设为当前」即完成切换。</p>
{tunnel_html}
<p class="muted">本页无口令，只应通过本机回环访问；本地服务默认绑 127.0.0.1，请勿把本页对局域网开放。「最近在线」是内存记录，本地服务重启后清零。</p>"""
    return _page("桥账号管理", body, '<meta http-equiv="refresh" content="4">' if busy else "")


async def handle_admin_page(_request: web.Request) -> web.Response:
    return await render_admin_list()


async def handle_admin_add(request: web.Request) -> web.Response:
    try:
        form = await request.post()
        label = str(form.get("label") or "").strip() or None
        prof = add_profile(label)
        body = f"""
<h1>新档案已生成：{_esc(prof['label'])}</h1>
<p>这是该账号的桥令牌，<strong>全文只显示这一次</strong>，请立即复制保存。</p>
<div class="token">{_esc(prof['token'])}</div>
<p>接下来：打开那个 Muse 账号的「YoYo桥」设置页，地址填与其它账号相同的隧道地址，令牌粘贴上面这串并保存；回到本页把这个档案「设为当前」，生成即切换到该账号。</p>
<p><a href="{PREFIX}">← 返回档案列表</a></p>"""
        return _page("新桥令牌（只显示一次）", body)
    except Exception as exc:
        return await render_admin_list(f'<div class="error">{_esc(exc)}</div>')


async def handle_admin_rename(request: web.Request) -> web.Response:
    try:
        form = await request.post()
        rename_profile(str(form.get("id") or ""), str(form.get("label") or ""))
        raise web.HTTPFound(location=PREFIX)
    except web.HTTPFound:
        raise
    except Exception as exc:
        return await render_admin_list(f'<div class="error">{_esc(exc)}</div>')


async def handle_admin_activate(request: web.Request) -> web.Response:
    try:
        form = await request.post()
        activate_profile(str(form.get("id") or ""))
        raise web.HTTPFound(location=PREFIX)
    except web.HTTPFound:
        raise
    except Exception as exc:
        return await render_admin_list(f'<div class="error">{_esc(exc)}</div>')


async def handle_admin_delete(request: web.Request) -> web.Response:
    try:
        form = await request.post()
        pid = str(form.get("id") or "")
        confirmed = form.get("confirm") == "1"
        file_data = read_profiles_file()
        prof = next((p for p in file_data["profiles"] if p["id"] == pid), None)
        if not prof:
            raise ValueError("要删除的档案不存在")
        if not confirmed:
            with db_transaction() as conn:
                counts = bridge_job_counts(conn)
            if counts["claimed"] > 0:
                body = f"""
<h1>删除档案：「{_esc(prof['label'])}」？</h1>
<div class="banner">当前有 <strong>{counts['claimed']}</strong> 个任务在途（已被某个桥领走，还没回送结果）。若在途任务正是这个账号的桥领走的，删除档案后它的令牌立即失效，结果将无法送回（任务会一直停在在途，直到人工处理）。</div>
<p>确认仍要删除吗？</p>
<form method="post" action="{PREFIX}/delete">
  <input type="hidden" name="id" value="{_esc(prof['id'])}">
  <input type="hidden" name="confirm" value="1">
  <button type="submit">仍要删除</button>
</form>
<p><a href="{PREFIX}">← 取消，返回列表</a></p>"""
                return _page("删除档案确认", body)
        delete_profile(pid)
        raise web.HTTPFound(location=PREFIX)
    except web.HTTPFound:
        raise
    except Exception as exc:
        return await render_admin_list(f'<div class="error">{_esc(exc)}</div>')


async def handle_admin_tunnel_action(request: web.Request) -> web.Response:
    action = request.match_info.get("action", "")
    try:
        hostname = tunnel_wizard.saved_hostname()
        if action == "hostname":
            form = await request.post()
            val = str(form.get("hostname") or "").strip().lower()
            if not is_valid_hostname(val):
                raise ValueError("子域名格式不对：只许字母、数字、点、连字符，且至少含一个点")
            tunnel_wizard.save_hostname(val)
            raise web.HTTPFound(location=PREFIX)
        if action == "install":
            tunnel_wizard.start_install()
            raise web.HTTPFound(location=PREFIX)
        if action == "login":
            tunnel_wizard.start_login()
            raise web.HTTPFound(location=PREFIX)
        if action == "create":
            tunnel_wizard.start_create(hostname)
            raise web.HTTPFound(location=PREFIX)
        if action == "route":
            tunnel_wizard.start_route(hostname, False)
            raise web.HTTPFound(location=PREFIX)
        if action == "route-overwrite":
            tunnel_wizard.start_route(hostname, True)
            raise web.HTTPFound(location=PREFIX)
        if action == "auto":
            eff = effective_profiles()
            active = next((p for p in eff["profiles"] if p["id"] == eff["activeProfileId"]), None)
            tunnel_wizard.start_auto_setup(hostname, active["token"] if active else None)
            raise web.HTTPFound(location=PREFIX)
        if action == "config":
            tunnel_wizard.start_write_config(hostname)
            raise web.HTTPFound(location=PREFIX)
        if action == "service":
            tunnel_wizard.start_service_install()
            raise web.HTTPFound(location=PREFIX)
        if action == "run":
            svc = await tunnel_wizard.detect_service()
            if svc["state"] == "running":
                return await render_admin_list(
                    '<div class="banner">Cloudflared 已由 Windows 服务在运行，不再重复拉起（重复运行会冲突）。</div>'
                )
            msg = tunnel_wizard.start_run(hostname)
            return await render_admin_list(f'<div class="banner">{_esc(msg)}</div>')
        if action == "stop":
            msg = tunnel_wizard.stop_run()
            return await render_admin_list(f'<div class="banner">{_esc(msg)}</div>')
        return web.Response(text="not found", status=404)
    except web.HTTPFound:
        raise
    except Exception as exc:
        return await render_admin_list(f'<div class="error">{_esc(exc)}</div>')
