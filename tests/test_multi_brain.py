"""方案 A 验收：三层 LLM 继承链 + 多脑分场博弈 + 忠实写手渲染。

覆盖不变量：
1. 三层继承链：全局主 LLM -> 角色通用默认 (character_default) -> 单角色独立覆写 (char:<world>:<name>)
2. 剧本命名空间隔离：不同剧本同名角色互不覆盖
3. 跨分场物理隔离 + 同分场内序贯接话 + 四层秘密边界
4. 不编造红线 + 带 retry_hint 重试一次
5. /api/act 端到端闭环（角色脑实时推演 -> 忠实写手流式散文渲染）
"""
import json

import pytest

import app as app_mod
import director
import llm
import memory as memory_mod
import multi_brain
import store
from fixtures import make_card


@pytest.fixture
def mb_env(tmp_path, monkeypatch):
    sess_dir = tmp_path / "sessions"
    cfg_file = tmp_path / "config.json"
    sess_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(memory_mod, "SESS_DIR", sess_dir)
    monkeypatch.setattr(llm, "CONFIG_FILE", cfg_file)
    llm.save_store({
        "version": 2,
        "main_profile": "主写手档",
        "profiles": {
            "主写手档": {"base_url": "http://127.0.0.1:8080/v1", "model": "main-writer", "temperature": 0.9},
            "角色快档": {"base_url": "https://fast.example.com/v1", "model": "char-fast", "temperature": 0.75},
            "反派强档": {"base_url": "https://boss.example.com/v1", "model": "boss-pro", "temperature": 0.4},
        },
        "entities": {},
    })
    return {"sess_dir": sess_dir, "cfg_file": cfg_file}


def test_01_three_tier_inheritance_and_scenario_isolation(mb_env):
    """全局主 LLM -> character_default -> char:<world>:<name> 三层继承链严格生效且跨剧本防撞车。"""
    id_a1 = llm.char_entity_id("剧本甲", "角色甲")
    id_a2 = llm.char_entity_id("剧本甲", "角色乙")
    id_b1 = llm.char_entity_id("剧本乙", "角色甲")

    # 1. 未配 character_default 时，所有角色自动贯通继承主 LLM
    _, m0 = llm.resolve_entity_config(entity_id=id_a1)
    assert m0["profile"] == "主写手档" and m0["model"] == "main-writer"

    # 2. 把 character_default 切到「角色快档」：所有未单独覆写的剧本角色自动跟随
    llm.set_entity_binding("character_default", {
        "same_llm": False, "profile": "角色快档", "temperature": 0.7, "max_tokens": 512, "think": "off",
    })
    eff_a2, m_a2 = llm.resolve_entity_config(entity_id=id_a2)
    eff_b1, m_b1 = llm.resolve_entity_config(entity_id=id_b1)
    assert m_a2["profile"] == "角色快档" and eff_a2["temperature"] == 0.7
    assert m_b1["profile"] == "角色快档" and eff_b1["model"] == "char-fast"

    # 3. 单独为「剧本甲:角色甲」覆写为「反派强档」：仅它切换，「剧本乙:角色甲」绝不受影响
    llm.set_entity_binding(id_a1, {"same_llm": False, "profile": "反派强档", "temperature": 0.35})
    eff_a1, m_a1 = llm.resolve_entity_config(entity_id=id_a1)
    _, m_b1_after = llm.resolve_entity_config(entity_id=id_b1)
    assert m_a1["profile"] == "反派强档" and eff_a1["temperature"] == 0.35
    assert m_b1_after["profile"] == "角色快档"


def test_02_room_sequential_and_cross_room_isolation(mb_env, monkeypatch):
    """同分场序贯接话 + 跨分场物理隔离 + 四层秘密物理边界。"""
    cards = {
        "角色甲": make_card("角色甲"),
        "角色乙": make_card("角色乙"),
        "角色丙": make_card("角色丙"),
    }
    snap = {
        "world": "测试剧本",
        "present": ["角色甲", "角色乙", "角色丙"],
        "scene": {"place": "大厅", "time": "子夜", "weather": "", "round": 1},
        "locations": {
            "角色甲": {"place": "大厅", "round": 1},
            "角色乙": {"place": "大厅", "round": 1},
            "角色丙": {"place": "书房", "round": 1},
        },
        "secrets": [
            {
                "owner": "角色甲",
                "content": "地下室暗格藏着账本原件",
                "bottom_line": "暴露即身败名裂",
                "state": "起疑",
                "known_by": [],
                "suspicions": [{"by": "角色乙", "clue": "鞋底沾着地下室灰土", "round": 1}],
            }
        ],
        "relations": {},
        "address": {},
        "states": {},
    }

    seen = {}

    def fake_complete(msgs, **kwargs):
        eid = kwargs.get("entity_id", "")
        seen[eid] = "\n".join(m.get("content", "") for m in msgs)
        if eid.endswith(":角色甲"):
            return json.dumps({
                "action": "speak", "move_to": "", "target": "角色乙",
                "line": "大厅暗语九九八一，听清楚了吗？", "gesture": "压低声音逼近一步",
            }, ensure_ascii=False)
        if eid.endswith(":角色乙"):
            return json.dumps({
                "action": "move", "move_to": "走廊", "target": "",
                "line": "先去走廊透口气。", "gesture": "转身推门离开",
            }, ensure_ascii=False)
        return json.dumps({
            "action": "observe", "move_to": "", "target": "",
            "line": "", "gesture": "独自翻看旧书页",
        }, ensure_ascii=False)

    monkeypatch.setattr(llm, "complete", fake_complete)
    events = list(multi_brain.run_multi_brain_round(
        sid="s_iso", snap=snap, cards_present=cards, world_entries=[], directive="雷声大作",
    ))

    # 同分场序贯可见 & 跨分场物理隔离
    assert "大厅暗语九九八一" in seen["char:测试剧本:角色乙"]
    assert "大厅暗语九九八一" not in seen["char:测试剧本:角色丙"]
    # 四层秘密边界
    assert "地下室暗格藏着账本原件" in seen["char:测试剧本:角色甲"]
    assert "地下室灰土" in seen["char:测试剧本:角色乙"]
    assert "地下室暗格藏着账本原件" not in seen["char:测试剧本:角色乙"]
    assert "地下室暗格藏着账本原件" not in seen["char:测试剧本:角色丙"]
    # 移动位置结算
    assert snap["locations"]["角色乙"]["place"] == "走廊"
    assert any(e["type"] == "round_settled" for e in events)


def test_03_retry_hint_and_no_fabrication(mb_env, monkeypatch):
    """坏 JSON 带 retry_hint 重试一次；仍失败则静默观察绝不编造假台词。"""
    cards = {"角色甲": make_card("角色甲")}
    snap = {
        "world": "测试剧本",
        "present": ["角色甲"],
        "scene": {"place": "大厅", "time": "", "weather": "", "round": 0},
        "locations": {"角色甲": {"place": "大厅", "round": 0}},
        "secrets": [], "relations": {}, "address": {}, "states": {},
    }
    attempts = []

    def bad_complete(msgs, **kw):
        attempts.append("\n".join(m.get("content", "") for m in msgs))
        return "非 JSON 垃圾输出"

    monkeypatch.setattr(llm, "complete", bad_complete)
    events = list(multi_brain.run_multi_brain_round(
        sid="s_bad", snap=snap, cards_present=cards, world_entries=[],
    ))
    assert len(attempts) == 2 and "上次输出未通过校验" in attempts[1]
    settled = [e for e in events if e["type"] == "round_settled"][0]
    assert settled["results"][0]["failed"] is True and settled["results"][0]["line"] == ""


def test_04_act_end_to_end_faithful_narrator(mb_env, monkeypatch):
    """/api/act 端到端闭环：角色脑真实决策 -> 写手忠实散文流式渲染。"""
    cards = {"角色甲": make_card("角色甲"), "角色乙": make_card("角色乙")}
    monkeypatch.setattr(store, "list_characters", lambda: ["角色甲", "角色乙"])
    monkeypatch.setattr(store, "load_card", lambda n: cards[n])
    monkeypatch.setattr(store, "load_world", lambda w="": [])
    monkeypatch.setattr(director, "reflect", lambda sid, snap, *a, **k: snap)
    monkeypatch.setattr(llm, "complete", lambda msgs, **kw: json.dumps({
        "action": "speak", "move_to": "", "target": "",
        "line": "这一局该摊牌了。", "gesture": "把茶盏重重放下",
    }, ensure_ascii=False))

    narrator_prompts = []

    def fake_stream(msgs, **kw):
        narrator_prompts.append("\n".join(m.get("content", "") for m in msgs))
        yield "茶盏重重落在案上，「这一局该摊牌了。」满室俱静。"

    monkeypatch.setattr(llm, "stream", fake_stream)

    sid = memory_mod.new(["角色甲", "角色乙"], scene_place="议事厅")
    app_mod.app.config["TESTING"] = True
    c = app_mod.app.test_client()
    resp = c.post("/api/act", json={"session": sid, "input": "门外脚步声渐近"})
    assert resp.status_code == 200

    sse = []
    for block in resp.get_data(as_text=True).split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                sse.append(json.loads(line[6:]))

    assert any("entity_start" in e for e in sse)
    assert any(e.get("turn_settled") for e in sse)
    done = [e for e in sse if e.get("done")]
    assert done and "摊牌了" in done[0]["reply"]
    assert narrator_prompts and "这一局该摊牌了" in narrator_prompts[0]


def test_05_active_consequences_and_location_lock(mb_env, monkeypatch):
    """激活旧账仅注入当事角色脑，且多脑本轮移动位置不被纪官反推覆盖。"""
    cards = {"角色甲": make_card("角色甲"), "角色乙": make_card("角色乙")}
    snap = {
        "world": "测试剧本",
        "present": ["角色甲", "角色乙"],
        "scene": {"place": "大厅", "time": "", "weather": "", "round": 2},
        "locations": {
            "角色甲": {"place": "大厅", "round": 1},
            "角色乙": {"place": "大厅", "round": 1},
        },
        "secrets": [], "relations": {}, "address": {}, "states": {},
    }
    seen = {}

    def fake_complete(msgs, **kw):
        eid = kw.get("entity_id", "")
        seen[eid] = "\n".join(m.get("content", "") for m in msgs)
        if eid.endswith(":角色甲"):
            return json.dumps({
                "action": "move", "move_to": "藏书阁", "target": "",
                "line": "", "gesture": "悄然离场",
            }, ensure_ascii=False)
        return json.dumps({
            "action": "observe", "move_to": "", "target": "",
            "line": "", "gesture": "静坐喝茶",
        }, ensure_ascii=False)

    monkeypatch.setattr(llm, "complete", fake_complete)
    list(multi_brain.run_multi_brain_round(
        sid="s_lock",
        snap=snap,
        cards_present=cards,
        world_entries=[],
        active_consequences=["角色甲 的秘密已被知晓：挪用公款"],
    ))
    assert "挪用公款" in seen["char:测试剧本:角色甲"]
    assert "挪用公款" not in seen["char:测试剧本:角色乙"]
    assert snap["locations"]["角色甲"] == {"place": "藏书阁", "round": 2, "source": "multi_brain"}

    # 模拟纪官反推把角色甲误报回「大厅」，验证多脑唯一真相源不被覆盖
    memory_mod.save("s_lock", snap)
    monkeypatch.setattr(director.llm, "complete", lambda *a, **k: json.dumps({
        "secret_exposures": [], "secret_suspicions": [], "handle_releases": [],
        "location_updates": [{"who": "角色甲", "place": "大厅"}],
        "state_updates": [],
    }, ensure_ascii=False))
    snap_after = director.reflect("s_lock", "角色甲在众人注视下悄然离场。", "无")
    assert snap_after["locations"]["角色甲"]["place"] == "藏书阁"
