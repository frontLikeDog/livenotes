# -*- coding: utf-8 -*-
"""前端冒烟：页面能渲染、静态资源存在、JS 能解析。

重构（拆模块、抽公共文件）最怕的不是报错，是**静默白屏**：
某个 `<script src>` 少了个字母，页面照样 200，但什么都不显示。
这三条检查分别对应三种典型故障：

- ``test_pages_render``：模块 404 / 运行时报错 → 关键选择器不在 DOM 里；
- ``test_static_assets_exist``：HTML 引用了不存在的文件 → 静态检查就能抓住，比开浏览器快；
- ``test_js_files_parse``：语法错 → Node 解析一遍，不用等 CI 跑到浏览器。

没有 Chrome 的机器上第一条会 skip，后两条始终生效。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "app" / "web"

STATIC_REF = re.compile(r'(?:src|href)\s*=\s*["\'](/static/[^"\'?#]+)')


def test_pages_render():
    """十一个页面逐个用 headless Chrome 打开，断言关键节点存在、控制台无报错。"""
    res = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "ui_smoke.py"), "--json"],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=600)
    if res.returncode == 3:
        pytest.skip("本机没有 Chrome，跳过浏览器冒烟")
    try:
        results = json.loads(res.stdout[res.stdout.index("["):])
    except (ValueError, json.JSONDecodeError):
        pytest.fail("冒烟脚本没有输出 JSON：\n%s\n%s" % (res.stdout, res.stderr))
    bad = [r for r in results if not r["ok"]]
    assert not bad, "以下页面冒烟失败：\n" + "\n".join(
        "%s: %s" % (r["page"], "; ".join(r["problems"])) for r in bad)


def test_static_assets_exist():
    """HTML 里引用的 /static/... 必须真的落盘（拆文件后最容易漏的一条）。"""
    missing = []
    for page in sorted(WEB.glob("*.html")):
        text = page.read_text(encoding="utf-8")
        for ref in set(STATIC_REF.findall(text)):
            target = WEB / ref[len("/static/"):]
            if not target.is_file():
                missing.append("%s -> %s" % (page.name, ref))
    assert not missing, "引用了不存在的静态资源：\n" + "\n".join(missing)


def test_room_action_copy_is_distinct():
    """四个动作的文案必须互不混淆，且两边都能看到四个入口（docs/28 §113-133）。

    停止采集 = 只结束这一路录制；移除房间 = 只移出在听列表；
    移入回收站 = 软删除、可还原；彻底删除 = 不可恢复、但已生成的笔记保留。
    文案一旦串味，用户就分不清「只是不听了」「软删除能找回」「真的删干净」。
    """
    def read(*parts):
        return (ROOT.joinpath(*parts)).read_text(encoding="utf-8")

    rooms_ui = "".join(read("app", "web", "js", "rooms", f) for f in (
        "render.js", "actions.js", "detail.js"))
    index_ui = read("app", "web", "js", "index", "session.js")

    for label in ("停止采集", "移除房间", "移入回收站", "彻底删除"):
        assert label in rooms_ui, "房间卡缺少「%s」入口" % label
        assert label in index_ui, "工作台场次卡缺少「%s」入口" % label

    # 「删除房间」这种含糊说法会让人以为停止 = 删除，两处都不许出现。
    for ui in (rooms_ui, index_ui):
        assert "删除房间" not in ui

    # 四个确认弹层各自把边界说清：不能只说「删除」，也不能把可还原说成不可恢复。
    assert "不可恢复" in rooms_ui and "不会彻底删除" in rooms_ui
    assert "笔记" in rooms_ui and ("仍可打开" in rooms_ui or "仍然能打开" in rooms_ui)
    # 录音中不给删除入口：先停止采集（服务端也会 409 兜底）。
    assert "先停止采集" in rooms_ui

    # 工作台场次卡同样要把边界说清；停止后那一路要如实标成「已停止」，
    # 不能因为房间还留在列表里就继续暗示它在听。
    assert "先停止采集" in index_ui
    assert "不可恢复" in index_ui and "不会彻底删除" in index_ui
    assert "已停止" in index_ui
    assert "这里不给入口" not in index_ui

    # 软删除的落点是回收站，且文件中心仍是显式的还原/彻底删除出口。
    files_ui = read("app", "web", "files.html")
    assert "彻底删除" in files_ui
    assert "还原" in files_ui

    # 「可找回」不能只写在文案里：回收站里的场次要在原处就有还原入口，
    # 不用用户自己去找文件中心的 tab。
    assert "data-act=\"restore\"" in rooms_ui
    assert "data-lact=\"restore\"" in rooms_ui
    # 彻底删除后场次从工作台/笔记库一起消失，笔记只能靠房间卡回得去。
    assert "/note?session_id=" in rooms_ui
    assert "hasNote" in rooms_ui and "has_note" in read(
        "app", "web", "js", "rooms", "data.js")


def test_js_files_parse(tmp_path):
    """app/web 下的 .js 用 Node 解析一遍。

    ESM 的 ``import`` 在 CommonJS 模式下会报错，所以复制成 .mjs 再检查；
    Node 不在的机器上跳过（CI 的 extension job 有 Node，pytest job 没有）。
    """
    node = shutil.which("node")
    files = sorted(WEB.rglob("*.js"))
    if not files:
        pytest.skip("还没有独立 JS 文件")
    if not node:
        pytest.skip("本机没有 Node，跳过 JS 语法检查")

    bad = []
    for js in files:
        # 不要写进 app/web：那目录是会被服务出去的
        tmp = tmp_path / (js.stem + ".check.mjs")
        tmp.write_bytes(js.read_bytes())
        res = subprocess.run([node, "--check", str(tmp)], capture_output=True,
                             text=True, encoding="utf-8", errors="replace",
                             timeout=30)
        if res.returncode != 0:
            bad.append("%s\n%s" % (js.relative_to(ROOT), res.stderr.strip()))
    assert not bad, "JS 语法错误：\n" + "\n\n".join(bad)
