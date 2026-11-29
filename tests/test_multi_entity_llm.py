"""多实体 LLM 隔离与继承：零端口验收测试。

覆盖《多实体LLM隔离与继承的设计规范》§6.2 全部 6 项必过验收条款：
1. 旧版扁平配置读时自动迁移为 Schema v2，顶层兼容，实体默认继承主 LLM
2. 档案 CRUD 与防误操作保护（重名 409、占用中删除 409、解除引用可删、仅剩 1 个拒删 400）
3. 主档案切换联动与隔离（same_llm=True 跟随且保留参数覆写；same_llm=False 不受影响）
4. 同轮多实体真实路由隔离（实体 A 继承主 LLM vs 实体 B 独立档案 + 参数/思考开关覆写）
5. 草稿测连（/api/config/test 传 override 命中草稿目标且不污染磁盘配置）
6. 异常归因（独立实体失败时异常准确携带 [实体名 / 档案名]，不误报主档案）
"""
import json
from pathlib import Path

import pytest

import app as app_mod
import llm


@pytest.fixture
def isolated_cfg(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr(llm, "CONFIG_FILE", cfg_file)
    return cfg_file


@pytest.fixture
def client(isolated_cfg):
    app_mod.app.config["TESTING"] = True
    return app_mod.app.test_client()


def test_01_legacy_flat_config_auto_migrates(isolated_cfg, client):
    """旧版扁平 config.json 读时自动升级为 Schema v2，顶层字段保持向下兼容。"""
    legacy = {
        "base_url": "http://127.0.0.1:8080/v1",
        "api_key": "sk-legacy",
        "model": "legacy-local-model",
        "temperature": 0.85,
        "max_tokens": 2048,
    }
    isolated_cfg.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    resp = client.get("/api/config")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["version"] == 2
    assert data["main_profile"] == "默认"
    assert "默认" in data["profiles"]
    assert data["model"] == "legacy-local-model"
    assert data["base_url"] == "http://127.0.0.1:8080/v1"
    assert data["resolved"]["narrator"]["inherited"] is True
    assert data["resolved"]["narrator"]["profile"] == "默认"
    assert data["resolved"]["chronicler"]["model"] == "legacy-local-model"


def test_02_profile_crud_and_locking_guards(isolated_cfg, client):
    """档案 CRUD + 重名 409 + 使用中删除 409 + 仅剩 1 个删除 400。"""
    isolated_cfg.write_text(json.dumps({
        "base_url": "http://127.0.0.1:8080/v1",
        "api_key": "",
        "model": "local-a",
    }), encoding="utf-8")

    # 仅剩 1 个档案时拒绝删除 -> 400
    r = client.delete("/api/config/profiles/默认")
    assert r.status_code == 400

    # 新建档案成功
    r = client.post("/api/config/profiles", json={
        "name": "云端推理",
        "config": {
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-cloud-secret",
            "model": "cloud-pro",
            "temperature": 0.6,
            "max_tokens": 4096,
        },
    })
    assert r.status_code == 200
    assert "云端推理" in r.get_json()["profiles"]

    # 重名新建拒绝 -> 409
    r = client.post("/api/config/profiles", json={
        "name": "云端推理",
        "config": {"base_url": "https://other/v1", "model": "x"},
    })
    assert r.status_code == 409

    # 绑定 chronicler 到「云端推理」后，删除「云端推理」应报 409 并标明占用者
    r = client.put("/api/config/entities/chronicler", json={
        "same_llm": False,
        "profile": "云端推理",
        "temperature": 0.2,
        "think": "off",
    })
    assert r.status_code == 200

    r = client.delete("/api/config/profiles/云端推理")
    assert r.status_code == 409
    assert "结构化记账与工具" in r.get_json()["error"]

    # 主 LLM 档案同样不可删除 -> 409
    r = client.delete("/api/config/profiles/默认")
    assert r.status_code == 409
    assert "主 LLM" in r.get_json()["error"]

    # 解除绑定后可正常删除
    r = client.put("/api/config/entities/chronicler", json={"same_llm": True, "profile": "默认"})
    assert r.status_code == 200
    r = client.delete("/api/config/profiles/云端推理")
    assert r.status_code == 200
    assert "云端推理" not in r.get_json()["profiles"]


def test_03_main_switch_inheritance_and_isolation(isolated_cfg, client):
    """切换主档案后：same_llm=True 跟随新主档案并保留参数覆写；same_llm=False 独立实体不受影响。"""
    isolated_cfg.write_text(json.dumps({
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "local-v1",
        "temperature": 0.9,
        "max_tokens": 4096,
    }), encoding="utf-8")

    client.post("/api/config/profiles", json={
        "name": "新主模型",
        "config": {"base_url": "https://main-v2.example.com/v1", "model": "main-v2", "temperature": 0.8},
    })
    client.post("/api/config/profiles", json={
        "name": "独立纪官档",
        "config": {"base_url": "https://chron.example.com/v1", "model": "chron-mini", "temperature": 0.3},
    })

    # narrator 继承主 LLM，但单独覆写 temperature=1.1
    client.put("/api/config/entities/narrator", json={
        "same_llm": True, "temperature": 1.1, "max_tokens": None,
    })
    # chronicler 走独立档案
    client.put("/api/config/entities/chronicler", json={
        "same_llm": False, "profile": "独立纪官档", "temperature": 0.15, "think": "off",
    })

    # 切换主 LLM 为「新主模型」
    r = client.post("/api/config/main", json={"name": "新主模型"})
    assert r.status_code == 200
    view = r.get_json()
    assert view["main_profile"] == "新主模型"

    # narrator 跟随新主档案，且保留 temperature=1.1 覆写
    eff_n, meta_n = llm.resolve_entity_config(entity_id="narrator")
    assert meta_n["profile"] == "新主模型"
    assert eff_n["model"] == "main-v2"
    assert eff_n["temperature"] == 1.1

    # chronicler 不受主切换影响
    eff_c, meta_c = llm.resolve_entity_config(entity_id="chronicler")
    assert meta_c["profile"] == "独立纪官档"
    assert eff_c["model"] == "chron-mini"
    assert eff_c["temperature"] == 0.15


def test_04_same_round_multi_entity_real_routing_isolation(isolated_cfg, monkeypatch):
    """同轮调用中，narrator（主档案）与 chronicler（独立档案+覆写）发出的真实 HTTP 参数完全隔离。"""
    llm.save_store({
        "version": 2,
        "main_profile": "创作主档",
        "profiles": {
            "创作主档": {
                "base_url": "https://story.example.com/v1",
                "api_key": "sk-story",
                "model": "story-72b",
                "temperature": 0.95,
                "max_tokens": 4096,
                "enable_thinking": True,
            },
            "记账小模型": {
                "base_url": "https://fast.example.com/v1",
                "api_key": "sk-fast",
                "model": "fast-7b",
                "temperature": 0.5,
                "max_tokens": 1024,
                "enable_thinking": True,
            },
        },
        "entities": {
            "narrator": {"same_llm": True, "profile": "创作主档"},
            "chronicler": {
                "same_llm": False,
                "profile": "记账小模型",
                "temperature": 0.2,
                "max_tokens": 2048,
                "think": "off",
            },
        },
    })

    captured = []

    class _FakeResp:
        encoding = "utf-8"
        status_code = 200

        def __init__(self, stream):
            self._stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_lines(self, decode_unicode=True):
            yield 'data: {"choices":[{"delta":{"content":"叙事正文"}}]}'
            yield "data: [DONE]"

        def json(self):
            return {"choices": [{"message": {"content": '{"locations":[]}'}}]}

    def fake_post(url, json=None, headers=None, stream=False, timeout=None):
        captured.append({"url": url, "payload": dict(json), "headers": dict(headers), "stream": stream})
        return _FakeResp(stream)

    monkeypatch.setattr(llm.requests, "post", fake_post)

    meta_n, meta_c = {}, {}
    out_n = "".join(llm.stream([{"role": "user", "content": "开演"}], entity_id="narrator", meta_out=meta_n))
    out_c = llm.complete([{"role": "user", "content": "记账"}], entity_id="chronicler", meta_out=meta_c)

    assert out_n == "叙事正文"
    assert out_c == '{"locations":[]}'
    assert len(captured) == 2

    # 实体 A（narrator）：命中创作主档，允许思考
    assert captured[0]["url"] == "https://story.example.com/v1/chat/completions"
    assert captured[0]["headers"]["Authorization"] == "Bearer sk-story"
    assert captured[0]["payload"]["model"] == "story-72b"
    assert captured[0]["payload"]["temperature"] == 0.95
    assert "chat_template_kwargs" not in captured[0]["payload"]
    assert meta_n["profile"] == "创作主档" and meta_n["model"] == "story-72b"

    # 实体 B（chronicler）：命中记账小模型 + 覆写 temperature=0.2, max_tokens=2048, think=off
    assert captured[1]["url"] == "https://fast.example.com/v1/chat/completions"
    assert captured[1]["headers"]["Authorization"] == "Bearer sk-fast"
    assert captured[1]["payload"]["model"] == "fast-7b"
    assert captured[1]["payload"]["temperature"] == 0.2
    assert captured[1]["payload"]["max_tokens"] == 2048
    assert captured[1]["payload"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert meta_c["profile"] == "记账小模型" and meta_c["model"] == "fast-7b"


def test_05_draft_override_test_connection_does_not_pollute_disk(isolated_cfg, client, monkeypatch):
    """草稿测连：传未保存 override 命中草稿目标，绝不污染磁盘配置。"""
    llm.save_store({
        "version": 2,
        "main_profile": "默认",
        "profiles": {
            "默认": {"base_url": "http://127.0.0.1:8080/v1", "model": "local-a"},
            "草稿档": {"base_url": "https://draft.example.com/v1", "api_key": "sk-d", "model": "draft-m"},
        },
        "entities": {},
    })

    called_urls = []

    def fake_list_models(base_url=None, api_key=None):
        called_urls.append((base_url, api_key))
        return ["draft-m", "draft-m-2"]

    monkeypatch.setattr(llm, "list_models", fake_list_models)

    r = client.post("/api/config/test", json={
        "entity": "chronicler",
        "override": {"same_llm": False, "profile": "草稿档", "temperature": 0.1},
    })
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert called_urls == [("https://draft.example.com/v1", "sk-d")]
    assert body["effective"]["profile"] == "草稿档"
    assert body["effective"]["model"] == "draft-m"

    # 磁盘上 chronicler 仍未保存独立绑定
    disk = llm.load_store()
    assert "chronicler" not in disk["entities"]


def test_06_entity_error_attribution_reports_exact_entity_and_profile(isolated_cfg, monkeypatch):
    """独立实体连接失败时，异常信息准确携带 [实体名 / 档案名]，不误报主档案。"""
    llm.save_store({
        "version": 2,
        "main_profile": "主档",
        "profiles": {
            "主档": {"base_url": "https://main.example.com/v1", "model": "main-m"},
            "坏档": {"base_url": "https://broken.example.com/v1", "model": "broken-m"},
        },
        "entities": {
            "chronicler": {"same_llm": False, "profile": "坏档"},
        },
    })

    def boom_post(url, **kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(llm.requests, "post", boom_post)

    with pytest.raises(RuntimeError) as exc_info:
        llm.complete([{"role": "user", "content": "ping"}], entity_id="chronicler")

    msg = str(exc_info.value)
    assert "结构化记账与工具" in msg
    assert "坏档" in msg
    assert "主档" not in msg


def test_07_providers_sync_and_cleanup_profiles(isolated_cfg):
    """保存 providers 时双向同步 profiles，删除未占用提供商时自动清理镜像档案。"""
    llm.save_config({
        "providers": [
            {"key": "p1", "name": "本地引擎", "base_url": "http://127.0.0.1:8080/v1", "api_key": "", "model": "m1"},
            {"key": "p2", "name": "临时云端", "base_url": "https://tmp.example.com/v1", "api_key": "sk-t", "model": "m2"},
        ]
    })
    st1 = llm.load_store()
    assert "本地引擎" in st1["profiles"] and "临时云端" in st1["profiles"]

    # 从 providers 中移除「临时云端」后，未占用的镜像档案应同步清理
    llm.save_config({
        "providers": [
            {"key": "p1", "name": "本地引擎", "base_url": "http://127.0.0.1:8080/v1", "api_key": "", "model": "m1"},
        ]
    })
    st2 = llm.load_store()
    assert "本地引擎" in st2["profiles"]
    assert "临时云端" not in st2["profiles"]
