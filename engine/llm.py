"""后端适配：只支持 OpenAI 兼容协议一种，其余协议（Claude / Ollama / Kobold）全部砍掉。

如果以后要接别的，只需替换 stream() 的实现，上层 prompter 和 app 都不用动。

配置优先级：调用参数 > 环境变量 > data/config.json > 代码默认值。
改 data/config.json 不需要重启服务，每次请求都会重新读。
"""

import json
import os
import threading
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlparse

import requests

CONFIG_FILE = Path(__file__).parent / "data" / "config.json"

_STORE_LOCK = threading.RLock()
_ENDPOINT_LOCKS = {}
_ENDPOINT_LOCKS_GUARD = threading.Lock()
_ORIG_REQUESTS_POST = requests.post
_ORIG_REQUESTS_GET = requests.get

DEFAULT_PROFILE_NAME = "默认"
MAX_PROFILE_NAME_LEN = 40
API_KEY_MASK = "••••••••"


class ConflictError(ValueError):
    """资源冲突（重名或使用中锁定，对应 HTTP 409）。"""


# 固定职能实体清单（精简为 3 个高频核心槽位，降低配置心智负担）
ENTITY_SPECS = [
    {
        "id": "narrator",
        "label": "主叙事写手",
        "desc": "每轮群像小说体散文渲染与收官总结（建议强文笔模型，max_tokens >= 4096）",
        "recommended": {"temperature": 0.9, "max_tokens": 4096, "think": "auto"},
    },
    {
        "id": "character_default",
        "label": "角色通用默认",
        "desc": "所有剧本角色的默认决策脑（换新剧本自动继承，无需逐个重配；建议高速模型、关闭思考）",
        "recommended": {"temperature": 0.8, "max_tokens": 512, "think": "off"},
    },
    {
        "id": "chronicler",
        "label": "结构化记账与工具",
        "desc": "幕后纪官簿记、开局称呼推导与剧本一键提炼（建议低温稳定模型，关闭思考）",
        "recommended": {"temperature": 0.25, "max_tokens": 2048, "think": "off"},
    },
]
ENTITY_LABELS = {s["id"]: s["label"] for s in ENTITY_SPECS}


def char_entity_id(world_name, char_name):
    """生成带剧本命名空间的角色实体 ID，防止多剧本同名角色互相覆盖绑定。"""
    w = str(world_name or "default").strip() or "default"
    c = str(char_name or "").strip()
    return f"char:{w}:{c}"


def entity_display_label(entity_id):
    """返回人类可读的实体展示名（全局职能名或角色名）。"""
    if not entity_id:
        return "主 LLM"
    if entity_id in ENTITY_LABELS:
        return ENTITY_LABELS[entity_id]
    s = str(entity_id)
    if s.startswith("char:"):
        parts = s.split(":", 2)
        if len(parts) == 3 and parts[2]:
            return f"角色·{parts[2]}（{parts[1]}）"
    return s

_PROFILE_FIELDS = (
    "base_url", "api_key", "model", "max_tokens", "temperature",
    "top_p", "top_k", "min_p", "frequency_penalty", "presence_penalty",
    "enable_thinking",
)

DEFAULTS = {
    "base_url": "http://127.0.0.1:1234/v1",
    "api_key": "sk-local",
    "model": "local",
    "max_tokens": 4096,
    # 出厂默认温度：由 0.85 上调至 1.0（实测对长输出创意/多样性更友好）。
    # 「恢复默认」按钮回填的就是这里，故出厂值以本表为唯一真相源。
    "temperature": 1.0,
    "top_p": 0.95,
    # top_k：由 40 下调至 20——部分 OpenAI 兼容后端只接受 top_k ∈ [0,20]，40 会被 400 拒绝。
    # 20 对 llama.cpp 等后端同样安全。
    # 「恢复默认采样参数」按钮回填的就是本表，故出厂值以本表为唯一真相源。
    "top_k": 20,
    # min_p：动态截断——先按概率排序，只保留「概率 ≥ min_p × 最高概率」的候选。
    # 比固定 top_p 更抗长输出退化：top_p 是绝对阈值，遇到分布尖锐的 token 序列
    # 会放行过多候选（实测本地 27B 在 temperature=1.0 下有 30% 概率输出中途
    # 语义坍缩——「不可+动词」机械接龙后吐 EOS 收尾，表现为正文断在半句）。
    # 0.02 是 llama.cpp 自身缺省值，属保守档；0.05 以上会明显压缩随机性。
    "min_p": 0.02,
    # 重复惩罚：抑制长输出末尾的 n-gram 回卷（同一段剧情被整段重发）。
    #
    # ★ 泛用性决策（v0.22.x，2026-10-12）：默认改用 OpenAI 官方标准字段
    #   frequency_penalty / presence_penalty，而非 llama.cpp 私有的 repeat_penalty。
    #   理由：frequency/presence 是 OpenAI Chat Completions 官方字段，所有自称
    #   「OpenAI 兼容」的后端都有义务实现（vLLM / SGLang /
    #   OpenAI 官方 / llama.cpp 的 OpenAI 兼容层）。而 repeat_penalty 只有
    #   llama.cpp 系认，其余后端会静默忽略（部分后端甚至返回 200 但完全无视，
    #   见 2026-10-12 复读根因排查），等于零防护。
    #
    #   frequency_penalty 语义：按 token 在「已生成内容」中的出现频次惩罚，频次越高
    #   惩罚越重，直接抑制「整段重复」与「句式回卷」。0.3 为保守档——能压住复读，
    #   又不至于把角色名、场景词这类「合理重复」压到断句（实测 1.5 起会提前收尾、
    #   2.0 直接空输出，故切不可取高值）。
    "frequency_penalty": 0.3,
    # presence_penalty：按 token「是否出现过」惩罚（出现即罚，与频次无关）。
    # 用于抑制「同一句话换个说法再写一遍」的变体复读。0.0 为中性；此处取 0.0
    # 表示默认不启用，仅暴露给前端，由用户按剧本需要自行上调。
    "presence_penalty": 0.0,
    # 以下 repeat_* 保留仅作 llama.cpp 特化后备（标准字段被 4xx 时降级使用）。
    # 语义：1.0 = 不惩罚；repeat_last_n 只对最近 N token 生效。
    "repeat_penalty": 1.1,
    "repeat_last_n": 256,
    "enable_thinking": False,
    "saved_models": [],
}


# 刚部署（config.json 无 providers 字段）时默认空列表，
# 由用户在前端自行新增 / 管理 LLM 提供商（见「模型与生成」组）。
DEFAULT_PROVIDERS = []


def _clean_providers(raw):
    """把前端传来的 providers 归一化为可持久化的列表，剔除非法/重复项。"""
    if not isinstance(raw, (list, tuple)):
        return []
    clean, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        clean.append({
            "key": key,
            "name": str(item.get("name") or key),
            "base_url": str(item.get("base_url") or ""),
            "api_key": str(item.get("api_key") or ""),
            "model": str(item.get("model") or ""),
        })
    return clean


def _is_local_url(url):
    """判断 URL 是否指向本机地址（自动绕过系统代理，防 502 劫持）。"""
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    return (
        host in ("localhost", "::1", "0.0.0.0")
        or host.startswith("127.")
        or host.startswith("0.")
    )


def _http_get(url, **kwargs):
    """带本地代理绕过的 GET（兼容测试 monkeypatch requests.get）。"""
    if _is_local_url(url) and requests.get is _ORIG_REQUESTS_GET:
        with requests.Session() as sess:
            sess.trust_env = False
            return sess.get(url, **kwargs)
    return requests.get(url, **kwargs)


def _http_post(url, **kwargs):
    """带本地代理绕过的 POST（兼容测试 monkeypatch requests.post）。"""
    if _is_local_url(url) and requests.post is _ORIG_REQUESTS_POST:
        sess = requests.Session()
        sess.trust_env = False
        return sess.post(url, **kwargs)
    return requests.post(url, **kwargs)


def local_endpoint_lock(base_url):
    """单槽位本地推理引擎串行锁：非本地 URL 返回无开销空上下文。"""
    if not _is_local_url(base_url):
        return nullcontext()
    key = str(base_url or "").strip().rstrip("/").lower()
    with _ENDPOINT_LOCKS_GUARD:
        lock = _ENDPOINT_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _ENDPOINT_LOCKS[key] = lock
        return lock


def _file_config():
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _clamp(val, lo, hi):
    return max(lo, min(hi, val))


def _normalize_profile(raw, existing_api_key=""):
    """把单个档案 dict 规范化为完整连接与默认生成参数。"""
    src = raw if isinstance(raw, dict) else {}
    api_key = src.get("api_key")
    if api_key == API_KEY_MASK:
        api_key = existing_api_key
    elif api_key is None:
        api_key = DEFAULTS["api_key"]
    else:
        api_key = str(api_key)

    return {
        "base_url": str(src.get("base_url") if src.get("base_url") is not None else DEFAULTS["base_url"]).strip(),
        "api_key": api_key,
        "model": str(src.get("model") if src.get("model") is not None else DEFAULTS["model"]).strip(),
        "max_tokens": int(_clamp(_num(src.get("max_tokens"), "max_tokens", int), 1, 131072)),
        "temperature": float(_clamp(_num(src.get("temperature"), "temperature", float), 0.0, 2.0)),
        "top_p": float(_clamp(_num(src.get("top_p"), "top_p", float), 0.0, 1.0)),
        "top_k": int(_clamp(_num(src.get("top_k"), "top_k", int), 0, 1000)),
        "min_p": float(_clamp(_num(src.get("min_p"), "min_p", float), 0.0, 1.0)),
        "frequency_penalty": float(_clamp(_num(src.get("frequency_penalty"), "frequency_penalty", float), -2.0, 2.0)),
        "presence_penalty": float(_clamp(_num(src.get("presence_penalty"), "presence_penalty", float), -2.0, 2.0)),
        "enable_thinking": bool(src.get("enable_thinking", DEFAULTS["enable_thinking"])),
    }


def _normalize_opt_float(val, lo, hi):
    if val is None or val == "":
        return None
    try:
        return float(_clamp(float(val), lo, hi))
    except (TypeError, ValueError):
        return None


def _normalize_opt_int(val, lo, hi):
    if val is None or val == "":
        return None
    try:
        return int(_clamp(int(val), lo, hi))
    except (TypeError, ValueError):
        return None


def _normalize_opt_think(val):
    if val is None or val == "":
        return None
    s = str(val).strip().lower()
    return s if s in ("auto", "on", "off") else None


def _normalize_binding(raw, main_name):
    src = raw if isinstance(raw, dict) else {}
    same_llm = bool(src.get("same_llm", True))
    profile = str(src.get("profile") or main_name).strip() or main_name
    return {
        "same_llm": same_llm,
        "profile": profile,
        "temperature": _normalize_opt_float(src.get("temperature"), 0.0, 2.0),
        "max_tokens": _normalize_opt_int(src.get("max_tokens"), 1, 131072),
        "think": _normalize_opt_think(src.get("think")),
    }


def _normalize_store(raw):
    """将磁盘原始配置（含旧版扁平配置）规范化为 Schema v2 store。"""
    src = dict(raw) if isinstance(raw, dict) else {}
    raw_profiles = src.get("profiles")
    profiles = {}
    if isinstance(raw_profiles, dict) and raw_profiles:
        for name, pcfg in raw_profiles.items():
            clean_name = str(name or "").strip()[:MAX_PROFILE_NAME_LEN]
            if not clean_name:
                continue
            profiles[clean_name] = _normalize_profile(pcfg)
    if not profiles:
        profiles[DEFAULT_PROFILE_NAME] = _normalize_profile(src)

    # 无缝衔接原有「模型与生成」提供商清单：把带 base_url 的 provider 自动同步为可选档案
    if isinstance(src.get("providers"), list):
        main_fallback = next(iter(profiles.values()))
        for prov in src["providers"]:
            if not isinstance(prov, dict):
                continue
            pname = str(prov.get("name") or prov.get("key") or "").strip()[:MAX_PROFILE_NAME_LEN]
            purl = str(prov.get("base_url") or "").strip()
            if not pname or not purl:
                continue
            if pname not in profiles:
                merged = dict(main_fallback)
                merged["base_url"] = purl
                merged["api_key"] = str(prov.get("api_key") or "")
                if str(prov.get("model") or "").strip():
                    merged["model"] = str(prov.get("model") or "").strip()
                profiles[pname] = _normalize_profile(merged)

    main_name = str(src.get("main_profile") or "").strip()
    if main_name not in profiles:
        main_name = next(iter(profiles))

    raw_entities = src.get("entities")
    entities = {}
    if isinstance(raw_entities, dict):
        for eid, b in raw_entities.items():
            clean_id = str(eid or "").strip()
            if not clean_id:
                continue
            entities[clean_id] = _normalize_binding(b, main_name)

    store = {
        "version": 2,
        "main_profile": main_name,
        "profiles": profiles,
        "entities": entities,
    }
    for extra in ("writer", "saved_models", "providers"):
        if extra in src:
            store[extra] = src[extra]
    return store


def load_store():
    """读取并规范化 Schema v2 配置仓库（线程安全，兼容旧版扁平配置）。"""
    with _STORE_LOCK:
        return _normalize_store(_file_config())


def save_store(store):
    """规范化写入 Schema v2 配置仓库，同时在顶层镜像主档案字段以向下兼容。"""
    with _STORE_LOCK:
        norm = _normalize_store(store)
        main_cfg = dict(norm["profiles"][norm["main_profile"]])
        out = dict(main_cfg)
        out["version"] = 2
        out["main_profile"] = norm["main_profile"]
        out["profiles"] = norm["profiles"]
        out["entities"] = norm["entities"]
        for extra in ("writer", "saved_models", "providers"):
            if extra in norm:
                out[extra] = norm[extra]
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return norm


def compute_usage(store):
    """计算每个档案被谁占用：包含「主 LLM」以及独立绑定的实体。"""
    norm = _normalize_store(store)
    usage = {name: [] for name in norm["profiles"]}
    main_name = norm["main_profile"]
    if main_name in usage:
        usage[main_name].append("主 LLM")
    for eid, b in norm["entities"].items():
        if not b.get("same_llm", True):
            pname = b.get("profile")
            if pname in usage:
                usage[pname].append(entity_display_label(eid))
    return usage


def _validate_profile_name(name):
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("档案名称不能为空")
    if len(clean) > MAX_PROFILE_NAME_LEN:
        raise ValueError(f"档案名称不能超过 {MAX_PROFILE_NAME_LEN} 个字符")
    return clean


def create_profile(name, config, set_main=False):
    """新建命名档案：重名直接抛 ConflictError (HTTP 409)。"""
    clean = _validate_profile_name(name)
    with _STORE_LOCK:
        store = load_store()
        if clean in store["profiles"]:
            raise ConflictError(f"档案「{clean}」已存在，请更换名称或选择更新已有档案")
        store["profiles"][clean] = _normalize_profile(config)
        if set_main:
            store["main_profile"] = clean
        save_store(store)
        return config_view()


def update_profile(name, config):
    """更新指定命名档案；不存在抛 KeyError (HTTP 404)。"""
    clean = _validate_profile_name(name)
    with _STORE_LOCK:
        store = load_store()
        if clean not in store["profiles"]:
            raise KeyError(f"档案「{clean}」不存在")
        old_key = store["profiles"][clean].get("api_key", "")
        merged = dict(store["profiles"][clean])
        if isinstance(config, dict):
            merged.update(config)
        store["profiles"][clean] = _normalize_profile(merged, existing_api_key=old_key)
        save_store(store)
        return config_view()


def delete_profile(name):
    """删除未使用的命名档案；仅剩 1 个抛 ValueError (400)，使用中抛 ConflictError (409)。"""
    clean = _validate_profile_name(name)
    with _STORE_LOCK:
        store = load_store()
        if clean not in store["profiles"]:
            raise KeyError(f"档案「{clean}」不存在")
        if len(store["profiles"]) <= 1:
            raise ValueError("至少需要保留 1 个配置档案，无法删除")
        usage = compute_usage(store).get(clean, [])
        if usage:
            raise ConflictError(f"档案「{clean}」正在被使用（{'、'.join(usage)}），无法删除")
        del store["profiles"][clean]
        save_store(store)
        return config_view()


def set_main_profile(name):
    """切换主 LLM 指针；不存在抛 KeyError (HTTP 404)。"""
    clean = _validate_profile_name(name)
    with _STORE_LOCK:
        store = load_store()
        if clean not in store["profiles"]:
            raise KeyError(f"档案「{clean}」不存在")
        store["main_profile"] = clean
        save_store(store)
        return config_view()


def set_entity_binding(entity_id, binding):
    """保存指定实体的绑定与参数覆写；独立档案不存在抛 KeyError (404)。"""
    eid = str(entity_id or "").strip()
    if not eid:
        raise ValueError("实体 ID 不能为空")
    with _STORE_LOCK:
        store = load_store()
        norm_b = _normalize_binding(binding, store["main_profile"])
        if not norm_b["same_llm"] and norm_b["profile"] not in store["profiles"]:
            raise KeyError(f"指定档案「{norm_b['profile']}」不存在")
        store["entities"][eid] = norm_b
        save_store(store)
        return config_view()


def resolve_entity_config(store=None, entity_id=None, binding_override=None):
    """确定性解析单个实体的最终有效 LLM 配置与归因元信息（支持三层继承）。

    三层继承链：
      全局主 LLM (main_profile)
        ▲
      角色通用默认 (character_default)
        ▲
      单角色独立覆写 (char:<world>:<name>)
    """
    st = _normalize_store(store) if store is not None else load_store()
    profiles = st["profiles"]
    main_name = st["main_profile"]
    if main_name not in profiles:
        main_name = next(iter(profiles))

    is_char_entity = isinstance(entity_id, str) and entity_id.startswith("char:")

    if binding_override is not None:
        binding = _normalize_binding(binding_override, main_name)
    elif entity_id and entity_id in st.get("entities", {}):
        binding = _normalize_binding(st["entities"][entity_id], main_name)
    else:
        binding = {
            "same_llm": True,
            "profile": main_name,
            "temperature": None,
            "max_tokens": None,
            "think": None,
        }

    same_llm = bool(binding.get("same_llm", True))
    inherited_from = main_name

    if same_llm and is_char_entity:
        # 角色实体默认继承 character_default（若其再继承主 LLM，则自然贯通至 main_profile）
        base_eff, base_meta = resolve_entity_config(st, entity_id="character_default")
        effective = dict(base_eff)
        target_profile = base_meta["profile"]
        inherited_from = "character_default" if not base_meta["same_llm"] else main_name
        base_think = base_meta.get("think", "auto")
    else:
        target_profile = main_name if same_llm else (binding.get("profile") or main_name)
        if target_profile not in profiles:
            target_profile = main_name
            same_llm = True
        effective = dict(profiles[target_profile])
        base_think = "auto"

    has_override = False
    for key in ("temperature", "max_tokens"):
        val = binding.get(key)
        if val is not None and val != "":
            effective[key] = val
            has_override = True

    think_mode = binding.get("think")
    if think_mode == "on":
        effective["enable_thinking"] = True
        has_override = True
    elif think_mode == "off":
        effective["enable_thinking"] = False
        has_override = True

    for env_key in ("base_url", "api_key", "model"):
        env_val = os.getenv("LLM_" + env_key.upper())
        if env_val and same_llm and binding_override is None and target_profile == main_name:
            effective[env_key] = env_val

    meta = {
        "entity_id": entity_id,
        "entity_label": entity_display_label(entity_id),
        "same_llm": same_llm,
        "profile": target_profile,
        "main_profile": main_name,
        "inherited": same_llm,
        "inherited_from": inherited_from if same_llm else None,
        "model": effective.get("model", ""),
        "base_url": effective.get("base_url", ""),
        "temperature": effective.get("temperature"),
        "max_tokens": effective.get("max_tokens"),
        "enable_thinking": bool(effective.get("enable_thinking", False)),
        "think": think_mode or base_think,
        "has_param_override": has_override,
    }
    return effective, meta


def setting(name):
    env = os.getenv("LLM_" + name.upper())
    if env:
        return env
    raw = _file_config()
    if name in _PROFILE_FIELDS:
        st = _normalize_store(raw)
        val = st["profiles"][st["main_profile"]].get(name)
        if val is not None:
            return val
    val = raw.get(name)
    if val is None:
        return DEFAULTS[name]
    return val


_SAMPLING_DEFAULT_KEYS = ("temperature", "top_p", "top_k", "min_p",
                          "max_tokens", "frequency_penalty", "presence_penalty")


def config_view(world_name=None, character_names=None):
    """给 /api/config 用：顶层保留主档案扁平字段向下兼容，并附带 Schema v2 完整视图。"""
    st = load_store()
    main_cfg = dict(st["profiles"][st["main_profile"]])
    cfg = dict(DEFAULTS)
    cfg.update(main_cfg)
    for extra in ("writer", "saved_models", "providers"):
        if extra in st:
            cfg[extra] = st[extra]
    cfg.setdefault("providers", [])
    cfg["sampling_defaults"] = {k: DEFAULTS[k] for k in _SAMPLING_DEFAULT_KEYS}

    usage = compute_usage(st)
    char_specs = []
    if world_name and character_names:
        for cname in character_names:
            cid = char_entity_id(world_name, cname)
            char_specs.append({
                "id": cid,
                "name": cname,
                "world": world_name,
                "label": cname,
                "desc": f"剧本「{world_name}」角色独立决策脑（默认继承「角色通用默认」）",
                "recommended": {"temperature": 0.8, "max_tokens": 512, "think": "off"},
            })

    entity_ids = [s["id"] for s in ENTITY_SPECS] + [s["id"] for s in char_specs]
    for eid in st["entities"]:
        if eid not in entity_ids:
            entity_ids.append(eid)
    resolved = {}
    for eid in entity_ids:
        _, meta = resolve_entity_config(st, eid)
        resolved[eid] = meta

    cfg["version"] = 2
    cfg["main_profile"] = st["main_profile"]
    cfg["profiles"] = st["profiles"]
    cfg["entities"] = st["entities"]
    cfg["entity_specs"] = ENTITY_SPECS
    cfg["character_specs"] = char_specs
    cfg["resolved"] = resolved
    cfg["usage"] = usage
    cfg["locked"] = {k: bool(v) for k, v in usage.items()}
    return cfg


_WRITABLE = {"base_url", "api_key", "model", "max_tokens", "top_k",
             "temperature", "top_p", "min_p", "frequency_penalty", "presence_penalty",
             "enable_thinking", "saved_models", "providers", "writer"}


def save_config(partial):
    """兼容旧版扁平保存：更新当前 main_profile 对应档案及顶层扩展字段，不破坏已有实体绑定。"""
    with _STORE_LOCK:
        st = load_store()
        main_name = st["main_profile"]
        cur_profile = dict(st["profiles"][main_name])
        old_base_url = str(cur_profile.get("base_url", "")).strip()
        old_key = cur_profile.get("api_key", "")

        for k, v in (partial or {}).items():
            if k not in _WRITABLE:
                continue
            if k == "enable_thinking":
                cur_profile[k] = bool(v)
            elif k in ("max_tokens", "top_k"):
                cur_profile[k] = _num(v, k, int)
            elif k in ("temperature", "top_p", "min_p", "frequency_penalty",
                       "presence_penalty"):
                cur_profile[k] = _num(v, k, float)
            elif k == "api_key":
                cur_profile[k] = old_key if v == API_KEY_MASK else str(v or "")
            elif k in ("base_url", "model"):
                cur_profile[k] = str(v or "").strip()
            elif k == "saved_models":
                st[k] = list(v) if isinstance(v, (list, tuple)) else []
            elif k == "providers":
                old_prov_names = {
                    str(p.get("name") or p.get("key") or "").strip()[:MAX_PROFILE_NAME_LEN]
                    for p in (st.get("providers") or []) if isinstance(p, dict)
                }
                cleaned_provs = _clean_providers(v)
                st[k] = cleaned_provs
                # 双向同步：更新/新增提供商连接字段到 profiles，并清理已删除且未占用的旧镜像档案
                new_prov_names = set()
                for prov in cleaned_provs:
                    pname = str(prov.get("name") or prov.get("key") or "").strip()[:MAX_PROFILE_NAME_LEN]
                    purl = str(prov.get("base_url") or "").strip()
                    if not pname or not purl:
                        continue
                    new_prov_names.add(pname)
                    base_p = dict(st["profiles"].get(pname) or cur_profile)
                    base_p["base_url"] = purl
                    base_p["api_key"] = str(prov.get("api_key") or "")
                    if str(prov.get("model") or "").strip():
                        base_p["model"] = str(prov.get("model") or "").strip()
                    st["profiles"][pname] = _normalize_profile(base_p)
                usage_now = compute_usage(st)
                for removed in (old_prov_names - new_prov_names):
                    if removed in st["profiles"] and removed != main_name and not usage_now.get(removed):
                        if len(st["profiles"]) > 1:
                            del st["profiles"][removed]
            elif k == "writer":
                from prompter import WRITER_LIMIT, WRITER_NAME_LIMIT
                if isinstance(v, dict):
                    st[k] = {
                        "name": str(v.get("name") or "").strip()[:WRITER_NAME_LIMIT],
                        "content": str(v.get("content") or "").strip()[:WRITER_LIMIT],
                    }

        new_base_url = str(cur_profile.get("base_url", "")).strip()
        if new_base_url and new_base_url != old_base_url:
            cur_profile["model"] = ""

        if ("base_url" in (partial or {})) and new_base_url and str(cur_profile.get("model", "")).strip():
            try:
                offered = list_models(new_base_url, cur_profile.get("api_key")) or []
                if offered and str(cur_profile.get("model", "")).strip() not in offered:
                    cur_profile["model"] = offered[0]
            except Exception:
                pass
        if not str(cur_profile.get("model", "")).strip():
            try:
                models = list_models(cur_profile.get("base_url"), cur_profile.get("api_key"))
                if models:
                    cur_profile["model"] = models[0]
            except Exception:
                pass

        st["profiles"][main_name] = _normalize_profile(cur_profile, existing_api_key=old_key)
        save_store(st)
        return config_view()


def list_models(base_url=None, api_key=None):
    """连后端 /v1/models，成功返回模型 id 列表，失败抛异常。供连接测试与模型下拉用。"""
    url = (base_url or setting("base_url") or DEFAULTS["base_url"]).rstrip("/") + "/models"
    key = api_key if api_key is not None else setting("api_key")
    headers = {}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    resp = _http_get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    return [m.get("id") for m in data.get("data", [])]


def _num(value, key, cast):
    """把配置值转成目标类型，非法/空值回退 DEFAULTS。"""
    try:
        return cast(value)
    except (TypeError, ValueError):
        return DEFAULTS[key]


def _penalty_params(repeat_penalty, repeat_last_n, min_p=None,
                    frequency_penalty=None, presence_penalty=None):
    """重复惩罚（OpenAI 标准字段优先）+ min_p。

    ★ 泛用性（v0.22.x）：默认发 frequency_penalty / presence_penalty（OpenAI 官方
    标准字段，所有 OpenAI 兼容后端都支持），repeat_penalty 降为 llama.cpp 特化后备。

    调用方显式传入 frequency_penalty / presence_penalty（如结构化 JSON 通道传 0.0）时
    优先生效，不读用户全局配置——避免正文防复读的重复惩罚损伤 JSON 重复键名。

    只在**偏离中性值**时才发：中性值与各后端缺省行为一致，发过去没有增益，
    却可能被严格校验的网关判为未知参数而 400。
    - frequency_penalty：0.0 为中性（= 不惩罚）
    - presence_penalty：0.0 为中性
    - repeat_penalty：1.0 为中性（llama.cpp 语义，仅降级时用）
    - min_p：0 为中性（= 不启用动态截断，交后端缺省）
    """
    out = {}
    # 标准字段优先：frequency/presence 是所有 OpenAI 兼容后端的共同语言。
    fp_raw = setting("frequency_penalty") if frequency_penalty is None else frequency_penalty
    fp = _num(fp_raw, "frequency_penalty", float)
    if fp != 0.0:
        out["frequency_penalty"] = fp
    pp_raw = setting("presence_penalty") if presence_penalty is None else presence_penalty
    pp = _num(pp_raw, "presence_penalty", float)
    if pp != 0.0:
        out["presence_penalty"] = pp
    # min_p 走独立分支：默认 0.02 非中性，故正常会发送；显式填 0 才不发。
    mp = _num(setting("min_p") if min_p is None else min_p, "min_p", float)
    if mp > 0.0:
        out["min_p"] = mp
    return out


def _repeat_fallback_params(repeat_penalty, repeat_last_n):
    """llama.cpp 特化后备：标准字段被网关 4xx 时改发 repeat_penalty。

    仅当后端连 frequency/presence 都不认（极罕见，说明不是真 OpenAI 兼容）时启用。
    """
    out = {}
    rp = _num(repeat_penalty, "repeat_penalty", float)
    if rp != 1.0:
        out["repeat_penalty"] = rp
        rn = _num(repeat_last_n, "repeat_last_n", int)
        if rn:
            out["repeat_last_n"] = rn
    return out


def _base_payload(messages, temperature, top_p, max_tokens, top_k, base_model,
                  repeat_penalty, repeat_last_n, min_p=None,
                  frequency_penalty=None, presence_penalty=None,
                  enable_thinking=None):
    """流式/非流式共用的请求体（采样参数 + 重复惩罚 + 思考开关）。"""
    payload = {
        "model": base_model,
        "messages": messages,
        "temperature": float(temperature if temperature is not None else setting("temperature")),
        "top_p": float(top_p if top_p is not None else setting("top_p")),
        "max_tokens": int(max_tokens if max_tokens is not None else setting("max_tokens")),
        "top_k": int(top_k if top_k is not None else setting("top_k")),
    }
    payload.update(_penalty_params(repeat_penalty, repeat_last_n, min_p,
                                   frequency_penalty, presence_penalty))
    think_on = setting("enable_thinking") if enable_thinking is None else bool(enable_thinking)
    if not think_on:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
        payload["enable_thinking"] = False
        payload["reasoning_effort"] = "none"
    return payload


# 标准字段（OpenAI 官方）：被 4xx 时降级用。
_STD_FIELDS = ("frequency_penalty", "presence_penalty")
# llama.cpp 特化扩展（repeat_* 与 min_p）：标准字段被 4xx 后的后备，或再被 4xx 时剥离。
_EXT_FIELDS = ("repeat_penalty", "repeat_last_n", "min_p")
# 厂商扩展（llama.cpp / Qwen 系）：默认发送（本地有用），但严格校验参数的
# 云网关（如 DeepSeek）对 top_k / chat_template_kwargs / enable_thinking 等
# 未知参数一律 400；惩罚字段降级仍 4xx 时剥离这些再试。
# stream_options 同组：只在调用方要 stats 时才发（见 _stream_once），后端不认它时
# 按同一条路剥掉重试——代价只是少一条用量日志，不影响正文。
_VENDOR_FIELDS = ("top_k", "chat_template_kwargs", "enable_thinking", "stream_options")
# OpenAI/DeepSeek 系思考开关。刻意与 _VENDOR_FIELDS 分组：DeepSeek 认它但不认
# Qwen 组（400 后先剥 Qwen 组、保留它，思考才真关掉）；反向兼容不认它的后端时
# 最后一级再剥（剥了思考行为退回后端缺省，但请求能通）。
_REASONING_FIELDS = ("reasoning_effort",)


def _strip_penalty(payload):
    """剥离所有非标准/已尝试的惩罚字段，退回后端缺省行为。"""
    for k in (*_STD_FIELDS, *_EXT_FIELDS):
        payload.pop(k, None)
    return payload


def _swap_to_repeat(payload, repeat_penalty, repeat_last_n):
    """把标准字段换成 llama.cpp 的 repeat_penalty（后端不认标准字段时）。"""
    for k in _STD_FIELDS:
        payload.pop(k, None)
    payload.update(_repeat_fallback_params(repeat_penalty, repeat_last_n))
    return payload

def _raise_with_body(resp):
    """raise_for_status 的增强版：4xx/5xx 时把上游响应体前 300 字附进异常消息。

    裸的「400 Bad Request」查不出是哪个字段/模型名被拒（黑箱）；
    云网关的错误体会直接点名非法参数，附上后报错即自解释。
    """
    if getattr(resp, "status_code", 200) < 400:
        return
    body = ""
    try:
        body = (resp.text or "").strip()[:300]
    except Exception:
        pass
    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        raise requests.HTTPError(
            str(exc) + ((" ｜ 上游响应: " + body) if body else "")
        ) from exc


# ================= 思考块兜底闸 =================
# 模型有时把思考过程写进 delta.content：要么后端把 reasoning 混进正文，要么模型照抄模板
# 前缀（assistant 的模板前缀就是「<think>\n\n</think>\n\n」这个形状）。这类文本一旦当正文
# 落进 chat.jsonl，下一轮它就成了 assistant 示范，泄漏会自我复制——此前整条回复 17 字全
# 是标记、正文 0 字的情形就是这样污染历史的。
#
# 请求侧拦不住：preserve_thinking 在 strata 上顶层与 chat_template_kwargs 两种放法都被
# 静默丢弃（prompt_tokens delta 恒 0），故正文防线只能收在「取 delta.content」这一层。
_THINK_OPEN = ("<think>", "<thinking>")
_THINK_CLOSE = ("</think>", "</thinking>")
_THINK_ANY = _THINK_OPEN + _THINK_CLOSE


def _find_marker(text, markers):
    """最早命中的 (位置, 标记)；无命中返回 None。"""
    best = None
    for m in markers:
        i = text.find(m)
        if i >= 0 and (best is None or i < best[0]):
            best = (i, m)
    return best


def _hold_len(text, markers):
    """text 末尾若是某标记的真前缀，返回该前缀长度（这段扣住等下一片）；否则 0。"""
    hold = 0
    for m in markers:
        for k in range(min(len(text), len(m) - 1), hold, -1):
            if text.endswith(m[:k]):
                hold = k
                break
    return hold


class _ThinkGate:
    """流式思考块过滤器：feed() 返回可安全外发的部分，flush() 收尾。

    两道扣字：块外扣住「可能是标记前缀」的尾巴，块内扣住「可能是闭标记前缀」的尾巴。
    块内一切内容一律不外发——那是思考文本，不是正文。块外的孤立闭标记（模板前缀的
    后半截被模型照抄）只删标记本身，其前置文本照常外发，不做整段吞。

    计数只为插桩：stripped 命中过几个标记（含孤立闭标记与未闭合块），
    truncated 表示流结束时仍停在块内（被 max_tokens 切在思考里）。
    """

    def __init__(self):
        self._buf = ""
        self.in_think = False
        self.stripped = 0
        self.truncated = False

    def feed(self, text):
        self._buf += text or ""
        return self._drain(final=False)

    def flush(self):
        return self._drain(final=True)

    def _drain(self, final):
        out = []
        while True:
            if self.in_think:
                hit = _find_marker(self._buf, _THINK_CLOSE)
                if hit:
                    idx, marker = hit
                    self._buf = self._buf[idx + len(marker):]
                    self.in_think = False
                    continue
                if final:
                    self._buf = ""   # 未闭合：整段丢弃，一个字都不外发
                    self.truncated = True
                    return "".join(out)
                keep = _hold_len(self._buf, _THINK_CLOSE)
                self._buf = self._buf[len(self._buf) - keep:] if keep else ""
                return "".join(out)
            hit = _find_marker(self._buf, _THINK_ANY)
            if hit:
                idx, marker = hit
                out.append(self._buf[:idx])
                self._buf = self._buf[idx + len(marker):]
                self.stripped += 1
                # 只有开标记才进块；孤立的闭标记就是残留，删掉标记然后继续
                self.in_think = marker in _THINK_OPEN
                continue
            if final:
                out.append(self._buf)
                self._buf = ""
                return "".join(out)
            keep = _hold_len(self._buf, _THINK_ANY)
            cut = len(self._buf) - keep
            out.append(self._buf[:cut])
            self._buf = self._buf[cut:]
            return "".join(out)


def strip_think(text):
    """非流式路径用：一次性剥掉文本里的思考块，返回 (干净正文, 剥掉的块数)。"""
    gate = _ThinkGate()
    out = gate.feed(text) + gate.flush()
    return out, gate.stripped


def _note_usage(chunk, stats):
    """把真实用量与结束原因写进调用方给的 stats（None 即不采）。

    usage 只出现在带 stream_options.include_usage 的最后一帧，而那一帧的 choices
    是空数组——所以必须按 choices 取正文之前调用。部分网关不回 usage.completion_tokens
    但回 timings.predicted_n，两者同义；有了它，「模型自己收笔」与「被 max_tokens 切」
    才分得开。
    """
    if stats is None:
        return
    usage = chunk.get("usage")
    if isinstance(usage, dict):
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if usage.get(k) is not None:
                stats[k] = usage[k]
        timings = usage.get("timings")
        if isinstance(timings, dict):
            if timings.get("predicted_n") is not None:
                stats.setdefault("completion_tokens", timings["predicted_n"])
            for k in ("predicted_per_second", "draft_n_accepted"):
                if timings.get(k) is not None:
                    stats.setdefault(k, timings[k])
    for ch in (chunk.get("choices") or []):
        fr = ch.get("finish_reason")
        if fr:
            stats["finish_reason"] = fr


def _attach_entity_attribution(exc, meta):
    """为实体级异常附加 [实体名 / 档案名] 归因，保持原异常类型不丢失。"""
    if not meta or not meta.get("entity_id"):
        return exc
    prefix = f"[{meta.get('entity_label') or meta['entity_id']} / {meta.get('profile') or ''}] "
    msg = str(exc)
    if msg.startswith(prefix):
        return exc
    try:
        exc.args = (prefix + msg,) + exc.args[1:]
        return exc
    except Exception:
        return RuntimeError(prefix + msg)


def _stream_once(messages, temperature, top_p, max_tokens, top_k, timeout, base_url, api_key, model,
                 repeat_penalty=None, repeat_last_n=None, min_p=None, stats=None,
                 frequency_penalty=None, presence_penalty=None, enable_thinking=None):
    """单次后端请求（流式）。产出前失败抛异常。"""
    url = base_url.rstrip("/") + "/chat/completions"
    if repeat_penalty is None:
        repeat_penalty = setting("repeat_penalty")
    if repeat_last_n is None:
        repeat_last_n = setting("repeat_last_n")
    payload = _base_payload(messages, temperature, top_p, max_tokens, top_k, model,
                            repeat_penalty, repeat_last_n, min_p,
                            frequency_penalty, presence_penalty, enable_thinking)
    payload["stream"] = True
    if stats is not None:
        payload["stream_options"] = {"include_usage": True}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    def _post(p):
        return _http_post(url, json=p, headers=headers, stream=True, timeout=timeout)

    resp = _post(payload)
    if getattr(resp, "status_code", 200) in (400, 404, 422):
        if any(k in payload for k in _STD_FIELDS):
            resp.close()
            payload = _swap_to_repeat(dict(payload), repeat_penalty, repeat_last_n)
            payload["stream"] = True
            resp = _post(payload)
        if getattr(resp, "status_code", 200) in (400, 404, 422) \
                and any(k in payload for k in _EXT_FIELDS):
            resp.close()
            payload = _strip_penalty(dict(payload))
            payload["stream"] = True
            resp = _post(payload)
        if getattr(resp, "status_code", 200) in (400, 404, 422) \
                and any(k in payload for k in _VENDOR_FIELDS):
            resp.close()
            payload = {k: v for k, v in payload.items() if k not in _VENDOR_FIELDS}
            payload["stream"] = True
            resp = _post(payload)
        if getattr(resp, "status_code", 200) in (400, 404, 422) \
                and any(k in payload for k in _REASONING_FIELDS):
            resp.close()
            payload = {k: v for k, v in payload.items() if k not in _REASONING_FIELDS}
            payload["stream"] = True
            resp = _post(payload)
    with resp:
        _raise_with_body(resp)
        if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
            resp.encoding = "utf-8"
        gate = _ThinkGate()
        for raw in resp.iter_lines(decode_unicode=True):
            if not raw or not raw.startswith("data:"):
                continue
            data = raw[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            _note_usage(chunk, stats)
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            text = delta.get("content")
            if not text:
                continue
            piece = gate.feed(text)
            if piece:
                yield piece
        piece = gate.flush()
        if piece:
            yield piece
    if stats is not None:
        stats["think_stripped"] = gate.stripped
        stats["think_truncated"] = gate.truncated


def stream(messages, temperature=None, top_p=None, max_tokens=None, top_k=None, timeout=180,
           base_url=None, api_key=None, model=None,
           repeat_penalty=None, repeat_last_n=None, min_p=None, stats=None,
           frequency_penalty=None, presence_penalty=None, enable_thinking=None,
           entity_id=None, meta_out=None):
    """逐块产出文本；指定 entity_id 时每次调用独立 resolve_entity_config 实现路由隔离。"""
    meta = None
    if entity_id:
        eff, meta = resolve_entity_config(entity_id=entity_id)
        if isinstance(meta_out, dict):
            meta_out.update(meta)
        bu = base_url or eff.get("base_url") or DEFAULTS["base_url"]
        key = api_key if api_key is not None else eff.get("api_key", "")
        mdl = model or eff.get("model") or DEFAULTS["model"]
        temp = eff.get("temperature") if temperature is None else temperature
        tp = eff.get("top_p") if top_p is None else top_p
        mt = eff.get("max_tokens") if max_tokens is None else max_tokens
        tk = eff.get("top_k") if top_k is None else top_k
        mp = eff.get("min_p") if min_p is None else min_p
        fp = eff.get("frequency_penalty") if frequency_penalty is None else frequency_penalty
        pp = eff.get("presence_penalty") if presence_penalty is None else presence_penalty
        et = eff.get("enable_thinking") if enable_thinking is None else enable_thinking
    else:
        bu = base_url or setting("base_url") or DEFAULTS["base_url"]
        key = api_key if api_key is not None else setting("api_key")
        mdl = model or setting("model")
        temp, tp, mt, tk, mp, fp, pp, et = (
            temperature, top_p, max_tokens, top_k, min_p,
            frequency_penalty, presence_penalty, enable_thinking,
        )

    try:
        with local_endpoint_lock(bu):
            for text in _stream_once(messages, temp, tp, mt, tk, timeout,
                                     bu, key, mdl, repeat_penalty, repeat_last_n, mp, stats,
                                     fp, pp, et):
                yield text
    except Exception as exc:
        raise _attach_entity_attribution(exc, meta) from None


def _complete_once(messages, temperature, top_p, max_tokens, top_k, timeout, base_url, api_key, model,
                   repeat_penalty=None, repeat_last_n=None, min_p=None, stats=None,
                   frequency_penalty=None, presence_penalty=None, enable_thinking=None):
    """单次后端请求（非流式）。失败抛异常。"""
    url = base_url.rstrip("/") + "/chat/completions"
    if repeat_penalty is None:
        repeat_penalty = setting("repeat_penalty")
    if repeat_last_n is None:
        repeat_last_n = setting("repeat_last_n")
    payload = _base_payload(messages, temperature, top_p, max_tokens, top_k, model,
                            repeat_penalty, repeat_last_n, min_p,
                            frequency_penalty, presence_penalty, enable_thinking)
    payload["stream"] = False
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    resp = _http_post(url, json=payload, headers=headers, timeout=timeout)
    if (getattr(resp, "status_code", 200) in (400, 404, 422)
            and any(k in payload for k in _EXT_FIELDS)):
        resp.close()
        payload = _strip_penalty(dict(payload))
        payload["stream"] = False
        resp = _http_post(url, json=payload, headers=headers, timeout=timeout)
    if (getattr(resp, "status_code", 200) in (400, 404, 422)
            and any(k in payload for k in _VENDOR_FIELDS)):
        resp.close()
        payload = {k: v for k, v in payload.items() if k not in _VENDOR_FIELDS}
        payload["stream"] = False
        resp = _http_post(url, json=payload, headers=headers, timeout=timeout)
    if (getattr(resp, "status_code", 200) in (400, 404, 422)
            and any(k in payload for k in _REASONING_FIELDS)):
        resp.close()
        payload = {k: v for k, v in payload.items() if k not in _REASONING_FIELDS}
        payload["stream"] = False
        resp = _http_post(url, json=payload, headers=headers, timeout=timeout)
    _raise_with_body(resp)
    if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
        resp.encoding = "utf-8"
    text, stripped = strip_think(resp.json()["choices"][0]["message"].get("content", ""))
    if stats is not None:
        stats["think_stripped"] = stripped
    return text


def complete(messages, temperature=None, top_p=None, max_tokens=None, top_k=None, timeout=60,
             base_url=None, api_key=None, model=None,
             repeat_penalty=None, repeat_last_n=None, min_p=None, stats=None,
             frequency_penalty=None, presence_penalty=None, enable_thinking=None,
             entity_id=None, meta_out=None):
    """一次性返回完整文本（非流式）；支持 entity_id 独立路由隔离与单槽位本地锁。"""
    meta = None
    if entity_id:
        eff, meta = resolve_entity_config(entity_id=entity_id)
        if isinstance(meta_out, dict):
            meta_out.update(meta)
        bu = base_url or eff.get("base_url") or DEFAULTS["base_url"]
        key = api_key if api_key is not None else eff.get("api_key", "")
        mdl = model or eff.get("model") or DEFAULTS["model"]
        temp = eff.get("temperature") if temperature is None else temperature
        tp = eff.get("top_p") if top_p is None else top_p
        mt = eff.get("max_tokens") if max_tokens is None else max_tokens
        tk = eff.get("top_k") if top_k is None else top_k
        mp = eff.get("min_p") if min_p is None else min_p
        fp = eff.get("frequency_penalty") if frequency_penalty is None else frequency_penalty
        pp = eff.get("presence_penalty") if presence_penalty is None else presence_penalty
        et = eff.get("enable_thinking") if enable_thinking is None else enable_thinking
    else:
        bu = base_url or setting("base_url") or DEFAULTS["base_url"]
        key = api_key if api_key is not None else setting("api_key")
        mdl = model or setting("model")
        temp, tp, mt, tk, mp, fp, pp, et = (
            temperature, top_p, max_tokens, top_k, min_p,
            frequency_penalty, presence_penalty, enable_thinking,
        )

    try:
        with local_endpoint_lock(bu):
            return _complete_once(messages, temp, tp, mt, tk, timeout,
                                  bu, key, mdl, repeat_penalty, repeat_last_n, mp, stats,
                                  fp, pp, et)
    except Exception as exc:
        raise _attach_entity_attribution(exc, meta) from None
