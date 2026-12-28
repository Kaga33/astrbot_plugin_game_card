"""可选真实浏览器验收。在项目根目录用 python -m tools.check_offline_render 运行。

只使用临时合成档案，覆盖旧卡重绘、失败保留、库存图片、长数字排版与帮助卡缓存。
"""
from __future__ import annotations

import io
import json
import tempfile
from dataclasses import replace
from pathlib import Path

from core import RuntimePaths, get_adapter
from core.help_card import (
    export_help_html,
    render_help_card_png,
    render_help_html_file_to_png,
)
from core.material_steps import WW_SKILLS
from core.material_view import material_html, render_materials
from core.materials import CombinedQuery, MaterialQuery, build_plan, read_plan
from core.renderer import render_single_json
from core.upgrade_progress import build_progress


def check(paths: RuntimePaths) -> None:
    from PIL import Image
    from playwright.sync_api import sync_playwright

    game, name = "wuthering_waves", "离线样本"
    gp = paths.for_game(game)
    gp.ensure_dirs()
    icon = gp.shared_assets_dir / "mat_123456789abc.png"
    Image.new("RGBA", (56, 56), (32, 255, 109, 255)).save(icon)
    raw = {
        "meta": {"game_id": game, "fetched_at": "sample", "template_hash": "old", "ww_source_revision": 2},
        "character": {"name": name, "element": "热熔"},
        "materials": {
            "ascension_90": [
                {"name": "贝币", "count": 2700000, "icon_local": icon.relative_to(gp.data_dir).as_posix()},
                {"name": "需要两行展示的长名称材料", "count": 9},
            ],
            "skill_upgrade": [{"name": f"材料{i}", "count": i} for i in range(1, 14)],
        },
    }
    jp = gp.chars_dir / f"{name}.json"
    jp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    target, size = render_single_json(jp, data_dir=paths.data_dir, game_id=game)
    assert size[0] == 1800 and size[1] > 0, size
    good_json, good_png = jp.read_bytes(), target.read_bytes()
    assert json.loads(good_json)["meta"]["fetched_at"] == "sample"
    with Image.open(io.BytesIO(good_png)) as im:
        assert bytes((32, 255, 109)) * 8 in im.convert("RGB").tobytes(), "离线嵌入的材料图标未显示"
    print("完整卡片", size)
    query = MaterialQuery(game, (name,), picture=True)
    plan, _ = read_plan(query, get_adapter(game), paths, {"材料1": 1, "材料2": 3})
    assert plan.pages == 2 and plan.ready == 2
    with Image.open(io.BytesIO(render_materials(gp, plan))) as im:
        assert im.width == 1800
        print("材料清单", im.size)
    deficit = replace(plan, query=replace(query, deficit=True))
    partial = replace(plan, items=tuple(replace(item, partial=True) for item in plan.items))
    complete = replace(deficit, items=tuple(replace(item, held=item.need) for item in plan.items))
    # 每位的逐级合计都可验证。合并后超过单项输入上限，仍须完整显示数值。
    team_query = MaterialQuery(game, tuple("长名称样本·" * 6 + str(i) for i in range(4)), "突破",
                               picture=True, individual=((0, 6), (1, 5), (2, 4), (3, 6)))
    cards = [
        {"character": {"name": member}, "meta": {"game_id": game}, "materials": {
            "ascension_90": [{"name": "贝币", "count": 900_000_000_000}],
            "steps": {"ascension_90": {"突破": [{"贝币": 150_000_000_000}] * 6}},
        }} for member in team_query.names
    ]
    team = build_plan(team_query, "鸣潮", cards, {"贝币": 999_999_999_999})
    assert team.items[0].missing == 1_250_000_000_001 and len(team.items[0].contributions) == 4
    team = replace(team, saved_name="长计划名" * 5, trial=True)
    combined = build_plan(CombinedQuery(tuple(("长计划名" * 4 + str(i), team_query.target())
                                            for i in range(4))), "鸣潮", cards)
    assert combined.items[0].duplicate == 3 * combined.items[0].need
    progress = build_progress(team_query, "鸣潮", cards, {"贝币": 999_999_999_999})
    shared = build_progress(combined.query, "鸣潮", cards, {})
    # 最长技能区间，四个计划共八名角色。另验单人全部达标时没有下一步。
    skill = MaterialQuery(game, (name,), "技能", interval=(1, 10))
    owners = tuple("技能样本·" * 6 + str(i) for i in range(8))
    skills = CombinedQuery(tuple((f"第{i + 1}队", replace(skill, names=owners[i * 2:i * 2 + 2])) for i in range(4)))
    skill_cards = [
        {"character": {"name": owner}, "meta": {"game_id": game}, "materials": {
            "skill_upgrade": [{"name": "贝币", "count": 50}],
            "steps": {"skill_upgrade": {slot: [{"贝币": 1}] * 9 for slot in WW_SKILLS} | {"分支": [{"贝币": 5}]}},
        }} for owner in owners
    ]
    full_team = build_progress(skills, "鸣潮", skill_cards, {"贝币": 320})
    done = build_progress(replace(skill, names=owners[:1]), "鸣潮", skill_cards[:1], {"贝币": 45})
    assert full_team.progress.completed == 64 and full_team.rows[0].missing == 40
    assert done.progress.completed == done.progress.total == 9 and not done.rows
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 900, "height": 1200}, offline=True)
            requests = []
            page.on("request", lambda req: requests.append(req.url[:80]))
            for case in (plan, replace(plan, query=replace(query, page=2)), deficit, partial, complete, team, combined,
                         progress, shared, full_team, done):
                page.set_content(material_html(gp, case), wait_until="load")
                page.evaluate("() => document.fonts.ready")
                checked = page.evaluate("""() => {
                    const root = document.getElementById('card-root');
                    const numbers = [...root.querySelectorAll('article .value')];
                    const inside = [...root.querySelectorAll('*')].every(el => {
                        const box = el.getBoundingClientRect();
                        return box.left >= -0.1 && box.right <= root.offsetWidth + 0.1 &&
                            (!el.clientWidth || el.scrollWidth <= el.clientWidth + 1);
                    });
                    return [root.offsetWidth, root.querySelectorAll('article').length,
                            inside, root.querySelectorAll('.goal').length,
                            [...document.images].every(i => i.complete && i.naturalWidth > 0),
                            numbers.every(i => i.scrollWidth <= i.clientWidth + 1 &&
                              i.offsetHeight <= parseFloat(getComputedStyle(i).lineHeight) + 1 &&
                              parseFloat(getComputedStyle(i).fontSize) >= 11)];
                }""")
                goals = 0 if case.combined or case.progress else len(case.query.individual)
                assert checked == [900, len(case.rows), True, goals, True, True], checked
                if case.progress:
                    members = case.progress.members
                    assert page.locator(".track strong").all_text_contents() == [m.name for m in members]
                    assert page.locator(".levels .paid").count() == case.progress.completed
                    assert page.locator(".levels .next").count() == sum(m.reached < m.end for m in members)
                    assert page.locator(".levels span:not(.from)").count() == case.progress.total
                    assert page.locator(".complete").count() == int(not case.rows)
                    assert "保存计划" not in page.locator("footer").inner_text()
                    if case.combined:
                        assert "、".join(case.query.titles) in page.locator(".game").text_content()
                elif case.combined:
                    assert page.locator(".plans b").all_text_contents() == list(case.query.titles)
                    assert "保存计划" not in page.locator("footer").inner_text()
                if case.progress_hint:
                    assert case.progress_hint in page.locator("footer").text_content()
                if case.saved_name:
                    assert case.saved_name in page.locator(".game").inner_text()
                if case.trial:
                    assert case.trial_hint in page.locator("footer").text_content()
                if case.rows:
                    assert case.detail_command in page.locator("footer").inner_text()
            assert not requests, requests
        finally:
            browser.close()
    for failure in ("损坏", "丢失"):
        if failure == "损坏":
            icon.write_bytes(b"corrupt")
        else:
            icon.unlink()
        try:
            render_single_json(jp, data_dir=paths.data_dir, game_id=game)
        except (OSError, RuntimeError, ValueError):
            assert good_json == jp.read_bytes() and good_png == target.read_bytes()
        else:
            raise AssertionError(f"资产{failure}时不应替换旧图")
    help_png, hit = render_help_card_png(runtime_paths=paths)
    assert not hit and render_help_card_png(runtime_paths=paths) == (help_png, True)
    html = export_help_html(paths.output_dir / "sample.html", runtime_paths=paths)
    exported = paths.output_dir / "exported.png"
    size = render_help_html_file_to_png(html, exported)
    assert size[0] == 1800 and exported.read_bytes() == help_png.read_bytes()
    print("帮助卡", size)
    print("离线渲染、翻页、长数字、升级进度、坏图保护和帮助卡校验通过")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        check(RuntimePaths.from_data_dir(Path(folder)))
