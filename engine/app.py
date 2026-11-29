"""服务层：只做路由和流式转发，业务逻辑全在其余模块里。

    python app.py   然后打开 http://127.0.0.1:5000

两类接口：
    创作管理（角色卡 / 世界书 / 聊天 / 配置）：/api/characters、/api/world、/api/config 等
    多角色沙盘（核心）：/api/session/new、/api/act、/api/snapshot

注：旧版单角色生成接口（/api/generate、/api/message、/api/state、/api/persona、
/api/nsfw/confirm、/api/state/reset）已于 2026-09-30 移除，「玩家」机制一并下线，
NSFW 支持已于 v0.8.0 整体废弃。

生成流程：读角色卡 -> 组装提示词（prompter）-> 发请求 -> 回写快照（关系 / 目标 / 秘密揭露）。
"""

import json
import os
import queue
import re
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context

import director
import scene
import llm
import narrative_clean
import logger
import memory
import multi_brain
import prompter
import store
import world as world_mod
import ending
import script_refiner

ROOT = Path(__file__).parent
app = Flask(__name__, static_folder=None)
# jsonify 默认 sort_keys=True，会把世界书条目按字母序重排键。前端「打开 → 保存」
# 是原样往返（GET 拿到的就是 POST 回去的），键序一旦被重排，写回的字节就与作者源
# 不同——而 sync_drama 的三态守卫用字节比较，于是「一个字没改点保存」也会判分叉。
# 关掉排序让 GET 保持磁盘上的键序，往返即字节稳定。
app.json.sort_keys = False

RECENT_FOR_SCAN = 4  # 世界书条目未设 depth 时的默认回看窗口（默认 4 轮）
WORLDBOOK_SCAN_WINDOW = 60  # 传给世界书扫描的历史窗口上限；depth 在 1..60 内真实可调，>60 等同 60

# 整条拒答 / 净身后为空时的自动重试次数（不含首轮）。理由见 act() 里的回路注释。
REFUSAL_RETRY = 2


def _usage_note(stats):
    """把 llm 的生成插桩数据压成日志尾巴；没有数据时返回空串，既有日志逐字不变。

    有它才能分清「模型自己收笔」与「被 max_tokens 切」：finish_reason=length 或
    completion_tokens 撞上上限，都说明正文是被截断而非写完了。
    """
    bits = []
    if stats.get("completion_tokens") is not None:
        bits.append(str(stats["completion_tokens"]) + " tokens")
    if stats.get("finish_reason"):
        bits.append("finish_reason=" + str(stats["finish_reason"]))
    return ("（" + " ｜ ".join(bits) + "）") if bits else ""


def _scene_change_payload(changed, prop, snap):
    """把场景切换结果整理成前端可读的结构。changed 必为 True。"""
    prop = prop or {}
    return {
        "changed": True,
        "place": snap["scene"].get("place", ""),
        "time": snap["scene"].get("time", ""),
        "weather": snap["scene"].get("weather", ""),
        "reason": prop.get("reason", ""),
    }


def _worldbook_meta(entries, before_hits, after_hits, secret_hits, dropped=None, stats=None):
    """整理世界书命中明细，供日志窗结构化展示（常量 / before / after / 排除秘密 / 截断）。

    让高级用户直观核对：每条设定是否被正确安放到了预期位置（常量每轮必注入、
    before 进系统层、after 进历史之后、秘密条目被排除不进 prompt、超配额条目进入 dropped）。
    """

    def _summ(e):
        return {
            "name": e.get("name") or "",
            "keys": e.get("keys") or [],
            "summary": (e.get("content", "") or "").strip().replace("\n", " ")[:80],
        }

    constants = [e for e in entries if e.get("enabled", True) and e.get("constant")]
    out = {
        "total": len(entries),
        "constants": [_summ(e) for e in constants],
        "before": [_summ(e) for e in before_hits],
        "after": [_summ(e) for e in after_hits],
        "secret_excluded": [_summ(e) for e in secret_hits],
        "dropped": [_summ(e) for e in (dropped or [])],
    }
    if stats is not None:
        out["stats"] = stats
    return out


# ----------------------------------------------------------------------------
# 前端页面（根路径直接返回场景板）
# ----------------------------------------------------------------------------

@app.get("/")
def index():
    # 本地单用户开发工具：禁用缓存，确保改完 index.html 后浏览器立即拿到最新版，
    # 避免「前端改了但 UI 行为仍是旧的」这类缓存导致的假性 bug。
    r = send_from_directory(ROOT / "static", "index.html")
    r.headers["Cache-Control"] = "no-store"
    return r


@app.get("/static/<path:filename>")
def static_files(filename):
    # 引擎关闭了默认 static 服务（static_folder=None），此处按需提供本地静态资源，
    # 避免世界书文档依赖外部 CDN 而卡在「加载中…」。
    # 同样禁用缓存，保证修复/改动即时生效。
    r = send_from_directory(ROOT / "static", filename)
    r.headers["Cache-Control"] = "no-store"
    return r


@app.get("/docs/worldbook")
def worldbook_doc():
    """返回预渲染的世界书使用说明静态页（构建时由 Markdown 渲染，零 JS 依赖）。"""
    return send_from_directory(ROOT / "static", "worldbook-guide.html")


@app.get("/docs/script-example")
def script_example_doc():
    """返回「剧本范例指南」静态页：教创作者如何写一份能被提炼器高质量识别的剧本。"""
    return send_from_directory(ROOT / "static", "script-example-guide.html")


@app.get("/docs/script-guide")
def script_guide_doc():
    """返回「创建剧本指南」静态页：机制层引导——引擎靠什么机制运转、
    适合 / 不适合什么题材、一份好剧本该给引擎喂哪些设定，并以随包示例剧本拆解。"""
    return send_from_directory(ROOT / "static", "script-guide.html")


# ----------------------------------------------------------------------------
# 快照的玩家视图投影
# ----------------------------------------------------------------------------
# 引擎内部快照含大量「不该给用户看」的东西：秘密的完整真相与暴露后果、发酵压力
# 数字、命中词表、关系冻结基准、称呼速查表。这些要么是给 LLM 的内部指令输入
# （prompter 明确写着「数字只存在于快照，模型永远看不到」），要么是防错用的
# 非剧情数据（称呼表存在只是为了让模型别叫错辈分）。
# 用户是「导演」而非「全知者」：知道有几条暗线在发酵、进展到哪一步是玩法乐趣，
# 知道每条暗线的具体内容和爆炸后果就没戏了。因此对外出口一律走本投影。
#
# ?debug=1 返回完整视图，供开发排障（与右栏运行时日志的调试定位需求一致）。

# 秘密条目只对外暴露「谁藏了什么、露到哪一步」，不含内容与后果。
_SECRET_PUBLIC_FIELDS = ("owner", "state", "known_by", "suspicions")

# 快照顶层字段白名单：未列出的一律不外发（如 address / recent 等内部字段）。
# relations / ledger 当前**没有 UI 消费者**（v0.16.1 起左栏刻意不展示它们：那些是
# 引擎的中间产物，摆出来会让玩家照着面板核对而不是读故事）。仍留在白名单里，因为
# 它们是引擎的核心状态，导出、复盘、二次开发都要用；白名单的职责是「哪些字段可以
# 外发」，不是「哪些字段当前在渲染」。
# actions / goals / silent_rounds 已随纪官瘦身移除（2026-11-08）：引擎不再替角色想
# 意图、不再抽行为摘要、不再数静默轮数，快照里不再有这三样。
_SNAPSHOT_PUBLIC_FIELDS = (
    "present", "scene", "relations",
    "secrets", "ledger", "states", "locations",
)


def player_view(snap, debug=False):
    """把内部快照投影为玩家视图：白名单顶层字段 + 秘密条目裁剪。

    debug=True 时原样返回（含全部内部字段），供 ?debug=1 排障使用。
    """
    if not snap:
        return {}
    if debug:
        return snap
    out = {k: snap[k] for k in _SNAPSHOT_PUBLIC_FIELDS if k in snap}
    # 秘密：只留状态字段。content / bottom_line / pressure / keys 一律不外发——
    # 前者剧透，后两者会让用户去「刷压力」或按关键词构造触发，破坏叙事自然性。
    out["secrets"] = [
        {k: s[k] for k in _SECRET_PUBLIC_FIELDS if k in s}
        for s in (snap.get("secrets") or [])
    ]
    return out



# ----------------------------------------------------------------------------
# 创作管理：角色卡 / 世界书 / 聊天 / 配置
# ----------------------------------------------------------------------------

@app.get("/api/characters")
def characters():
    return jsonify(store.list_characters())


@app.get("/api/characters/by-world")
def characters_by_world():
    """按世界书列角色（开场界面「先选世界 → 再列该世界的角色」用）。

    带 world 参数返回该世界的角色名；world 为空串时返回「未声明/指向已删世界」的
    角色（前端据此提示去修world 字段，而不是让角色无声消失）。
    返回 { names: [...], unassigned: [...] }：unassigned 与所选世界无关，一并给出
    供前端显示提示，不必再发一次请求。
    """
    world = request.args.get("world", "")
    return jsonify({
        "names": store.list_characters_by_world(world),
        "unassigned": store.unassigned_characters(),
    })


# ----------------------------------------------------------------------------
# 初始化流程：角色卡 / 世界书管理入口
# ----------------------------------------------------------------------------
@app.get("/api/character/<name>")
def get_character(name):
    try:
        return jsonify(store.load_card(name))
    except FileNotFoundError:
        return jsonify({"error": f"角色卡不存在: {name}"}), 404


@app.post("/api/character")
def save_character():
    body = request.get_json(force=True)
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name 不能为空"}), 400
    # 世界归属强制校验：角色必须归属于系统已存在的世界书。
    # 前端已用下拉限制只能选已存在的世界，此处为服务端兜底，
    # 杜绝错写 / 漏写 world（如误写 home）导致开局加载错世界、关系/设定错位的隐患。
    world = (body.get("world") or "").strip()
    valid_worlds = store.list_worlds()
    if world not in valid_worlds:
        return jsonify({
            "error": f"world 必须指向已存在的世界书之一，当前传入 {world!r}；"
                     f"可用世界：{valid_worlds}"
        }), 400
    try:
        store.save_card(name, body)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "name": name})


@app.delete("/api/character/<name>")
def delete_character(name):
    name = (name or "").strip()
    if not name:
        return jsonify({"error": "角色名不能为空"}), 400
    try:
        removed = store.delete_card(name)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    if not removed:
        return jsonify({"ok": False, "error": "角色不存在"}), 404
    return jsonify({"ok": True, "name": name})


@app.get("/api/worlds")
def worlds():
    return jsonify(store.list_worlds())


@app.get("/api/world/<name>")
def get_world(name):
    data = store.load_world_raw(name)
    if data is None:
        return jsonify({"error": f"世界不存在: {name}"}), 404
    return jsonify(data)


@app.post("/api/world/<name>")
def save_world_route(name):
    body = request.get_json(force=True)
    try:
        store.save_world(name, body.get("entries", []))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "name": name})


@app.post("/api/import/from-script")
def import_from_script():
    """剧本→设定 提炼预览（S3 大工程）。

    玩家贴剧本 -> 后端固定 prompt 调 LLM -> 解析 + 白名单沙箱 -> 返回预览。
    只预览、不写文件；确认导入由前端调现有 /api/character 与 /api/world/<name> 执行。
    """
    body = request.get_json(force=True) or {}
    script = (body.get("script") or "").strip()
    if not script:
        return jsonify({"error": "剧本内容不能为空"}), 400
    world_name = (body.get("world_name") or "").strip() or None
    try:
        result = script_refiner.refine_script(script, world_name=world_name)
    except Exception as exc:
        return jsonify({"error": f"提炼失败：{exc}"}), 400
    return jsonify({"ok": True, **result})


@app.post("/api/world/<name>/test")
def test_world(name):
    """命中预览：用 world.scan_detail 对给定历史返回会注入的条目、被截断条目与永不命中提醒。

    服务两件事：① 编辑器里实时看触发词 / 常量是否 fire、是否被配额截断；② 调引擎时核对世界书覆盖。
    history 为文本列表（最近若干条聊天）；也兼容旧式单串 text。
    """
    body = request.get_json(force=True)
    entries = body.get("entries")
    if entries is None:
        entries = store.load_world(name)
    history = body.get("history")
    if history is None:
        history = [body.get("text", "")]
    directive = body.get("directive", "")
    detail = world_mod.scan_detail(entries, history, directive=directive, character=None,
                                   include_secret=True)
    return jsonify({
        "hits": detail["hits"],
        "dropped": detail["dropped"],
        "unreachable": detail["unreachable"],
        "stats": detail["stats"],
        "total": len(entries),
    })


@app.delete("/api/world/<name>")
def delete_world_route(name):
    name = (name or "").strip()
    if not name:
        return jsonify({"error": "世界名不能为空"}), 400
    body = request.get_json(silent=True) or {}
    referenced = store.worlds_referencing(name)
    # 仍有角色卡绑定此世界时，需前端二次确认，避免误删后开局丢失设定
    if referenced and not body.get("confirm"):
        return jsonify({"ok": False, "referenced": referenced,
                        "error": "该世界仍被角色卡引用，需确认后强制删除"})
    try:
        removed = store.delete_world(name)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    if not removed:
        return jsonify({"ok": False, "error": "世界不存在"}), 404
    return jsonify({"ok": True, "name": name, "referenced": referenced})


@app.get("/api/drama/<name>/export")
def export_drama_route(name):
    """导出指定剧本（世界书 + 其全部角色）为统一 JSON 模板（见 store.export_drama）。

    前端据此触发文件下载，作为该剧本的备份。剧本（世界书）不存在返回 404。
    模板带 schema/schema_version 标识，是引擎导入/导出的统一规范——恢复剧本即把
    该文件内容 POST 回 /api/drama/<name>/import。
    """
    name = (name or "").strip()
    if not name:
        return jsonify({"error": "剧本名不能为空"}), 400
    try:
        tpl = store.export_drama(name)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    if tpl is None:
        return jsonify({"error": f"剧本不存在: {name}"}), 404
    return jsonify(tpl)


@app.post("/api/drama/<name>/import")
def import_drama_route(name):
    """导入统一 JSON 模板，恢复/覆盖指定剧本（世界书 + 角色卡，见 store.import_drama）。

    name 为「目标剧本名」：模板里 world 与角色卡的 world 一律对齐到它。body 即模板对象
    （GET /api/drama/<name>/export 的返回）。导入后前端刷新剧本库即可见。
    """
    name = (name or "").strip()
    if not name:
        return jsonify({"error": "剧本名不能为空"}), 400
    try:
        body = request.get_json(force=True)
    except Exception:
        return jsonify({"error": "请求体不是合法 JSON"}), 400
    try:
        result = store.import_drama(name, body)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    logger.info("drama",
                "导入剧本包「" + name + "」：世界书 " + str(result["world_entries"]) + " 条"
                + " ｜ 角色 " + str(len(result["imported"])) + " 张"
                + (" ｜ 清理多余卡 " + str(len(result["deleted"])) + " 张" if result["deleted"] else ""))
    return jsonify(result)


@app.delete("/api/drama/<name>/delete")
def delete_drama_route(name):
    """删除一个剧本 = 整份世界书 + 该剧本全部角色卡（见 store.delete_drama）。

    与 export/import 同属「剧本」概念：删剧本不再是只删世界书、把角色卡留成
    无归属孤儿，而是世界书与角色一并清掉。其它剧本的角色一律不碰。
    """
    name = (name or "").strip()
    if not name:
        return jsonify({"error": "剧本名不能为空"}), 400
    try:
        result = store.delete_drama(name)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    if result is None:
        return jsonify({"ok": False, "error": "剧本不存在（世界书与角色均不存在）"}), 404
    logger.info("drama",
                "删除剧本「" + name + "」：世界书 " + ("1 本" if result["world_removed"] else "0 本")
                + " ｜ 角色 " + str(len(result["characters_deleted"])) + " 张")
    return jsonify(result)


@app.get("/api/config")
def get_config():
    sid = (request.args.get("session") or "").strip()
    world_name = (request.args.get("world") or "").strip()
    char_names = None
    if sid and not world_name:
        snap = memory.load(sid)
        if snap and snap.get("present"):
            char_names = list(snap["present"])
            world_name = (snap.get("world") or "").strip() or "default"
    if char_names is None and world_name:
        char_names = store.list_characters_by_world(world_name)
    return jsonify(llm.config_view(world_name=world_name or None, character_names=char_names))


@app.post("/api/config")
def post_config():
    """保存后端设置，立即生效（llm 每次请求重读 config.json）。"""
    body = request.get_json(force=True)
    return jsonify(llm.save_config(body))


@app.post("/api/config/profiles")
def create_config_profile():
    """新建命名 LLM 档案：{name, config, set_main?}。重名返回 409。"""
    body = request.get_json(force=True) or {}
    try:
        view = llm.create_profile(
            body.get("name"),
            body.get("config") or {},
            set_main=bool(body.get("set_main", False)),
        )
        return jsonify(view)
    except llm.ConflictError as exc:
        return jsonify({"error": str(exc)}), 409
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.put("/api/config/profiles/<path:name>")
def update_config_profile(name):
    """更新指定命名档案：{config}。"""
    body = request.get_json(force=True) or {}
    cfg_payload = body.get("config") if isinstance(body.get("config"), dict) else body
    try:
        return jsonify(llm.update_profile(name, cfg_payload))
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.delete("/api/config/profiles/<path:name>")
def delete_config_profile(name):
    """删除未使用的命名档案；仅剩 1 个返回 400，使用中返回 409。"""
    try:
        return jsonify(llm.delete_profile(name))
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except llm.ConflictError as exc:
        return jsonify({"error": str(exc)}), 409
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/config/main")
def set_main_config_profile():
    """切换主 LLM 档案：{name}。"""
    body = request.get_json(force=True) or {}
    try:
        return jsonify(llm.set_main_profile(body.get("name")))
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.put("/api/config/entities/<entity_id>")
def put_entity_binding(entity_id):
    """保存指定实体的 LLM 绑定与参数覆写。"""
    body = request.get_json(force=True) or {}
    try:
        return jsonify(llm.set_entity_binding(entity_id, body))
    except KeyError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400


@app.post("/api/config/models")
def fetch_config_models():
    """拉取端点在线可用模型列表（收到脱敏掩码时自动还原原库密钥）。"""
    body = request.get_json(force=True) or {}
    st = llm.load_store()
    profile_name = body.get("profile")
    base_url = body.get("base_url")
    api_key = body.get("api_key")
    if profile_name and profile_name in st["profiles"]:
        p = st["profiles"][profile_name]
        if not base_url:
            base_url = p.get("base_url")
        if api_key is None or api_key == llm.API_KEY_MASK:
            api_key = p.get("api_key")
    elif api_key == llm.API_KEY_MASK:
        api_key = st["profiles"][st["main_profile"]].get("api_key", "")
    try:
        models = llm.list_models(base_url, api_key)
        return jsonify({"ok": True, "models": models, "message": f"获取到 {len(models)} 个可用模型"})
    except Exception as exc:
        return jsonify({"ok": False, "models": [], "error": str(exc), "message": str(exc)})


@app.post("/api/config/test")
def test_config():
    """三模式测连：按实体（支持草稿 override）/ 按档案（支持表单草稿）/ 扁平直测。"""
    body = request.get_json(force=True) or {}
    st = llm.load_store()
    effective_meta = None

    if body.get("entity"):
        eff, meta = llm.resolve_entity_config(
            st,
            entity_id=body.get("entity"),
            binding_override=body.get("override"),
        )
        base_url = eff.get("base_url")
        api_key = eff.get("api_key")
        effective_meta = meta
    elif body.get("profile"):
        pname = str(body.get("profile")).strip()
        base_p = dict(st["profiles"].get(pname) or st["profiles"][st["main_profile"]])
        draft = body.get("config") if isinstance(body.get("config"), dict) else {}
        merged = dict(base_p)
        merged.update(draft)
        norm_p = llm._normalize_profile(merged, existing_api_key=base_p.get("api_key", ""))
        base_url = norm_p.get("base_url")
        api_key = norm_p.get("api_key")
        effective_meta = {
            "profile": pname,
            "model": norm_p.get("model", ""),
            "base_url": base_url,
            "temperature": norm_p.get("temperature"),
            "max_tokens": norm_p.get("max_tokens"),
        }
    else:
        base_url = body.get("base_url")
        api_key = body.get("api_key")
        if api_key == llm.API_KEY_MASK:
            api_key = st["profiles"][st["main_profile"]].get("api_key", "")

    try:
        models = llm.list_models(base_url, api_key)
        msg = f"连接成功，发现 {len(models)} 个模型"
        if effective_meta:
            msg += f"（档案：{effective_meta.get('profile')} · 目标模型：{effective_meta.get('model') or '自动'}）"
        return jsonify({"ok": True, "models": models, "message": msg, "effective": effective_meta})
    except Exception as exc:
        err = str(exc)
        if effective_meta:
            label = effective_meta.get("entity_label") or effective_meta.get("profile") or ""
            err = f"[{label}] {err}"
        return jsonify({"ok": False, "error": err, "message": err, "effective": effective_meta})


@app.get("/api/writer")
def get_writer():
    """执笔写手视图：当前生效值（已回落 + 截断）、上限、出厂默认与模板清单。

    设置页打开时拉这份做回填；保存走 /api/config 的 writer 字段。
    """
    return jsonify(prompter.writer_view())




# ----------------------------------------------------------------------------
# 运行时日志（SSE）：前端「运行时日志」窗订阅，打开时连接、关闭时断开
# ----------------------------------------------------------------------------

@app.get("/api/log/stream")
def log_stream():
    """以 SSE 推送结构化日志。新连入时先回放最近一段缓冲，再实时推送。"""
    def gen():
        q, back = logger.bus.subscribe_with_backlog()
        try:
            for e in back:
                yield "data: " + json.dumps(e, ensure_ascii=False) + "\n\n"
            while True:
                try:
                    e = q.get(timeout=15)
                    yield "data: " + json.dumps(e, ensure_ascii=False) + "\n\n"
                except queue.Empty:
                    yield ": ping\n\n"
        finally:
            logger.bus.unsubscribe(q)
    return Response(stream_with_context(gen()), mimetype="text/event-stream")


# ----------------------------------------------------------------------------
# 多角色沙盘（新接口）
# ----------------------------------------------------------------------------

@app.post("/api/session/new")
def session_new():
    logger.bus.clear()  # 新一轮推演：清空日志缓冲，避免上一轮内容被日志窗回放
    body = request.get_json(force=True)
    all_chars = store.list_characters()
    world_name = (body.get("world") or "").strip()
    # 环境推手不作为角色入场。名册不再由使用者挑选（v2.1.1）：本引擎以「剧本全部角色」
    # 为簿记定义域——关系网、秘密归属、亲缘、短期目标都按名册建账，少一个人就在快照里
    # 留下指向无卡角色的悬空引用（世界书设定点名他、关系基线里有他，prompt 里却没有他的卡）。
    # cast 因此只作兼容入参：必须是该世界的全部角色，传子集直接拒绝并点名缺谁。
    if body.get("cast"):
        cast = body["cast"]
    elif world_name:
        cast = [c for c in all_chars
                if (store.load_card(c).get("world", "") or "").strip() == world_name]
    else:
        cast = list(all_chars)
    # 安全网：去重、剔除不存在的卡，避免在场名单错乱/重复
    cast = [c for c in dict.fromkeys(cast) if c in all_chars]
    if not cast:
        logger.warn("session", "开局失败：该世界下没有可登场的角色")
        return jsonify({"error": "该世界下没有可登场的角色，请先到「剧本库」添加"}), 400
    # 世界名未显式传时回退到首个角色的 world（向后兼容旧调用方）。
    # 卡未声明 world 时为空名，语义为「无世界书」（不播种秘密、不注入 lore）。
    if not world_name:
        world_name = (store.load_card(cast[0]).get("world", "") or "").strip()
    if world_name and world_name not in store.list_worlds():
        logger.warn("session", "开局失败：世界不存在 " + repr(world_name))
        return jsonify({"error": f"世界不存在：{world_name}"}), 400
    # 一致性校验：所选世界的角色名单里不应混进别的世界的卡。后端只兜底拦截
    # （防止前端列表陈旧导致跨世界混场），不替前端自动纠正——静默纠正会让玩家
    # 以为自己选的角色在局里。
    alien = [c for c in cast
             if (store.load_card(c).get("world", "") or "").strip() != world_name]
    if world_name and alien:
        logger.warn("session", "开局失败：跨世界角色混入 " + "、".join(alien))
        return jsonify({
            "error": "所选角色不属于该世界，请刷新后重选：" + "、".join(alien)
        }), 400
    # 名册完整性（v2.1.1）：cast 只能是该世界的全部角色。多出来的已在上面按「跨世界」
    # 拦掉，这里只剩「缺人」。不静默补齐——补齐会让调用方以为自己的选择生效了，而实际
    # 上场的是别人；宁可报错让它改。
    expected = [c for c in all_chars
                if (store.load_card(c).get("world", "") or "").strip() == world_name]
    missing = [c for c in expected if c not in cast]
    if missing:
        logger.warn("session", "开局失败：名册不完整，缺少 " + "、".join(missing))
        return jsonify({
            "error": "本引擎要求该剧本全部角色登场（不支持部分登场），缺少："
                     + "、".join(missing)
        }), 400
    scene_raw = body.get("scene", "")
    # 把玩家混写的「傍晚，公寓的客厅」拆成 (place, time)：时间词进 time、地点进 place。
    # 旧实现整体塞进 place、time 恒空，时间锚丢失后正文只能靠世界书反向脑补时间
    # （一次真实事故）。拆分后前端「场景：{place}（{time}）」展示保持不变。
    scene_place, scene_time = scene.parse_initial_scene(scene_raw)
    try:
        sid = memory.new(cast, scene_place=scene_place, world_name=world_name,
                         scene_time=scene_time)
    except Exception as exc:
        logger.error("session", "创建会话失败：" + repr(exc))
        return jsonify({"error": str(exc)}), 500
    snap_present = memory.load(sid).get("present", [])
    logger.info("session", "开启新会话：" + sid + " ｜ 在场 " + "、".join(snap_present)
                + " ｜ 世界 " + world_name
                + (" ｜ 地点 " + scene_place if scene_place else "")
                + (" ｜ 时间 " + scene_time if scene_time else ""))
    # 会话保留策略：只保留最近 MAX_KEPT_SESSIONS 条，超出自动删除。
    # 放在路由层而非 memory.new：测试直接调 memory.new 且操作真实 data/sessions，
    # 放进 new 会在跑测试时误删存量真实会话（见 memory.prune_sessions 注释）。
    removed = memory.prune_sessions()
    if removed:
        logger.info("session", "会话保留策略：已自动删除 " + str(removed)
                    + " 条超出上限的历史会话（仅保留最近 "
                    + str(memory.MAX_KEPT_SESSIONS) + " 条）")
    # 关系网：角色卡手填 relations 为权威基线（已在 memory.new 播种）。
    # 缺口推断：任一在场角色在基线中完全无关系边即调用纪官补全（见 director.fill_relation_gaps）。
    # 推断只补缺：卡片手填的关系优先，LLM 不得覆盖；手填齐全则零 LLM 开销。
    snap = memory.load(sid)
    gap_chars = director.fill_relation_gaps(snap)
    if gap_chars:
        memory.save(sid, snap)
        logger.info("director",
            "缺口推断补全关系网（" + "、".join(gap_chars) + " 缺边）")
    else:
        logger.info("director", "关系基线已齐全，跳过 LLM 推断")
    # 称呼速查：关系只说明「是什么关系」，称呼才决定正文里怎么开口叫人。
    # 开新会话时推导一次即固化（称呼比关系稳定，随演化反复改写反而出戏）。
    addr = director.init_address(snap)
    if addr:
        memory.save(sid, snap)
        logger.info("director", "已生成称呼速查表（" + str(len(addr)) + " 条）")
    else:
        logger.info("director", "称呼推导未产出，本轮推演不启用称呼约束")
    logger.success("session", "会话就绪：" + sid)
    # 同 /api/snapshot：走玩家视图投影，不把秘密真相与内部字段发给前端。
    return jsonify({"session": sid,
                    "snapshot": player_view(memory.load(sid),
                                            debug=request.args.get("debug") in ("1", "true", "yes"))})


@app.get("/api/snapshot")
def get_snapshot():
    sid = request.args.get("session")
    snap = memory.load(sid) if sid else None
    # 玩家视图：秘密真相/压力/命中词、冻结基准、称呼表等内部字段不外发（见 player_view）。
    # ?debug=1 返回完整快照供排障。
    debug = request.args.get("debug") in ("1", "true", "yes")
    return jsonify(player_view(snap, debug=debug))


@app.get("/api/sessions")
def list_sessions_route():
    """列举全部会话（玩家侧"剧本管理"入口）：返回 id / 在场 / 场景 / 回合 / 状态。"""
    return jsonify(memory.list_sessions())


@app.delete("/api/session/<sid>")
def delete_session_route(sid):
    """删除一局会话（玩家放弃当前剧本）。不存在返回 404。"""
    if memory.delete_session(sid):
        return jsonify({"deleted": sid})
    return jsonify({"error": "会话不存在"}), 404


@app.get("/api/session/<sid>/chat")
def session_chat_route(sid):
    """返回某局会话的聊天历史（继续剧本时前端渲染旧对话）。不存在返回 404。"""
    if not (memory.SESS_DIR / sid).exists():
        return jsonify({"error": "会话不存在"}), 404
    return jsonify(memory.load_chat(sid))


@app.post("/api/act")
def act():
    body = request.get_json(force=True)
    sid = body.get("session")
    directive = (body.get("input") or "").strip()   # 环境推手注入的扰动指令
    try:
        snap = memory.load(sid)
    except Exception as exc:
        logger.error("error", "读取会话失败：" + repr(exc))
        return jsonify({"error": str(exc)}), 500
    if not snap:
        logger.warn("session", "指令发往不存在的会话：" + str(sid))
        return jsonify({"error": "会话不存在"}), 404

    logger.info("session", "收到导演扰动：" + (directive or "（无，自然推演）"))
    try:
        # 场景解析：生成前先决定，使新场景/天气进入提示词（纯规则，不调模型）
        scene_changed, scene_prop = scene.resolve(snap, directive)
        memory.save(sid, snap)
        present = snap["present"]                  # 全部为 NPC，环境推手不在场
        cards_present = {c: store.load_card(c) for c in present}

        # 导演简报（含秘密状态更新、回合数）
        brief, snap = director.brief(sid, directive)
        logger.info("director", "导演简报：回合 R" + str(brief["round"])
                    + (" ｜ 新揭露秘密：" + "、".join(brief["revealed_secrets"]) if brief["revealed_secrets"] else "")
                    + (" ｜ 激活旧账 " + str(len(brief["active_consequences"])) + " 条" if brief["active_consequences"] else ""))

        if scene_changed and scene_prop:
            logger.info("scene", "场景按指令更新：" + (scene_prop.get("reason", "") or "已更新"))
        else:
            logger.debug("scene", "指令未明说场景变化，沿用当前场景")

        # 世界书：角色脑阶段按各自可见语料独立扫描；写手只提取 demo 写法示范，不再重复投喂全量世界书
        world_name = cards_present[present[0]].get("world", "") if present else ""
        entries = store.load_world(world_name)
        rd_now = brief["round"]
        demo_hits = [
            e for e in entries
            if e.get("enabled", True) and e.get("demo") and not (e.get("first_round") and rd_now > 1)
        ]
        before_hits = []
        after_hits = []

        history = memory.load_chat(sid)
    except Exception as exc:
        logger.error("error", "生成流程准备阶段异常：" + repr(exc))
        return jsonify({"error": str(exc)}), 500

    narrator_eff, narrator_meta = llm.resolve_entity_config(entity_id="narrator")

    def _resolve(name, raw):
        v = raw if raw is not None else narrator_eff.get(name)
        if v is None:
            v = llm.setting(name)
        return v if v is not None else llm.DEFAULTS[name]

    params = {
        "temperature": float(_resolve("temperature", body.get("temperature"))),
        "top_p": float(_resolve("top_p", body.get("top_p"))),
        "top_k": int(_resolve("top_k", body.get("top_k"))),
        "max_tokens": int(_resolve("max_tokens", body.get("max_tokens"))),
    }

    def events():
        model = narrator_meta.get("model") or llm.setting("model")
        profile_name = narrator_meta.get("profile") or llm.DEFAULT_PROFILE_NAME
        logger.info("model", f"远程模型开始生成（{profile_name} · {model}）…")
        yield "data: " + json.dumps({
            "meta": {
                "entity_id": "narrator",
                "entity_label": narrator_meta.get("entity_label", "主叙事写手"),
                "profile": profile_name,
                "model": model,
                "inherited": bool(narrator_meta.get("inherited", True)),
            }
        }, ensure_ascii=False) + "\n\n"

        def _generate_once(cur_params, box, msgs, stats):
            """单次流式生成，逐块回传；全文累积进 box["text"]，插桩数据进 stats。

            box 是普通字典而非字符串容器：除了正文，还要回报「这一轮是流断了还是
            正文被闸清空」。两者若都表现成空串，调用方就分不清该终止还是该重试——
            思考闸把整轮吞掉时正文正是空串，那种情况必须走重试，不是静默收场。

            `msgs` 必须由调用方显式传入，不许靠闭包读外层的 `messages`。
            教训（2026-11-11 实踩过的坑，事后已固化成护栏）：想在 events() 内换一份
            提示词而写成 `messages = _assemble(...)`，Python 就按「本函数有赋值」把
            messages 判成 events() 的局部变量，外层 generate() 的同名变量被遮蔽；
            _generate_once 读的是 events() 那个还没绑定的格子，首轮生成直接抛
            NameError: cannot access free variable 'messages'，整条生成回路不可用，
            而只调 prompter + llm.complete 的探针根本看不见它。参数化之后此路不通。
            """
            reply_text = []
            first = True
            try:
                for chunk in llm.stream(msgs, stats=stats, entity_id="narrator", **cur_params):
                    if first:
                        first = False
                        logger.success("model", "首 token 已到达，模型正在输出…")
                        yield "data: " + json.dumps({"status": "生成中…"}, ensure_ascii=False) + "\n\n"
                    reply_text.append(chunk)
                    yield "data: " + json.dumps({"delta": chunk}, ensure_ascii=False) + "\n\n"
            except Exception as exc:
                logger.error("model", "模型流异常：" + repr(exc))
                yield "data: " + json.dumps({"error": str(exc)}, ensure_ascii=False) + "\n\n"
                box["failed"] = True
                return
            box["text"] = "".join(reply_text)

        # 复读检测用的历史正文（不含本轮，因尚未落盘）
        history_texts = [m.get("content", "") for m in history if m.get("role") == "assistant"]

        # ---- 阶段一：真实多脑分场博弈（跨分场物理隔离 + 同分场内序贯接话） ----
        round_results = []
        for mb_ev in multi_brain.run_multi_brain_round(
            sid=sid,
            snap=snap,
            cards_present=cards_present,
            world_entries=entries,
            directive=directive,
            active_consequences=brief.get("active_consequences") or [],
        ):
            ev_type = mb_ev.get("type")
            if ev_type == "entity_start":
                label = f"[思考中] {mb_ev['char']}（{mb_ev.get('profile') or ''} · {mb_ev.get('model') or ''}）"
                yield "data: " + json.dumps({"entity_start": mb_ev, "status": label}, ensure_ascii=False) + "\n\n"
            elif ev_type == "entity_done":
                yield "data: " + json.dumps({"entity_done": mb_ev}, ensure_ascii=False) + "\n\n"
            elif ev_type == "round_settled":
                round_results = mb_ev.get("results") or []
                yield "data: " + json.dumps({
                    "turn_settled": True,
                    "snapshot": player_view(snap),
                    "status": "角色决策完成，写手正在渲染正文…",
                }, ensure_ascii=False) + "\n\n"

        # ---- 阶段二：忠实写手流式散文渲染 ----
        def _assemble_narrator(retry_hint=None):
            return prompter.build_multi_brain_narrator(
                snap,
                round_results,
                before_hits,
                directive=directive,
                history=history,
                after_hits=after_hits,
                demo_hits=demo_hits,
                retry_hint=retry_hint,
            )

        active = _assemble_narrator()
        tok = sum(prompter.count_tokens(m.get("content", "")) for m in active)
        prompt_ann = {}
        if before_hits and active:
            prompt_ann[0] = "世界书·before"
        for i, m in enumerate(active):
            if "【世界设定·当前环境】" in (m.get("content") or ""):
                prompt_ann[i] = "世界书·after"
        logger.info("prompt", "组装忠实写手提示词：" + str(len(active)) + " 段 ｜ 约 " + str(tok) + " token"
                    + "（角色行动 " + str(len(round_results)) + " 条 ｜ 历史 " + str(len(history)) + "）",
                    meta={"full": {"messages": active, "annotations": prompt_ann}})
        attempt = 0
        full = ""
        while True:
            box = {"text": "", "failed": False}
            gen_stats = {}
            for item in _generate_once(params, box, active, gen_stats):
                yield item
            if box["failed"]:
                return
            raw = box["text"]
            logger.info("model", "模型输出完成，共 " + str(len(raw)) + " 字" + _usage_note(gen_stats))
            if gen_stats.get("think_stripped"):
                logger.warn("model", "思考闸：拦下 " + str(gen_stats["think_stripped"])
                            + " 个思考块" + ("，且流结束时仍停在块内（正文被切在思考里）"
                                             if gen_stats.get("think_truncated") else ""))
            cleaned = narrative_clean.clean_narrative(raw)
            if cleaned and not narrative_clean.is_refusal(cleaned):
                full = cleaned
                break
            attempt += 1
            if cleaned:
                reason = "模型整条拒绝应答"
            elif gen_stats.get("think_truncated"):
                reason = "整轮内容都被思考闸吞掉（流结束时仍停在思考块内）"
            else:
                reason = "模型正文经净身后为空"
            if attempt > REFUSAL_RETRY:
                logger.error("model", reason + "：连续 " + str(attempt)
                             + " 次未产出正文，本回合不落盘：" + re.sub(r"\s+", " ", raw)[:80])
                yield "data: " + json.dumps(
                    {"error": reason + "，已重试 " + str(REFUSAL_RETRY)
                     + " 次仍未产出正文。本回合未写入剧本，可调整导演指令、角色设定或更换模型后再次注入。"},
                    ensure_ascii=False) + "\n\n"
                return
            logger.warn("model", reason + "：自动重试（第 " + str(attempt) + "/"
                        + str(REFUSAL_RETRY) + " 次）：" + re.sub(r"\s+", " ", raw)[:80])
            yield "data: " + json.dumps(
                {"status": "模型本轮未交付正文，正在重试（第 " + str(attempt) + " 次）…"},
                ensure_ascii=False) + "\n\n"
            head = re.sub(r"\s+", " ", raw)[:120]
            active = _assemble_narrator(
                "上一版没有交付正文，原因：" + reason + "。"
                + ("上一版的开头是：" + head + "\n" if head else "上一版没有可见正文。\n")
                + "这一版直接忠实描写本轮各分场真实发生的行动与台词：不要前言，不要拒绝，不要解释。")

        # 复读检测：只检测、只报告，不重写（2026-11-08 引擎瘦身）
        # 旧版命中即「温度减半 + 追加反照抄约束」整段重生成：那是把作者已经看到的戏丢掉重来。
        # 一次真实会话里第一版本是正常戏，重生成的第二版回卷历史 0.815，用户看到的反而是差的一版
        # （为此还专门长出一套「择优保留」机制去兜重生成自己的坑）。
        # 现在检测仍跑（成本恒定），命中就在运行时日志报警，要不要重写由导演指令决定。
        # 口径变更（随拒答重试回路一并收口）：检测对象由「净身前原始输出」改为「净身后正文」——
        # 与落盘内容同源，重试后的最终版本才会被检测。
        is_repeat, overlap, kind = director.detect_narrative_repeat(full, history_texts)
        if is_repeat:
            logger.warn("model", "复读检测命中（" + (kind or "?") + "，重叠率 "
                        + str(round(overlap, 3)) + "）：本轮正文照常保留，需要重写请用导演指令再来一轮")
        else:
            logger.info("model", "复读检测通过（最大重叠率 " + str(round(overlap, 3)) + "）")

        # 台词校验：只剥「有名有姓但不属于本局名册」的角色台词块（串剧本/幽灵角色）。
        # 按镜头焦点裁剪正文的行为已撤（2026-11-08）：焦点本身只由「指令里有没有
        # 这个名字字符串」决定，裁剪却会真删正文——被删的角色既没戏也没进任何记账，
        # 事后连「他被删了」都无从知道。谁该有戏交给 [本轮场面] 的分场约束与导演指令。
        full, present_violation = director.validate_present(
            full, present, store.list_characters())
        if present_violation:
            logger.warn("model", "台词校验：剥离了名册外的台词块（已自动清洗）")
        else:
            logger.info("model", "台词校验通过")
        # 临时群演（aux）机制已废除（v0.30.0）：临时角色交还 LLM 与使用者自主管理，
        # 引擎不再登记、追踪或确保其生命周期；未入册的名字在 validate_present
        # 中当叙述行保留，不会被剥离。
        # 注：原始 token 已实时流式回传，此处不再回吐整段以免重复；
        # 校验后的 canonical 文本经末尾 done.reply 回传，前端据此对齐（极少剥离时无缝修正）。

        # 状态簿记回写：秘密知情变化 / 人物位置 / 物件现状落回快照。
        # 纪官是非流式 LLM 调用，耗时与正文相当；在进入前先回一条「同步中」状态，
        # 让前端把输入框显式切到「后台同步」提示，避免玩家误以为可输入下一回合。
        yield "data: " + json.dumps({"status": "正在同步本回合状态…"}, ensure_ascii=False) + "\n\n"
        director.reflect(sid, full, directive)

        # v0.17.4：正文落盘（append_chat）从 reflect 之前挪到之后，收口「一轮推演」的
        # 事务边界。旧顺序是「先 append_chat 正文、再 reflect 回写状态」——若进程在两者
        # 之间被杀，会出现 chat 有正文、snapshot 状态停在上一轮的不一致（正文推进了、
        # 关系/秘密/行动全没记账，且状态丢失不可逆）。新顺序让「状态先落、正文后落」：
        # 最坏是正文丢了（可重生成），不再丢不可逆的推演状态。reflect 只用内存 full
        # 做举证核验，不读 chat 文件，故顺序调整无副作用。
        memory.append_chat(sid, {"role": "user", "content": "【导演指令】" + directive})
        memory.append_chat(sid, {"role": "assistant", "content": full})

        snap_now = memory.load(sid)
        # 只有真正揭开的秘密（暴露/已公开）才算数；「起疑」仍是隐藏态（v0.26.0 四态）。
        exposed = [s for s in snap_now.get("secrets", [])
                   if s.get("state") in ("暴露", "已公开", "全曝光")]
        logger.info("director", "状态回写完成：位置 " + str(len(snap_now.get("locations", {}))) + " 条"
                    + " ｜ 现状 " + str(len(snap_now.get("states", {}))) + " 条"
                    + " ｜ 已暴露秘密 " + str(len(exposed)) + " 条")

        # 结局判定（软指引，非强制）：命中终局条件则向客户端提议是否终结当前会话
        candidate = ending.evaluate(snap_now, snap_now.get("ending_dismissed_reasons"))
        snap_now["ending_last_reasons"] = (candidate or {}).get("reasons", [])
        memory.save(sid, snap_now)
        if candidate:
            logger.info("ending", "命中终局条件：" + "、".join(candidate["labels"])
                        + " ｜ 已向客户端提议是否终结")
        else:
            logger.debug("ending", "未命中终局条件，继续推演")

        yield "data: " + json.dumps({
            "done": True,
            "reply": full,
            "present_violation": present_violation,
            "scene_change": _scene_change_payload(scene_changed, scene_prop, snap)
                            if scene_changed else None,
            "ending_candidate": candidate,
            "snapshot": snap_now,
        }, ensure_ascii=False) + "\n\n"
        logger.success("system", "本轮推演完成（R" + str(brief["round"]) + "）")

    return Response(stream_with_context(events()), mimetype="text/event-stream")


@app.post("/api/ending/dismiss")
def ending_dismiss():
    """用户点"继续探索"：把当前命中的终局条件记入快照，后续除非出现新条件不再弹提示。"""
    body = request.get_json(force=True)
    sid = body.get("session")
    snap = memory.load(sid) if sid else None
    if not snap:
        return jsonify({"error": "会话不存在"}), 404
    ending.mark_dismissed(snap, snap.get("ending_last_reasons", []))
    memory.save(sid, snap)
    logger.info("ending", "用户选择继续探索，已抑制终局提示（新条件出现前不再弹出）")
    return jsonify({"ok": True})


@app.post("/api/end")
def end_session():
    """终结当前会话：基于世界最终状态与对话生成剧本总结（非流式），并导出 markdown 存档。

    软指引的一部分：引擎不主动终结，仅在用户显式选择"终结剧本"（手动按钮或终局提示）时调用。
    """
    body = request.get_json(force=True)
    sid = body.get("session")
    snap = memory.load(sid) if sid else None
    if not snap:
        return jsonify({"error": "会话不存在"}), 404
    history = memory.load_chat(sid)
    try:
        messages = prompter.build_summary(snap, history)
        summary = llm.complete(messages, max_tokens=900, temperature=0.7, timeout=120,
                               entity_id="narrator")
    except Exception as exc:
        logger.error("ending", "总结生成失败：" + repr(exc))
        return jsonify({"error": str(exc)}), 500

    # 导出 markdown 存档（玩家侧可下载/留档；不影响会话删除）
    exported = False
    try:
        out = memory.SESS_DIR / sid / "summary.md"
        out.write_text("# 剧本总结\n\n" + summary.strip() + "\n", encoding="utf-8")
        exported = True
    except Exception as exc:
        logger.warn("ending", "总结 markdown 导出失败（不影响返回）：" + repr(exc))

    logger.success("ending", "会话 " + sid + " 已生成剧本总结（" + str(len(summary)) + " 字"
                            + (" ｜ 已导出 summary.md" if exported else "") + "）")
    return jsonify({
        "summary": summary,
        "exported": exported,
        "present": snap.get("present", []),
        "round": (snap.get("scene") or {}).get("round", 0),
    })


if __name__ == "__main__":
    app.run(host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "5000")),
            debug=os.getenv("FLASK_DEBUG", "0") == "1")
