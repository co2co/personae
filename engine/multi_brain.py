"""真实多脑分场博弈引擎（跨分场物理隔离 + 同分场序贯接话 -> 忠实写手散文渲染）。

核心不变量：
1. 物理级信息隔离：每个角色的上下文仅含其同场人员、自身角色卡、自身可见的秘密层级、
   自身亲历的历史事件（visible_to 过滤）以及仅用自身可见语料扫描的世界书。
2. 同分场序贯接话 + 跨分场隔离：同一房间内角色按序响应（后者可实时看到前者刚才的动作与台词），
   不同房间之间本轮完全互不可见。
3. 三层 LLM 继承路由：每个角色走 entity_id = char:<world>:<name>（默认继承 character_default -> 主 LLM）。
4. 不编造红线：解析失败带 retry_hint 重试一次；仍失败则标记为观察/静默，绝不伪造假台词。
"""

import json
import re
from pathlib import Path

import llm
import logger
import memory as memory_mod
import world as world_mod

VALID_ACTIONS = ("speak", "act", "move", "observe", "pass")
_ACTION_SEP = re.compile(r"[／/、,，;；|\s]+")


def events_path(sid: str) -> Path:
    folder = memory_mod.SESS_DIR / sid
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "events.jsonl"


def load_events(sid: str) -> list[dict]:
    p = events_path(sid)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def append_event(sid: str, ev: dict) -> None:
    p = events_path(sid)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def group_by_place(snap: dict, present: list[str], directive: str = "") -> list[tuple[str, list[str]]]:
    """按物理位置分场：主镜头（被指令点名处或人数最多处）排最前。"""
    default_place = ((snap.get("scene") or {}).get("place") or "").strip() or "主场景"
    locs = snap.get("locations") or {}
    groups: dict[str, list[str]] = {}
    for name in present:
        rec = locs.get(name) or {}
        place = (rec.get("place") or "").strip() or default_place
        groups.setdefault(place, []).append(name)

    def _priority(item: tuple[str, list[str]]):
        place, members = item
        mentioned = int(place in (directive or "") or any(m in (directive or "") for m in members))
        return (-mentioned, -len(members), place)

    return sorted(groups.items(), key=_priority)


def _extract_json_object(raw: str) -> dict | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text).strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(text[start:end + 1])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _normalize_action(raw_action) -> str:
    s = str(raw_action or "").strip().lower()
    for tok in _ACTION_SEP.split(s):
        if tok in VALID_ACTIONS:
            return tok
    return ""


def parse_character_decision(raw: str) -> tuple[dict | None, str]:
    obj = _extract_json_object(raw)
    if obj is None:
        return None, "输出不是合法单行 JSON 对象，请不要输出代码块或解释文字"
    action = _normalize_action(obj.get("action"))
    if not action:
        return None, f"action 非法（{obj.get('action')!r}），必须从 speak/act/move/observe/pass 中选一个"

    line = str(obj.get("line") or "").strip()[:180]
    gesture = str(obj.get("gesture") or "").strip()[:180]
    move_to = str(obj.get("move_to") or "").strip()[:60]
    target = str(obj.get("target") or "").strip()[:40]

    if action == "speak" and not line and not gesture:
        return None, "action=speak 时 line 或 gesture 不能同时为空"
    if action == "move" and not move_to:
        return None, "action=move 时必须填写具体的目的地 move_to"

    return {
        "action": action,
        "move_to": move_to,
        "target": target,
        "line": line,
        "gesture": gesture,
    }, ""


def _build_secret_boundary_for_char(char_name: str, secrets: list[dict]) -> str:
    """四层秘密信息边界：不知情者物理不注入，起疑者仅看线索不看真相。"""
    lines = []
    for s in secrets or []:
        owner = s.get("owner") or ""
        known_by = s.get("known_by") or []
        suspicions = [x for x in (s.get("suspicions") or []) if x.get("by") == char_name]
        bottom = (s.get("bottom_line") or "").strip()

        if owner == char_name:
            state = s.get("state") or "潜伏"
            item = f"- [你的私有底牌 · 状态:{state}] {s.get('content', '')}"
            if bottom:
                item += f"（暴露后果：{bottom}）"
            lines.append(item)
        elif char_name in known_by or s.get("state") == "已公开":
            item = f"- [你确已知晓的情报 · 关于{owner}] {s.get('content', '')}"
            if bottom:
                item += f"（后果：{bottom}）"
            lines.append(item)
        elif suspicions:
            clues = "；".join(str(x.get("clue") or "")[:80] for x in suspicions[-3:] if x.get("clue"))
            lines.append(f"- [你的怀疑线索 · 关于{owner}] {clues or '你察觉对方有异常'}（尚未证实真相，不可当作铁证）")
    if not lines:
        return ""
    return "[你掌握的秘密与情报边界（严禁越界知晓未列出的秘密）]\n" + "\n".join(lines)


def _build_perspective_history(char_name: str, events: list[dict], window: int = 10) -> list[dict]:
    """视角转换：仅取 char_name 在 visible_to 内的历史；自己 -> assistant，他人 -> user，合并连续同 role。"""
    visible = [ev for ev in (events or []) if char_name in (ev.get("visible_to") or [])]
    recent = visible[-window:]
    msgs = []
    for ev in recent:
        role = "assistant" if ev.get("actor") == char_name else "user"
        rd = ev.get("round", 0)
        place = ev.get("place") or ""
        actor = ev.get("actor") or ""
        parts = []
        if ev.get("gesture"):
            parts.append(ev["gesture"])
        if ev.get("line"):
            parts.append(f"「{ev['line']}」")
        if ev.get("action") == "move" and ev.get("move_to"):
            parts.append(f"（起身前往 {ev['move_to']}）")
        summary = " ".join(parts).strip() or "（静观其变）"
        text = f"[第{rd}回合·{place}] {actor}：{summary}" if role == "user" else f"[第{rd}回合·{place}] {summary}"
        if msgs and msgs[-1]["role"] == role:
            msgs[-1]["content"] += "\n" + text
        else:
            msgs.append({"role": role, "content": text})
    return msgs


def build_character_turn_messages(
    *,
    char_name: str,
    card: dict,
    place: str,
    peers_in_room: list[str],
    snap: dict,
    world_entries: list[dict],
    events: list[dict],
    room_so_far: list[dict],
    directive: str = "",
    active_consequences: list[str] | None = None,
    retry_hint: str = "",
) -> list[dict]:
    """构造单个角色本轮独立决策的 messages（单 system 块 + 物理信息隔离 + 末尾契约压轴）。"""
    visible_texts = []
    for ev in events or []:
        if char_name in (ev.get("visible_to") or []):
            seg = f"{ev.get('actor', '')} {ev.get('gesture', '')} {ev.get('line', '')}".strip()
            if seg:
                visible_texts.append(seg)
    for r_ev in room_so_far or []:
        seg = f"{r_ev.get('actor', '')} {r_ev.get('gesture', '')} {r_ev.get('line', '')}".strip()
        if seg:
            visible_texts.append(seg)

    rd = ((snap.get("scene") or {}).get("round") or 0) or 1
    scan_dir = f"{char_name} {place} {' '.join(peers_in_room)} {directive or ''}".strip()
    wb_hits = world_mod.scan(
        world_entries or [],
        visible_texts,
        directive=scan_dir,
        character=char_name,
        include_secret=False,
        round=rd,
    )
    wb_before = [e for e in wb_hits if not e.get("demo") and e.get("position", "before") != "after"]
    wb_after = [e for e in wb_hits if not e.get("demo") and e.get("position") == "after"]

    sys_parts = [
        "[沙盘物理规则]\n"
        "你是本剧中的独立角色。你只能感知自己当前所在地点内发生的事与同场人物，"
        "分处其他地点的人你听不见也看不见。严禁使用上帝视角，严禁替其他角色发言。"
    ]
    if wb_before:
        sys_parts.append(world_mod.render(wb_before))

    profile_lines = [f"[你的身份与人设：{char_name}]"]
    if card.get("description"):
        profile_lines.append(f"- 简介：{card['description']}")
    if card.get("personality"):
        profile_lines.append(f"- 性格：{card['personality']}")
    if card.get("core_desire"):
        profile_lines.append(f"- 核心渴望：{card['core_desire']}")
    if card.get("core_fear"):
        profile_lines.append(f"- 核心恐惧与底线：{card['core_fear']}")
    if (card.get("short_goal") or "").strip():
        profile_lines.append(f"- 短期意图：{card['short_goal'].strip()}")

    my_addrs = [
        f"{k.split('→', 1)[1].strip()} 叫作「{v}」"
        for k, v in (snap.get("address") or {}).items()
        if "→" in k and k.split("→", 1)[0].strip() == char_name and str(v).strip()
    ]
    if my_addrs:
        profile_lines.append("- 当面称呼：" + "；".join(my_addrs))

    my_rels = [
        f"对 {k.split('→', 1)[1].strip()}：{v}"
        for k, v in (snap.get("relations") or {}).items()
        if "→" in k and k.split("→", 1)[0].strip() == char_name and str(v).strip()
    ]
    if my_rels:
        profile_lines.append("- 既定关系：" + "；".join(my_rels))

    sys_parts.append("\n".join(profile_lines))

    sec_block = _build_secret_boundary_for_char(char_name, snap.get("secrets") or [])
    if sec_block:
        sys_parts.append(sec_block)

    # 仅注入与本角色直接相关的已激活旧账（保持信息边界，让当事人自主决策提防/报复/回避）
    my_cons = [c for c in (active_consequences or []) if char_name in str(c)]
    if my_cons:
        sys_parts.append(
            "[与你相关的已激活旧账（切忌装作无事发生）]\n"
            + "\n".join(f"- {c}" for c in my_cons)
        )

    sys_parts.append(
        "[表达与视角守恒]\n"
        "请严格以你自己的立场、性格、用词习惯与句长节奏做决策和开口；"
        "只基于你已知或亲历的事实行动，不要被其他角色的语气同化。"
    )

    messages = [{"role": "system", "content": "\n\n".join(sys_parts)}]
    messages.extend(_build_perspective_history(char_name, events, window=10))

    user_parts = []
    if wb_after:
        user_parts.append("[世界设定·此刻]\n" + "\n".join(f"- {e['content']}" for e in wb_after))
    if retry_hint.strip():
        user_parts.append(f"[上次输出未通过校验，本次必须修正]\n{retry_hint.strip()}")

    sc = snap.get("scene") or {}
    time_str = sc.get("time") or "时间未变"
    peers_str = "、".join(peers_in_room) if peers_in_room else "此刻此处只有你一人"
    scene_lines = [
        f"【此刻】第 {rd} 回合 ｜ 地点：{place} ｜ 时段：{time_str}",
        f"【同场在场者】{peers_str}",
    ]
    if directive and directive.strip():
        scene_lines.append(f"【外界动静 / 导演扰动】{directive.strip()}")

    if room_so_far:
        so_far_lines = []
        for item in room_so_far:
            seg = []
            if item.get("gesture"):
                seg.append(item["gesture"])
            if item.get("line"):
                seg.append(f"说：「{item['line']}」")
            if item.get("action") == "move" and item.get("move_to"):
                seg.append(f"（正准备前往 {item['move_to']}）")
            so_far_lines.append(f"- {item['actor']}：{' '.join(seg) or '沉默观察'}")
        scene_lines.append("【本回合刚才同场刚发生的事（你可以立刻回应）】\n" + "\n".join(so_far_lines))

    scene_lines.append(
        "【你的本轮决策与输出契约】\n"
        "请只输出一行合法 JSON，不要 markdown 代码块、不要解释文字：\n"
        '{"action":"speak|act|move|observe|pass","move_to":"若移动填具体地点否则空串","target":"对话或动作对象名(可空)","line":"你嘴里真正说出的台词(不开口留空，不带引号和名字前缀)","gesture":"此刻一个具体的动作或神态描写(一句话)"}'
    )
    user_parts.append("\n\n".join(scene_lines))
    messages.append({"role": "user", "content": "\n\n".join(user_parts)})
    return messages


def run_multi_brain_round(
    *,
    sid: str,
    snap: dict,
    cards_present: dict,
    world_entries: list[dict],
    directive: str = "",
    active_consequences: list[str] | None = None,
):
    """生成器：按「跨分场隔离 + 同分场序贯」依次驱动全部角色脑，逐个产出状态事件。"""
    world_name = (snap.get("world") or "").strip() or "default"
    present = list(cards_present.keys())
    rd = ((snap.get("scene") or {}).get("round") or 0) or 1
    events_history = load_events(sid)
    room_groups = group_by_place(snap, present, directive=directive)

    all_results = []
    pending_moves = []

    for place, members in room_groups:
        room_so_far = []
        for char_name in members:
            eid = llm.char_entity_id(world_name, char_name)
            st = llm.load_store()
            eff, meta = llm.resolve_entity_config(st, entity_id=eid)
            # 若角色自身及 character_default 均未显式覆写，则采用角色暗拍轻量默认参数
            ent_b = st.get("entities", {}).get(eid) or {}
            def_b = st.get("entities", {}).get("character_default") or {}
            has_custom_temp = ent_b.get("temperature") is not None or (
                ent_b.get("same_llm", True) and def_b.get("temperature") is not None
            )
            has_custom_max = ent_b.get("max_tokens") is not None or (
                ent_b.get("same_llm", True) and def_b.get("max_tokens") is not None
            )
            has_custom_think = ent_b.get("think") is not None or (
                ent_b.get("same_llm", True) and def_b.get("think") is not None
            )

            temp_override = None if has_custom_temp else 0.8
            max_tok_override = None if has_custom_max else 512
            think_override = None if has_custom_think else False

            yield {
                "type": "entity_start",
                "char": char_name,
                "entity_id": eid,
                "place": place,
                "profile": meta.get("profile", ""),
                "model": meta.get("model", ""),
            }

            peers = [m for m in members if m != char_name]
            card = cards_present.get(char_name) or {}

            decision = None
            retry_hint = ""
            failed_reason = ""
            for _ in range(2):
                msgs = build_character_turn_messages(
                    char_name=char_name,
                    card=card,
                    place=place,
                    peers_in_room=peers,
                    snap=snap,
                    world_entries=world_entries,
                    events=events_history,
                    room_so_far=room_so_far,
                    directive=directive,
                    active_consequences=active_consequences,
                    retry_hint=retry_hint,
                )
                try:
                    raw = llm.complete(
                        msgs,
                        temperature=temp_override,
                        max_tokens=max_tok_override,
                        timeout=60,
                        frequency_penalty=0.0,
                        presence_penalty=0.0,
                        enable_thinking=think_override,
                        entity_id=eid,
                    )
                except Exception as exc:
                    failed_reason = str(exc)
                    logger.warn("multi_brain", f"角色 {char_name} 决策调用失败：{exc}")
                    break

                parsed, err = parse_character_decision(raw)
                if parsed is not None:
                    decision = parsed
                    break
                retry_hint = err
                failed_reason = err

            if decision is None:
                decision = {
                    "action": "observe",
                    "move_to": "",
                    "target": "",
                    "line": "",
                    "gesture": "",
                    "failed": True,
                    "error": failed_reason,
                }
            else:
                decision["failed"] = False

            rec = {
                "round": rd,
                "place": place,
                "actor": char_name,
                "entity_id": eid,
                "profile": meta.get("profile", ""),
                "model": meta.get("model", ""),
                "visible_to": list(members),
                **decision,
            }
            all_results.append(rec)

            if not rec["failed"]:
                room_so_far.append(rec)
                append_event(sid, rec)
                if rec.get("action") == "move" and rec.get("move_to"):
                    pending_moves.append((char_name, rec["move_to"]))

            yield {
                "type": "entity_done",
                "char": char_name,
                "place": place,
                "action": rec["action"],
                "move_to": rec.get("move_to", ""),
                "profile": rec["profile"],
                "model": rec["model"],
                "failed": rec["failed"],
            }

    if pending_moves:
        locs = snap.setdefault("locations", {})
        for char_name, dest in pending_moves:
            locs[char_name] = {"place": dest, "round": rd, "source": "multi_brain"}
        memory_mod.save(sid, snap)

    yield {
        "type": "round_settled",
        "results": all_results,
        "room_groups": room_groups,
    }
