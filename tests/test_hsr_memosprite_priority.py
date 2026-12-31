"""记忆命途加点表中 Memo 是 Memosprite 的缩写，专属槽位不能与角色技能混用。"""
from __future__ import annotations

import unittest
from dataclasses import replace

from core.games.hoyo_card import merge_guide
from core.games.hsr import guide_prydwen as prydwen
from core.models import CatalogEntry


class MemospritePriorityTest(unittest.TestCase):
    def setUp(self):
        self.hero = prydwen.Hero("遐蝶", "1407", "castorice", "Castorice", "Quantum", "Remembrance", 5)
        self.strip = {"className": "hsr-priority-strip",
                      "aria-label": "Memo Skill = Memo Talent > Ultimate = Talent > Skill > Basic",
                      "children": [{"src": prydwen._CDN + f"skills/{key}.webp"}
                                   for key in ("1140701", "1140703", "140703", "140704", "140702", "140701")]}
        self.panel = {"aria-labelledby": "hsr-priority-skills", "children": [self.strip]}

    def test_memo_aliases_keep_ties_and_separate_the_owners_skills(self):
        guide = prydwen._build([self.panel], self.hero)
        entry = CatalogEntry("4916", "遐蝶", raw={"avatar_id": "1407", "path": "记忆"})
        slots = ("普攻", "战技", "终结技", "天赋", "秘技", "忆灵技", "忆灵天赋")
        card = {"character": {}, "meta": {}, "skills": {"priority": [{"slot": slot} for slot in slots]}}
        merge_guide("hsr", entry, [entry], card, guide)
        self.assertEqual(card["skills"]["priority_text"], "忆灵技 = 忆灵天赋 > 终结技 = 天赋 > 战技 > 普攻")
        self.assertEqual({s["slot"]: s.get("rank") for s in card["skills"]["priority"]}, {
            "忆灵技": 1, "忆灵天赋": 1, "终结技": 2, "天赋": 2, "战技": 3, "普攻": 4, "秘技": None})

    def test_memo_aliases_still_require_matching_path_owner_and_distinct_slots(self):
        text = self.strip["aria-label"]
        self.assertEqual(prydwen._priority(text, [], replace(self.hero, path="Hunt")), [])
        self.assertEqual(prydwen._priority("Memo Skill > Memosprite Skill", [], self.hero), [])
        self.assertEqual(prydwen._priority("Memo > Talent", [], self.hero), [])
        self.strip["children"][0]["src"] = prydwen._CDN + "skills/1140901.webp"
        self.assertEqual(prydwen._build([self.panel], self.hero)["priority"], [])

    def test_skill_icon_owner_check_uses_url_path_and_rejects_unknown_ids(self):
        expected = prydwen._build([self.panel], self.hero)["priority"]
        icon = self.strip["children"][0]
        for path, valid in (("1140701.webp?v=2#rev", True), ("1140901.webp?v=2", False),
                            ("1140901.webp#rev", False), ("1140901.png", False),
                            ("unknown.webp", False), ("1140901%2Ewebp", False)):
            with self.subTest(path=path):
                icon["src"] = prydwen._CDN + "skills/" + path
                self.assertEqual(prydwen._build([self.panel], self.hero)["priority"], expected if valid else [])
