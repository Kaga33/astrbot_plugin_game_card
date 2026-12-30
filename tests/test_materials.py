"""清单计算、个人库存和离线 CLI。"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from unittest.mock import patch

from cli import main
from core import RuntimePaths, discover_adapters, get_adapter
from core.inventory import InventoryStore, inventory_text, parse_updates
from core.material_steps import GROUPS
from core.material_view import material_html, render_materials
from core.materials import (
    CombinedQuery,
    MaterialError,
    MaterialQuery,
    build_plan,
    parse_query,
    read_plan,
    select,
)
from core.upgrade_progress import build_progress

WW = "wuthering_waves"


def profile(name="长离", gid=WW, *, extra=0):
    asc = {"wuthering_waves": "ascension_90", "zzz": "ascension_60", "nte": "ascension"}[gid]
    mats = {
        asc: [{"name": "贝币", "count": 63}, {"name": "素材", "count": 5}],
        "skill_upgrade": [{"name": "贝币", "count": 100}] + [
            {"name": f"材料{i:02}", "count": i} for i in range(1, extra + 1)
        ],
    }
    if gid == WW:
        mats["steps"] = {asc: {"突破": [{"贝币": 1, "素材": 5}] + [{"贝币": 2 ** i} for i in range(1, 6)]}}
    elif gid == "zzz":
        # 清单、队号及库存用例需要一份可核实的完整晋升表，旧卡另用原始结构覆盖。
        mats["steps"] = {asc: {"晋升": [{"贝币": 3, "素材": 5}] + [{"贝币": 2 ** i} for i in range(2, 6)]}}
    return {"character": {"name": name}, "meta": {"game_id": gid}, "materials": mats}


def store_card(paths, data):
    gp = paths.for_game(data["meta"]["game_id"])
    gp.ensure_dirs()
    p = gp.chars_dir / (data["character"]["name"] + ".json")
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def query(args):
    return parse_query(args, discover_adapters())


class PlanTests(unittest.TestCase):
    def test_rover_shares_ascension_but_not_skills_across_elements(self):
        first = "漂泊者-女-导电"
        for second, same in (("漂泊者-男-导电", True), ("漂泊者-男-气动", False)):
            names = (first, second)
            cards = [profile(n) for n in names]
            for group in ("", "突破", "技能"):
                singles = CombinedQuery(tuple((n, MaterialQuery(WW, (n,), group)) for n in names))
                for target in (MaterialQuery(WW, names, group), singles):
                    with self.subTest(second=second, target=target):
                        if not same and group == "技能":
                            self.assertEqual(build_plan(target, "鸣潮", cards).items[0].need, 200)
                        else:
                            with self.assertRaisesRegex(MaterialError, "同一形态" if same else "共用突破"):
                                build_plan(target, "鸣潮", cards)
            interval = MaterialQuery(WW, names, "突破", interval=(0, 2))
            with self.assertRaisesRegex(MaterialError, "同一形态" if same else "共用突破"):
                build_progress(interval, "鸣潮", cards, {})

    def test_rover_combined_plan_accepts_one_ascension_and_two_skill_sets(self):
        first, second = "漂泊者-女-导电", "漂泊者-女-气动"
        # 只算一次突破，两种属性分别算技能。相同全名的交叠阶段仍按原逻辑合并。
        plan = CombinedQuery((
            ("主", MaterialQuery(WW, (first,))),
            ("副", MaterialQuery(WW, (second,), "技能")),
            ("再查", MaterialQuery(WW, (first,), "突破", interval=(0, 2))),
        ))
        result = build_plan(plan, "鸣潮", [profile(first), profile(second)])
        self.assertEqual({item.name: item.need for item in result.items}, {"贝币": 263, "素材": 5})

    def test_rover_skill_progress_tracks_different_elements_independently(self):
        names = ("漂泊者-男-导电", "漂泊者-女-湮灭")
        cards = [profile(name) for name in names]
        for card in cards:
            steps = {slot: [{"贝币": 2} for _ in range(9)] for slot in GROUPS[WW][1].slots}
            card["materials"]["steps"]["skill_upgrade"] = {**steps, "分支": [{"贝币": 10}]}
        query = CombinedQuery(tuple((name, MaterialQuery(WW, (name,), "技能", "共鸣技能", (1, 4)))
                                    for name in names))
        members = build_progress(query, "鸣潮", cards, {"贝币": 4}).progress.members
        self.assertEqual([(m.reached, m.solo) for m in members], [(2, 3), (2, 3)])

    def test_from_command_normalizes_aliases_and_preserves_options(self):
        q = query("ww 长离、安娜　普攻 4～7 图片 缺口 第2页")
        self.assertEqual(q.names, ("长离", "安娜"))
        self.assertEqual(select(q).label, "常态攻击 4 → 7 级")
        self.assertEqual(query(q.command("鸣潮").removeprefix("/card 材料 ")), q)
        self.assertEqual(query("异环 妮夏 技能 6至10").interval, (6, 10))
        self.assertEqual(select(query("zzz 星见雅 突破 0-5")).label, "晋升 0 → 5 阶")

    def test_invalid_requests_never_produce_an_unrelated_total(self):
        for args in (
            "", "鸣潮", "鸣潮 甲 乙 丙 丁 戊", "鸣潮 长离 突破 3-2", "鸣潮 长离 0-2",
            "鸣潮 长离 技能 0-10", "鸣潮 长离 突破 0-7", "鸣潮 长离 技能 分支 1-2",
            "鸣潮 长离 普攻 共鸣技能", "终末地 小刻 技能 1-10", "终末地 小刻 专精 0-4",
            "绝区零 星见雅 技能 1-2", "绝区零 星见雅 专精", "异环 妮夏 突破 技能",
            "异环 妮夏 技能 1-3 4-6", "异环 妮夏 图片 文字", "异环 妮夏 第0页",
            "异环 妮夏 第2页 第3页", "异环 妮夏 突破 6", "x" * 513,
        ):
            with self.subTest(args=args), self.assertRaises(MaterialError):
                select(query(args))

    def test_cross_group_aggregate_deducts_stock_only_once(self):
        q = query("鸣潮 长离 安娜")
        stock = {"贝币": 300, "素材": 11, "不存在": 12}
        plan = build_plan(q, "鸣潮", [profile(), profile("安娜")], stock)
        self.assertEqual([(r.name, r.need, r.missing) for r in plan.rows], [("贝币", 326, 26), ("素材", 10, 0)])
        self.assertEqual(plan.ready, 1)
        deficit = replace(plan, query=replace(q, deficit=True))
        self.assertEqual(len(deficit.rows), 1)
        self.assertNotIn("2=5", deficit.text())
        self.assertNotIn("素材", deficit.text())
        self.assertEqual(stock["贝币"], 300)

    def test_per_member_ranges_match_independent_plans_and_deduct_stock_once(self):
        q = query("ww 长离、安娜 突破 0到2 2→5 缺口 图片")
        self.assertEqual(q.individual, ((0, 2), (2, 5)))
        self.assertEqual(query(q.command("鸣潮").removeprefix("/card 材料 ")), q)
        cards = [profile(), profile("安娜")]
        result = build_plan(q, "鸣潮", cards, {"贝币": 4, "素材": 5})
        self.assertEqual([(r.name, r.need, r.missing) for r in result.rows], [("贝币", 31, 27)])
        self.assertIn("长离 0→2 阶、安娜 2→5 阶", result.text())
        self.assertEqual(result.ready, 1)
        for i, card in enumerate(cards):
            with self.subTest(i=i):
                legacy = deepcopy(cards)
                legacy[i]["materials"].pop("steps")
                with self.assertRaisesRegex(MaterialError, q.names[i]):
                    build_plan(q, "鸣潮", legacy)
        self.assertIn("级", query("鸣潮 甲 乙 技能 1-3 8-10").goals[0][1])
        self.assertIn("阶", query("终末地 甲 乙 战技 专精 0-1 2-3").goals[1][1])

    def test_per_member_rejects_wrong_quantity_or_one_invalid_range(self):
        for args in ("鸣潮 甲 乙 丙 突破 1-3 1-4", "鸣潮 甲 乙 突破 0-1 1-2 2-3",
                     "鸣潮 甲 乙 技能 1-3 0-5", "终末地 甲 乙 专精 0-1 2-4",
                     "绝区零 甲 乙 主动技能 1-3 1-2", "鸣潮 甲 乙 0-3 2-6"):
            with self.subTest(args=args), self.assertRaises(MaterialError):
                select(query(args))
        with self.assertRaisesRegex(MaterialError, "安娜"):
            select(query("鸣潮 长离 安娜 突破 2-4 3-7"))
        with self.assertRaises(MaterialError):
            select(replace(query("鸣潮 长离 安娜 突破 2-4 3-6"), interval=(0, 4)))
        with self.assertRaises(MaterialError):
            parse_query("长离 突破 2-4", [], game_id=WW, fixed_names=("安娜",))

    def test_all_four_games_match_sums_from_separate_intervals_and_slots(self):
        names = ("甲", "乙", "丙", "丁")
        for gid, groups in GROUPS.items():
            for group in groups:
                if not group.end:
                    continue
                goals = ((group.start, group.end), (group.start, group.start + 1),
                         (group.end - 1, group.end), (group.start + 1, group.end))
                cards = []
                for i, name in enumerate(names):
                    rows = {key: [{"通用": j + 1, name: i + 2} for j in range(group.start, group.end)]
                            for key in group.slots}
                    rows.update({key: [{"额外": 23}] for key in group.extras})
                    sums = sum((Counter(row) for levels in rows.values() for row in levels), Counter())
                    cards.append({"character": {"name": name}, "meta": {"game_id": gid},
                                  "materials": {"steps": {group.key: rows}, group.key: [
                                      {"name": k, "count": v} for k, v in sums.items()]}})
                for slot in ("", *group.slots) if len(group.slots) > 1 else ("",):
                    with self.subTest(game=gid, group=group.title, slot=slot):
                        combined = MaterialQuery(gid, names, group.title, slot, individual=goals)
                        result = build_plan(combined, gid, cards, {"通用": 1})
                        expected = Counter()
                        for name, goal, card in zip(names, goals, cards, strict=True):
                            single = MaterialQuery(gid, (name,), group.title, slot, goal)
                            expected.update({r.name: r.need for r in build_plan(single, gid, [card]).items})
                        self.assertNotIn("额外", expected)
                        self.assertEqual({r.name: r.need for r in result.items}, dict(expected))
                        self.assertEqual(sum(r.missing for r in result.items), sum(expected.values()) - 1)

    def test_duplicate_or_missing_roles_and_wrong_identity_stop_whole_batch(self):
        q = query("鸣潮 长离 安娜")
        for card in [None, {}, profile("长离"), profile("安娜", "zzz"), profile("安娜") | {"materials": {}}]:
            with self.assertRaises(MaterialError):
                build_plan(q, "鸣潮", [profile(), card])
        with self.assertRaises(MaterialError):
            build_plan(replace(q, names=("长离", "长离")), "鸣潮", [profile()] * 2)
        with self.assertRaises(MaterialError):
            build_plan(q, "鸣潮", [profile()])

    def test_malformed_counts_never_become_free_or_ready(self):
        for raw in [0, -1, "10", 4.0, True, {}, None, 10 ** 13]:
            data = profile()
            data["materials"]["ascension_90"][1]["count"] = raw
            plan = build_plan(query("鸣潮 长离 突破 缺口"), "鸣潮", [data], {"贝币": 63, "素材": 99})
            self.assertTrue(plan.warnings)
            self.assertEqual(plan.ready, 1)
            self.assertEqual(plan.rows[0].balance, "待核")
            self.assertEqual(plan.rows[0].amount_text, "待补")
            self.assertNotIn("缺 待核", plan.text())
        data = profile()
        data["materials"]["ascension_90"].append({"name": "素材", "count": 6})
        plan = build_plan(query("鸣潮 长离 突破 缺口"), "鸣潮", [data])
        self.assertFalse(plan.items[-1].ready)
        self.assertTrue(plan.items[-1].partial)

    def test_pending_and_partial(self):
        data = profile("星见雅", "zzz")
        q = query("zzz 星见雅")
        data["meta"]["hoyowiki_materials_pending"] = True
        with self.assertRaisesRegex(MaterialError, "暂无"):
            build_plan(q, "绝区零", [data])
        data["meta"] = {"hoyowiki_materials_partial": ["skill_upgrade"]}
        plan = build_plan(q, "绝区零", [data], {"贝币": 200})
        self.assertTrue(plan.warnings)
        self.assertEqual(plan.items[0].amount_text, "≥163")
        self.assertEqual(plan.items[0].balance, "待核")
        self.assertEqual(plan.ready, 0)
        self.assertFalse(build_plan(replace(q, group="晋升"), "绝区零", [data]).warnings)
        self.assertIn("估算", plan.note)

    def test_legacy_cards_support_group_totals_without_fabricating_levels(self):
        q = query("鸣潮 长离 突破")
        data = profile()
        data["materials"].pop("steps")
        self.assertEqual(build_plan(q, "鸣潮", [data]).items[0].need, 63)
        with self.assertRaisesRegex(MaterialError, "不能拆分"):
            build_plan(replace(q, interval=(0, 1)), "鸣潮", [data])

    def test_older_zzz_cards_do_not_promise_a_complete_inventory(self):
        data = profile("星见雅", "zzz")
        data["meta"]["schema_version"] = 2
        plan = build_plan(query("zzz 星见雅 缺口"), "绝区零", [data], {"贝币": 999, "素材": 99})
        self.assertIn("旧版档案", plan.text())
        self.assertEqual(plan.ready, 0)
        self.assertEqual([row.balance for row in plan.rows], ["待核", "待核"])
        self.assertNotIn("全部备齐", plan.text())

    def test_pagination_after_deficit_filter(self):
        q = query("鸣潮 长离 第2页 缺口")
        plan = build_plan(q, "鸣潮", [profile(extra=14)], {"素材": 5, "材料03": 99})
        self.assertEqual([item.name for item in plan.rows], ["材料13", "材料14"])
        self.assertEqual(plan.ready, 2)
        self.assertEqual(plan.pages, 2)
        self.assertIn("01 材料13", plan.text())
        self.assertIn("上一页", plan.navigation)
        self.assertNotIn("下一页", plan.navigation)
        self.assertIn("超出范围", replace(plan, query=replace(q, page=3)).text())


class LocalRecords(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = RuntimePaths.from_data_dir(tmp.name)
        self.store = InventoryStore(self.paths)
        self.scope = ("test:group:private-sid", "private-user-id")

    def test_inventory_is_opt_in_absolute_and_private(self):
        store = self.store
        self.assertEqual(store.read(self.scope), {})
        self.assertFalse(store.folder.exists())
        self.assertEqual(store.set_amounts(self.scope, WW, {"贝币": 20, "素材": 3}), 2)
        self.assertEqual(store.set_amounts(self.scope, WW, {"贝币": 20, "素材": 4}), 1)
        file = next(store.folder.glob("*.json"))
        for identifier in self.scope:
            self.assertNotIn(identifier, file.name + file.read_text(encoding="utf-8"))
        self.assertEqual(InventoryStore(self.paths).read(self.scope)[WW], {"贝币": 20, "素材": 4})
        self.assertFalse(store.read(("other", self.scope[1])))
        self.assertFalse(store.read((self.scope[0], "other")))
        store.set_amounts(self.scope, "nte", {"素材": 11})
        store.set_amounts(self.scope, WW, {"贝币": 0})
        self.assertEqual(store.clear(self.scope, WW), 1)
        self.assertEqual(store.read(self.scope), {"nte": {"素材": 11}})
        self.assertEqual(store.clear(self.scope, None), 1)
        self.assertFalse(file.exists())
        with self.assertRaises(MaterialError):
            store.read(("", "id"))

    def test_checked_batch_and_read_pagination(self):
        labels = ["贝币", "声核"]
        self.assertEqual(parse_updates("01＝100，声核=6", labels), {"贝币": 100, "声核": 6})
        for raw in ("1=3万 2=6", "贝币=30,000, 声核＝6", "1=30，000，2=6", "1=3.0000万、2=0.0006万"):
            self.assertEqual(parse_updates(raw, labels), {"贝币": 30000, "声核": 6})
        self.assertEqual(parse_updates("1=3.1405万，2=1,999,001", labels), {"贝币": 31405, "声核": 1999001})
        for ts in ("0=5", "3=1", "1=-1", "1=3 2=?", "1=3 01=4", "声核=5 2=1", "1=4000000000000",
                   "其他=1", "1=0.00009万", "1=0.5", "2=1,23", "2=0.5k", "1=100000001万"):
            with self.subTest(ts=ts), self.assertRaises(MaterialError):
                parse_updates(ts, labels)
        data = {WW: {f"材料{i:02}": i for i in range(1, 24)}}
        self.assertIn("/card 库存 鸣潮 第2页", inventory_text(data, {WW: "鸣潮"}, WW))
        self.assertNotIn("材料20", inventory_text(data, {WW: "鸣潮"}, WW, 2))
        with self.assertRaises(MaterialError):
            inventory_text(data, {WW: "鸣潮"}, WW, 3)

    def test_bad_file_backup_and_failed_write(self):
        store = self.store
        store.set_amounts(self.scope, WW, {"贝币": 1})
        with patch("core.user_records.durable_write_text", side_effect=OSError), self.assertRaises(OSError):
            store.set_amounts(self.scope, WW, {"贝币": 8})
        self.assertEqual(store.read(self.scope), {WW: {"贝币": 1}})
        path = next(store.folder.glob("*.json"))
        path.write_text('{"format":1,"games":{"zzz":{"丁尼":true}}}', encoding="utf-8")
        with self.assertRaisesRegex(MaterialError, "备份"):
            store.set_amounts(self.scope, WW, {"贝币": 8})
        self.assertFalse(path.exists())
        self.assertIn("true", next(store.folder.glob("*.corrupt-*")).read_text(encoding="utf-8"))

    def test_simultaneous_updates_preserve_independent_items(self):
        def update(n):
            InventoryStore(self.paths).set_amounts(self.scope, WW, {f"材料{n}": n})
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(update, range(1, 17)))
        self.assertEqual(self.store.read(self.scope)[WW], {f"材料{n}": n for n in range(1, 17)})

    def test_ambiguous_inventory_is_backed_up_before_mark_ready(self):
        self.store.folder.mkdir(parents=True)
        original = self.store._path(self.scope)
        raw = '{"format":1,"games":{"wuthering_waves":{"贝币":73,"贝币":23}}}'
        original.write_text(raw, encoding="utf-8")
        with self.assertRaisesRegex(MaterialError, "备份"):
            self.store.mark_ready(self.scope, WW, {"贝币": 50})
        self.assertFalse(original.exists())
        self.assertEqual(next(self.store.folder.glob("*.corrupt-*")).read_text(encoding="utf-8"), raw)

    def test_concurrent_ready_uses_maximum_and_can_be_corrected_by_explicit_count(self):
        def ready(n):
            return InventoryStore(self.paths).mark_ready(self.scope, WW, {"贝币": n, "素材": 50 - n})

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(ready, [3, 12, 41, 9, 2, 39, 18, 14]))
        self.assertEqual(self.store.read(self.scope)[WW], {"贝币": 41, "素材": 48})
        with patch("core.user_records.durable_write_text", side_effect=AssertionError):
            self.assertEqual(self.store.mark_ready(self.scope, WW, {"贝币": 30}), {})
        for value in (True, 0, -1, 1.7, 10**12 + 1):
            with self.assertRaises(MaterialError):
                self.store.mark_ready(self.scope, WW, {"贝币": 100, "素材": value})
        self.assertEqual(self.store.read(self.scope)[WW]["贝币"], 41)
        self.assertEqual(self.store.set_amounts(self.scope, WW, {"贝币": 20}), 1)
        self.assertEqual(self.store.read(self.scope)[WW]["贝币"], 20)

    def test_changed_json_and_symlinks_invalidate_menu(self):
        data = profile()
        path = store_card(self.paths, data)
        adapter = get_adapter(WW)
        _, menu = read_plan(query("ww 长离"), adapter, self.paths)
        self.assertTrue(menu.current(adapter, self.paths))
        with patch.object(adapter, "allows_card_delivery", return_value=False):
            self.assertFalse(menu.current(adapter, self.paths))
        other = deepcopy(data)
        other["materials"]["skill_upgrade"][0]["count"] = 658
        store_card(self.paths, other)
        self.assertFalse(menu.current(adapter, self.paths))
        outside = path.parents[1] / "elsewhere.json"
        path.rename(outside)
        try:
            path.symlink_to(outside)
        except OSError:
            self.skipTest("需要文件链接支持")
        with self.assertRaises(MaterialError):
            read_plan(query("ww 长离"), adapter, self.paths)
        with self.assertRaises(MaterialError):
            read_plan(MaterialQuery(WW, ("../角色",)), adapter, self.paths)

    def test_image_reads_only_assigned_files_and_current_page(self):
        data = profile(extra=15)
        valid = "assets/shared/mat_abcdef012345.png"
        data["materials"]["ascension_90"][0]["icon_local"] = valid
        data["materials"]["ascension_90"][1]["icon_local"] = "../../outside.png"
        data["materials"]["skill_upgrade"][1]["icon_local"] = "https://example.org/icon.png"
        data["materials"]["skill_upgrade"][-1]["icon_local"] = "assets/shared/mat_abc012abc012.png"
        plan = build_plan(query("ww 长离 图片"), "鸣潮", [data])
        gp = self.paths.for_game(WW)
        with patch("core.material_view._local_avatar", side_effect=OSError) as read:
            html = material_html(gp, plan)
        self.assertNotIn("outside", html)
        self.assertNotIn("example.org", html)
        self.assertNotIn("材料15", html)
        read.assert_called_once_with(gp.data_dir / valid)
        with patch("core.material_view.render_panel", return_value=b"png") as render:
            self.assertEqual(render_materials(gp, plan), b"png")
            self.assertEqual(len(render.call_args.args), 1)
            self.assertFalse(render.call_args.kwargs)
        for gid, name in (("nte", "妮夏"), ("zzz", "星见雅")):
            data = profile(name, gid)
            next(iter(data["materials"].values()))[0]["icon_local"] = "assets/chars/其他/ascension_0.png"
            self.assertFalse(build_plan(query(f"{gid} {name}"), gid, [data]).items[0].icon)

    def test_cli_reports_all_pages_without_reading_inventory_or_fetching(self):
        store_card(self.paths, profile(extra=13))
        store_card(self.paths, profile("安娜"))
        self.store.set_amounts(self.scope, WW, {"贝币": 100000})
        args = ["--game", "ww", "--data-dir", str(self.paths.data_dir), "--materials", "长离"]
        with patch("core.inventory.InventoryStore.read", side_effect=AssertionError), \
                patch.object(get_adapter(WW), "probe_catalog", side_effect=AssertionError), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            self.assertEqual(main(args), 0)
            self.assertIn("材料13", out.getvalue())
            self.assertNotIn("库存", out.getvalue())
            self.assertNotIn("100,000", out.getvalue())
            self.assertEqual(main(args + ["突破", "2-4"]), 0)
            self.assertIn("需 12", out.getvalue())
            self.assertEqual(main(args + ["安娜", "突破", "2-4", "3-5"]), 0)
            self.assertIn("需 36", out.getvalue())
            self.assertIn("长离 2→4 阶、安娜 3→5 阶", out.getvalue())
            for invalid in ["--force", "图片", "缺口", "--sync", "--probe"]:
                self.assertEqual(main(args + [invalid]), 1)
