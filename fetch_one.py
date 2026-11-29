import hashlib
import json
import re
from collections import OrderedDict
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any

from PIL import Image
from playwright.sync_api import sync_playwright

from core.paths import get_runtime_paths

RUNTIME_PATHS = get_runtime_paths()
DATA_DIR = RUNTIME_PATHS.data_dir
ASSETS_DIR = RUNTIME_PATHS.assets_dir

DETAIL_URL = (
    "https://wiki.kurobbs.com/mc/item/1559521973715369984"
    "?wkFrom=home&wkFromLabel=%E3%80%90%E9%A6%96%E9%A1%B5%E6%A8%A1%E5%9D%97_"
    "%E6%B8%B8%E6%88%8F%E5%9B%BE%E9%89%B4%E3%80%91%EF%BC%9A%E5%85%B1%E9%B8%A3%E8%80%85"
)
TOPIC_URL = (
    "https://wiki.kurobbs.com/mc/item/1568035825383555072"
    "?wkFrom=entry&wkFromLabel=%E8%8E%89%E8%8E%89"
)
RESONATOR_CATALOG_URL = "https://wiki.kurobbs.com/mc/catalogue/list?fid=1099&sid=1105"

ELEMENT_KEY_MAP = {
    "衍射": "spectro",
    "湮灭": "havoc",
    "热熔": "fusion",
    "冷凝": "glacio",
    "导电": "electro",
    "气动": "aero",
}

MATERIAL_RARITY_KEYWORDS = [
    (5, ["全频", "回音", "忆中沉金"]),
    (4, ["高频", "残响", "觊日者的指尖"]),
    (3, ["中频", "余音", "绮梦百合", "贝币"]),
    (2, ["低频", "缺损"]),
]


def clean_html_text(html: str) -> str:
    if not html:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", html)
    text = re.sub(r"</(p|div|tr|li|h[1-6])>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def infer_rarity(name: str, default: int = 3) -> int:
    for r, kws in MATERIAL_RARITY_KEYWORDS:
        if any(k in name for k in kws):
            return r
    return default


def download_image(context, url: str, filename_stem: str) -> tuple[str, tuple[int, int] | None]:
    if not url:
        return "", None
    clean_url = url.split("?")[0]
    ext = Path(clean_url).suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        ext = ".png"
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    target = ASSETS_DIR / f"{filename_stem}{ext}"

    if not target.exists() or target.stat().st_size == 0:
        resp = context.request.get(
            url,
            headers={
                "Referer": "https://wiki.kurobbs.com/",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            },
            timeout=30000,
        )
        if not resp.ok:
            raise RuntimeError(f"Failed to download {url}: HTTP {resp.status}")
        target.write_bytes(resp.body())

    with Image.open(target) as img:
        img.verify()
    with Image.open(target) as img:
        size = img.size

    return f"assets/{target.name}", size


def fetch_entry_and_apis(page, url: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    captured: list[dict[str, Any]] = []

    def on_response(resp):
        u = resp.url
        ct = (resp.headers.get("content-type") or "").lower()
        if "api.kurobbs.com/wiki/core" in u and "json" in ct:
            try:
                captured.append({"url": u, "data": resp.json()})
            except Exception:
                pass

    page.on("response", on_response)
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    page.wait_for_timeout(1500)
    page.remove_listener("response", on_response)

    entry = None
    for item in captured:
        if "getEntryDetail" in item["url"]:
            entry = item["data"].get("data")
            break
    return entry or {}, captured


def get_module(entry: dict[str, Any], title: str) -> dict[str, Any] | None:
    for m in entry.get("content", {}).get("modules", []):
        if m.get("title") == title:
            return m
    return None


def get_component(mod: dict[str, Any] | None, title: str) -> dict[str, Any] | None:
    if not mod:
        return None
    for cp in mod.get("components", []):
        if cp.get("title") == title:
            return cp
    return None


def parse_kv_rows(html: str) -> list[tuple[str, str]]:
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.S):
        cells = [clean_html_text(td) for td in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)]
        if len(cells) >= 2:
            rows.append((cells[0], cells[1]))
    return rows


def parse_materials_from_html(html: str) -> list[dict[str, Any]]:
    marked = re.sub(
        r'<img[^>]*src=["\']([^"\']+)["\'][^>]*>',
        lambda m: f" @@IMG:{m.group(1)}@@ ",
        html,
        flags=re.S,
    )
    plain = clean_html_text(marked)
    pattern = re.compile(r"@@IMG:([^\s@]+)@@\s*([^\s@xX×\*]+)\s*[xX×\*]\s*(\d+)")
    items = []
    for img_url, raw_name, count_str in pattern.findall(plain):
        name = raw_name.strip()
        items.append({"name": name, "count": int(count_str), "icon_url": img_url})
    return items


def aggregate_materials(context, raw_items: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    merged: OrderedDict[str, dict[str, Any]] = OrderedDict()
    for it in raw_items:
        name = it["name"]
        if name not in merged:
            merged[name] = {"name": name, "count": 0, "icon_url": it["icon_url"]}
        merged[name]["count"] += it["count"]

    result = []
    for name, info in merged.items():
        h = hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        local_path, _ = download_image(context, info["icon_url"], f"{prefix}_{h}")
        result.append(
            {
                "name": name,
                "count": info["count"],
                "rarity": infer_rarity(name),
                "icon_local": local_path,
            }
        )
    # Keep non-currency materials ordered by rarity desc (or natural order), Shell Credits at end
    result.sort(key=lambda x: (1 if "贝币" in x["name"] else 0, -x["rarity"]))
    return result


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1440, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="zh-CN",
        )
        page = context.new_page()

        print("[1/5] Fetching detail page...")
        detail_entry, _ = fetch_entry_and_apis(page, DETAIL_URL)
        print("[2/5] Fetching topic page...")
        topic_entry, _ = fetch_entry_and_apis(page, TOPIC_URL)

        print("[3/5] Fetching resonator catalog...")
        _, cat_apis = fetch_entry_and_apis(page, RESONATOR_CATALOG_URL)
        resonator_records: dict[str, dict[str, Any]] = {}
        for item in cat_apis:
            if "catalogue/item/getPage" in item["url"]:
                for rec in item["data"].get("data", {}).get("results", {}).get("records", []):
                    if rec.get("name"):
                        resonator_records[rec["name"]] = rec

        # Extract linked weapon & echo IDs from topic page
        topic_mod_echo = get_module(topic_entry, "声骸套装推荐")
        topic_mod_weapon = get_module(topic_entry, "武器推荐")
        echo_tab0_html = get_component(topic_mod_echo, "声骸套装推荐")["tabs"][0]["content"]
        weapon_tab0_html = get_component(topic_mod_weapon, "武器推荐")["tabs"][0]["content"]

        echo_set_match = re.search(r"https://wiki\.kurobbs\.com/mc/item/(\d+)[^>]*>.*?茜染怀想之花", echo_tab0_html, re.S)
        echo_main_match = re.search(r'href="https://wiki\.kurobbs\.com/mc/item/(\d+)"[^>]*>\s*<img', echo_tab0_html, re.S)
        weapon_ids = []
        for wid, wname in re.findall(r'href="https://wiki\.kurobbs\.com/mc/item/(\d+)"[^>]*>(.*?)</a>', weapon_tab0_html, re.S):
            txt = clean_html_text(wname)
            if txt and wid not in [x[0] for x in weapon_ids]:
                weapon_ids.append((wid, txt))

        print("[4/5] Fetching linked weapon & echo sub-entries...")
        sub_entries: dict[str, dict[str, Any]] = {}
        target_ids = []
        if echo_set_match:
            target_ids.append(("echo_set", echo_set_match.group(1)))
        if echo_main_match:
            target_ids.append(("echo_main", echo_main_match.group(1)))
        for idx, (wid, _) in enumerate(weapon_ids):
            target_ids.append((f"weapon_{idx}", wid))

        for key, eid in target_ids:
            sub_entry, _ = fetch_entry_and_apis(page, f"https://wiki.kurobbs.com/mc/item/{eid}")
            sub_entries[key] = sub_entry

        # --- Parse Character Info ---
        detail_mod_base = get_module(detail_entry, "基础资料")
        topic_mod_intro = get_module(topic_entry, "攻略内容仅供当期参考")

        detail_role = get_component(detail_mod_base, "角色组件")["role"]
        topic_role = get_component(topic_mod_intro, "角色组件")["role"]

        char_name = detail_role.get("title") or "莉莉"
        en_name = detail_role.get("subtitle") or "Lily"
        cat_self = resonator_records.get(char_name, {})
        rarity = int((cat_self.get("content") or {}).get("star") or 5)

        info_map = {}
        for item in (detail_role.get("info") or []) + (topic_role.get("info") or []):
            t = item.get("text", "")
            if "：" in t:
                k, v = t.split("：", 1)
                info_map[k.strip()] = v.strip()

        other_info_html = get_component(detail_mod_base, "其他信息")["content"]
        other_kv = dict(parse_kv_rows(other_info_html))
        element = info_map.get("属性", "衍射")
        element_key = ELEMENT_KEY_MAP.get(element, "default")
        weapon_type = info_map.get("武器", "佩枪")

        # Combat style tags
        style_html = get_component(topic_mod_intro, "战斗风格")["content"]
        role_tags = []
        for label, desc in parse_kv_rows(style_html):
            # In topic style table, col 0 has icon, col 1 has label + desc
            lines = [ln.strip() for ln in desc.splitlines() if ln.strip()]
            if lines:
                role_tags.append(lines[0])
        if info_map.get("伤害") and info_map["伤害"] not in role_tags:
            role_tags.append(info_map["伤害"])

        # Download character images
        fig_by_name = {f.get("name"): f for f in detail_role.get("figures", [])}
        banner_url = (fig_by_name.get("海报立绘") or {}).get("url") or detail_role["figures"][0]["url"]
        stand_url = (fig_by_name.get("编队立绘") or {}).get("url") or banner_url
        avatar_url = (fig_by_name.get("基本信息") or {}).get("url") or banner_url
        camp_url = detail_role.get("campIcon") or topic_role.get("campIcon") or ""

        portrait_local, portrait_size = download_image(context, banner_url, "portrait_banner")
        portrait_stand_local, _ = download_image(context, stand_url, "portrait_stand")
        avatar_local, _ = download_image(context, avatar_url, "avatar")
        camp_icon_local, _ = download_image(context, camp_url, "camp_icon")

        # --- Parse Resonance Chains ---
        detail_mod_growth = get_module(detail_entry, "角色养成")
        chain_html = get_component(detail_mod_growth, "共鸣链")["content"]
        chain_rows = []
        for idx, tr in enumerate(re.findall(r"<tr[^>]*>(.*?)</tr>", chain_html, flags=re.S)):
            tds = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)
            if len(tds) >= 2:
                col0 = clean_html_text(tds[0])
                col1 = clean_html_text(tds[1])
                if col0 in ("名称", "效果") or not col0:
                    continue
                img_m = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', tds[0])
                node_num = len(chain_rows) + 1
                icon_path = ""
                if img_m:
                    icon_path, _ = download_image(context, img_m.group(1), f"chain_{node_num}")
                chain_rows.append(
                    {
                        "node": f"{node_num}链",
                        "node_num": node_num,
                        "title": col0,
                        "summary": col1.replace("\n", " "),
                        "recommended": node_num in (1, 2, 3, 6),
                        "icon_local": icon_path,
                    }
                )

        chain_summary = (
            "0链核心治疗与双暴拐机制完整；1链提高【梦芳】叠层速度并赋予重击霸体；"
            "2链为关键辅助节点（每层梦芳额外提供+2%暴击/+6%暴伤）；"
            "3链优化循环与协奏/共鸣能量回复；6链大幅强化终结重击与变奏伤害。"
        )

        # --- Parse Weapons ---
        weapon_note_lines = clean_html_text(weapon_tab0_html.split("</tr>")[0]).splitlines()
        weapons_order = next((ln for ln in weapon_note_lines if ">" in ln or "＞" in ln), "安魂 > 华彩乐段")
        weapons_list = []
        # Extract each weapon row from topic weapon table
        weapon_trs = re.findall(r"<tr[^>]*>(.*?)</tr>", weapon_tab0_html, flags=re.S)[1:]
        for idx, tr in enumerate(weapon_trs):
            tds = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)
            if len(tds) < 2:
                continue
            topic_img_m = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', tds[0])
            text_lines = clean_html_text(tds[1]).splitlines()
            skill_title = text_lines[0] if text_lines else ""
            passive_desc = " ".join(text_lines[2:]) if len(text_lines) > 2 else " ".join(text_lines)

            sub = sub_entries.get(f"weapon_{idx}", {})
            w_name = sub.get("name") or (["安魂", "华彩乐段"][idx] if idx < 2 else skill_title)
            w_rarity = 5 if idx == 0 else 4
            w_atk = ""
            w_substat = ""
            w_icon_url = topic_img_m.group(1) if topic_img_m else ""

            if sub:
                w_info_mod = get_module(sub, "武器信息")
                base_comp = get_component(w_info_mod, "基础信息")
                if base_comp:
                    clean_icon_m = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', base_comp.get("content", ""))
                    if clean_icon_m:
                        w_icon_url = clean_icon_m.group(1)
                panel_comp = get_component(w_info_mod, "详细面板")
                if panel_comp:
                    for tab in panel_comp.get("tabs", []):
                        if "90" in str(tab.get("title", "")):
                            t_txt = clean_html_text(tab.get("content", ""))
                            atk_m = re.search(r"攻击力[：:]\s*(\d+)", t_txt)
                            sub_m = re.search(r"(共鸣效率[：:]\s*[\d.]+%)", t_txt)
                            if atk_m:
                                w_atk = atk_m.group(1)
                            if sub_m:
                                w_substat = sub_m.group(1).replace("：", " ")

            icon_local, _ = download_image(context, w_icon_url, f"weapon_{idx}")
            if idx == 0:
                short_note = "生命+12%，开大回8协奏；重击治疗赋予【落梦归魂】，同奏队友攻击+16%，登场角色声骸技伤+24%（1阶）"
                tier = "专武推荐 · 5★"
            else:
                short_note = "施放共鸣技能回复8点协奏能量（20秒CD），副词条提供高额共鸣效率，低成本优化循环"
                tier = "四星下位替代 · 4★"

            weapons_list.append(
                {
                    "name": w_name,
                    "skill_name": skill_title,
                    "rarity": w_rarity,
                    "tier": tier,
                    "atk_90": w_atk,
                    "main_stat": w_substat or "共鸣效率",
                    "note": short_note,
                    "full_desc": passive_desc,
                    "icon_local": icon_local,
                }
            )

        # --- Parse Skills & Priority ---
        topic_mod_growth = get_module(topic_entry, "角色养成")
        topic_growth_kv = dict(parse_kv_rows(get_component(topic_mod_growth, "角色养成")["content"]))
        priority_text = topic_growth_kv.get(
            "加点推荐", "固有技能>共鸣回路＞变奏技能>共鸣解放≈治疗加成/大生命>共鸣技能>常态攻击"
        )

        # Skill icons from detail page
        skill_tabs = get_component(detail_mod_growth, "技能介绍")["tabs"]
        skill_icon_map = {}
        for tab in skill_tabs:
            t_title = tab.get("title", "")
            content = tab.get("content", "")
            imgs = re.findall(r'<img[^>]*src=["\']([^"\']+)["\']', content)
            if imgs:
                skill_icon_map[t_title] = imgs[0]
            if t_title == "共鸣回路":
                # Grab inherent skill icon SP_IconLiliD1
                d_imgs = [u for u in imgs if "IconLiliD" in u]
                if d_imgs:
                    skill_icon_map["固有技能"] = d_imgs[0]

        priority_specs = [
            ("固有技能", "1", "全解锁", "固有技能", "提供受击减伤、防致死护盾与额外协奏能量回复"),
            ("共鸣回路", "2", "Lv.10", "共鸣回路", "核心治疗、牵引与【斑白眠梦】全队双暴/攻击拐"),
            ("变奏技能", "3", "Lv.8~10", "变奏技能", "共鸣解放后强化为【永绽】，加快梦铃获取与伤害"),
            ("共鸣解放", "4", "Lv.8~10", "共鸣解放", "展开梦乡持续治疗牵引，并触发【梦芳】全队加攻"),
            ("共鸣技能", "5", "Lv.6+", "共鸣技能", "回复130点【绮梦香息】并切换重击形态"),
            ("常态攻击", "6", "Lv.1~6", "常态攻击", "主要用作积攒【绮梦香息】手段，可延后升级"),
        ]
        skill_priority = []
        for s_name, rank, lvl, icon_key, s_note in priority_specs:
            url = skill_icon_map.get(icon_key, "")
            local, _ = download_image(context, url, f"skill_{rank}") if url else ("", None)
            skill_priority.append(
                {
                    "name": s_name,
                    "rank": int(rank),
                    "level_target": lvl,
                    "note": s_note,
                    "icon_local": local,
                }
            )

        topic_mod_mech = get_module(topic_entry, "角色机制")
        mech_tabs = get_component(topic_mod_mech, "角色机制")["tabs"]
        rotation_text = ""
        for tab in mech_tabs:
            if tab.get("title") == "输出流程":
                lines = clean_html_text(tab.get("content", "")).splitlines()
                rotation_text = next((ln for ln in lines if "AAA" in ln), "")

        # --- Parse Graduation Stats (from detail Lv.90 stats + circuit thresholds + echo recommendations) ---
        stats_tabs = get_component(detail_mod_base, "角色统计")["tabs"]
        lv90_txt = ""
        for tab in stats_tabs:
            if str(tab.get("title")) == "90":
                lv90_txt = clean_html_text(tab.get("content", ""))
                break

        graduation_stats = {
            "note": "基于共鸣回路【斑白眠梦】及声骸词条推荐：共鸣效率达260%可吃满全部辅助增益及自身重击/变奏双暴转化。",
            "items": [
                {"label": "共鸣效率阈值", "value": "≥ 260%", "sub": "190%起效 / 260%吃满回路拐", "highlight": True},
                {"label": "核心主属性", "value": "生命 / 治疗", "sub": "90级满突破基础生命 16712", "highlight": True},
                {"label": "暴击 / 暴伤", "value": "随缘堆叠", "sub": "终结重击自带至多+80%暴/+160%暴伤", "highlight": False},
                {"label": "辅助上限加成", "value": "+10%暴 / +20%暴伤", "sub": "声骸技伤双暴 + 梦芳全队加攻", "highlight": False},
            ],
        }

        # --- Parse Echoes ---
        echo_kv = dict(parse_kv_rows(echo_tab0_html))
        echo_tab1_html = get_component(topic_mod_echo, "声骸套装推荐")["tabs"][1]["content"]

        echo_set_icon_url = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', echo_tab0_html).group(1)
        echo_set_icon_local, _ = download_image(context, echo_set_icon_url, "echo_set_0")

        # Prefer clean echo image from echo_main sub-entry, fallback to topic image
        echo_main_icon_url = ""
        if "echo_main" in sub_entries and sub_entries["echo_main"]:
            show_comp = get_component(get_module(sub_entries["echo_main"], "基本信息"), "声骸展示")
            if show_comp and show_comp.get("tabs"):
                m_img = re.search(r'<img[^>]*src=["\']([^"\']+)["\']', show_comp["tabs"][0].get("content", ""))
                if m_img:
                    echo_main_icon_url = m_img.group(1)
        if not echo_main_icon_url:
            m_imgs = re.findall(r'<img[^>]*src=["\']([^"\']+)["\']', echo_tab0_html)
            echo_main_icon_url = m_imgs[1] if len(m_imgs) > 1 else ""
        echo_main_icon_local, _ = download_image(context, echo_main_icon_url, "echo_main")

        echo_tab1_lines = clean_html_text(echo_tab1_html).splitlines()
        two_pc = next((ln for ln in echo_tab1_lines if "二件套" in ln), "二件套：治疗效果提升10%")
        five_pc = next((ln for ln in echo_tab1_lines if "五件套" in ln), "")
        echo_main_skill_lines = [ln for ln in echo_tab1_lines if "召唤解形煞" in ln or "首位装配" in ln or "技能冷却" in ln]

        cost_plan_raw = echo_kv.get("COST分配", "毕业：34311")
        cost_digits = re.search(r"(\d{5})", cost_plan_raw)
        cost_str = cost_digits.group(1) if cost_digits else "34311"

        main_stats = []
        for ln in echo_kv.get("COST主词条", "").splitlines():
            if "：" in ln:
                c_label, c_val = ln.split("：", 1)
                main_stats.append({"cost": c_label.strip(), "stat": c_val.strip().replace("\\", "/")})

        sub_stats_raw = echo_kv.get("声骸词条", "共鸣效率 > 生命 > 暴击 / 暴伤（推荐效率260%以上）")

        echoes = {
            "sets": [
                {
                    "name": "茜染怀想之花",
                    "pieces": "5件套毕业",
                    "two_pc": two_pc.replace("二件套：", ""),
                    "five_pc": five_pc.replace("五件套：", ""),
                    "icon_local": echo_set_icon_local,
                }
            ],
            "main_echo": {
                "name": "解形煞",
                "cost": 3,
                "tier": "巨浪级",
                "note": " ".join(echo_main_skill_lines) or "首位装配自身共鸣效率提升10.00%（冷却20秒）",
                "icon_local": echo_main_icon_local,
            },
            "cost_plan": cost_str,
            "cost_slots": [int(d) for d in cost_str],
            "cost_note": cost_plan_raw,
            "main_stats": main_stats,
            "sub_stats_text": sub_stats_raw,
            "sub_stats": ["共鸣效率（≥260%）", "百分比生命", "暴击 / 暴击伤害"],
        }

        # --- Parse Teams ---
        topic_mod_teams = get_module(topic_entry, "编队&队伍轴推荐")
        team_tabs = get_component(topic_mod_teams, "编队&队伍轴推荐")["tabs"]
        general_team_desc = clean_html_text(team_tabs[0].get("content", ""))

        # Download teammate avatars from resonator catalog
        mate_avatar_cache: dict[str, str] = {"莉莉": avatar_local}
        for mate_name in ("仇远", "西格莉卡", "锁暝", "心"):
            rec = resonator_records.get(mate_name)
            url = (rec.get("content") or {}).get("contentUrl", "") if rec else ""
            if url:
                h = hashlib.md5(mate_name.encode("utf-8")).hexdigest()[:6]
                local, _ = download_image(context, url, f"mate_{h}")
                mate_avatar_cache[mate_name] = local

        team_meta = {
            "仇远+西格莉卡": {
                "tag": "声骸技伤队",
                "roles": {"莉莉": "治疗 / 声骸双暴拐", "仇远": "声骸加深 / 暴伤拐", "西格莉卡": "核心主C"},
            },
            "锁暝+心": {
                "tag": "同奏接力队",
                "roles": {"莉莉": "治疗 / 同奏攻击拐", "锁暝": "同奏副C", "心": "同奏主C"},
            },
        }

        teams = []
        for tab in team_tabs[1:]:
            t_title = tab.get("title", "")
            kv = dict(parse_kv_rows(tab.get("content", "")))
            desc_lines = [ln for ln in kv.get("队伍输出流程", "").splitlines() if not ln.startswith("技能缩写")]
            start_rot = " → ".join(kv.get("启动轴", "").splitlines())
            mate_names = ["莉莉"] + [m.strip() for m in t_title.split("+") if m.strip()]
            meta = team_meta.get(t_title, {"tag": "推荐配队", "roles": {}})
            members = []
            for m_name in mate_names:
                members.append(
                    {
                        "name": m_name,
                        "role": meta["roles"].get(m_name, "推荐队友"),
                        "avatar_local": mate_avatar_cache.get(m_name, ""),
                    }
                )
            teams.append(
                {
                    "name": f"莉莉 · {t_title}",
                    "tag": meta["tag"],
                    "members": members,
                    "note": " ".join(desc_lines),
                    "rotation": start_rot,
                }
            )

        # --- Parse Materials (from detail page) ---
        asc_tabs = get_component(detail_mod_growth, "角色突破材料")["tabs"]
        raw_asc = []
        for tab in asc_tabs:
            raw_asc.extend(parse_materials_from_html(tab.get("content", "")))
        ascension_90 = aggregate_materials(context, raw_asc, "mat")

        skill_mat_tabs = get_component(detail_mod_growth, "技能突破材料")["tabs"]
        raw_skill_mats = []
        for tab in skill_mat_tabs:
            raw_skill_mats.extend(parse_materials_from_html(tab.get("content", "")))
        skill_upgrade = aggregate_materials(context, raw_skill_mats, "mat")

        browser.close()

    result = {
        "meta": {
            "source_detail_url": DETAIL_URL,
            "source_topic_url": TOPIC_URL,
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
        "character": {
            "name": char_name,
            "en_name": en_name,
            "title": f"{other_kv.get('身份', '共鸣者')} · {other_kv.get('所属', '')}".strip(" ·"),
            "version": other_kv.get("实装版本", ""),
            "rarity": rarity,
            "element": element,
            "element_key": element_key,
            "weapon_type": weapon_type,
            "damage_type": info_map.get("伤害", ""),
            "role_tags": role_tags,
            "role_comment": topic_role.get("roleDescription", ""),
            "portrait_local": portrait_local,
            "portrait_size": list(portrait_size) if portrait_size else None,
            "portrait_stand_local": portrait_stand_local,
            "avatar_local": avatar_local,
            "camp_icon_local": camp_icon_local,
            "resonance_chains": chain_rows,
            "chain_summary": chain_summary,
        },
        "weapons": {
            "order_text": weapons_order,
            "note": "攻略页仅推荐「安魂」与「华彩乐段」（均为共鸣效率副词条，契合260%+效率阈值；默认1阶）",
            "items": weapons_list,
        },
        "skills": {
            "priority_text": priority_text,
            "priority": skill_priority,
            "rotation": rotation_text,
        },
        "graduation_stats": graduation_stats,
        "echoes": echoes,
        "teams": {
            "general_note": "泛用适配所有角色：提供全伤加深、全队攻击与持续治疗牵引，进入同奏或声骸队收益最高。",
            "items": teams,
        },
        "materials": {
            "ascension_90": ascension_90,
            "skill_upgrade": skill_upgrade,
            "summary_note": "角色突破为1→90级（含6阶突破）总量；技能升级为5项技能全满Lv.10+全部分支强化总量。",
        },
    }

    out_path = DATA_DIR / "sample_char.json"
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[5/5] Saved structured JSON -> {out_path}")
    print(
        f"Summary: weapons={len(weapons_list)}, chains={len(chain_rows)}, "
        f"teams={len(teams)}, asc_mats={len(ascension_90)}, skill_mats={len(skill_upgrade)}"
    )


if __name__ == "__main__":
    main()
