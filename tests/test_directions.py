"""Topic-direction filtering. No TikHub or model calls."""

import unittest

from wechat_studio.config import settings
from wechat_studio.directions import (
    DEFAULT_DIRECTIONS, direction_search_plan, select_leads,
)
from wechat_studio.safety import WorkflowError


EXCERPT = "平台返回的摘要只说明讨论已经出现，不能代替打开原文核对时间、作者和完整表述。" * 3


def lead(title, url, excerpt=EXCERPT):
    return {"title": title, "url": url, "excerpt": excerpt, "source": "zhihu"}


class DirectionTests(unittest.TestCase):
    def test_defaults_are_the_configured_list(self):
        labels = [item["label"] for item in settings()["topic_directions"]]
        self.assertEqual(labels, [item["label"] for item in DEFAULT_DIRECTIONS])
        self.assertEqual(len(labels), 11)
        female = next(item for item in settings()["topic_directions"] if item["label"] == "女性向封建迷信")
        self.assertIn("破除", female["angle"])
        checked = settings("config/wechat.json")
        self.assertEqual([item["label"] for item in checked["topic_directions"]], labels)

    def test_string_direction_is_accepted_and_bad_lists_are_rejected(self):
        parsed = settings(overrides={"topic_directions": ["情商"]})
        self.assertEqual(parsed["topic_directions"], [
            {"label": "情商", "keywords": ["情商"], "weight": 1}])
        for bad in ([], [{"label": "情商"}] * 21, [{"label": "情商", "weight": 0}],
                    [{"label": "情商", "keywords": ["情商"], "weight": True}],
                    ["情商", "情商"], [{"label": "情商\n第二行"}]):
            with self.subTest(bad=bad), self.assertRaisesRegex(WorkflowError, "invalid_config"):
                settings(overrides={"topic_directions": bad})

    def test_outsiders_are_dropped_and_five_slots_rotate_directions(self):
        items = [
            lead("人工智能资料怎么读", "https://www.zhihu.com/question/1"),
            lead("容貌焦虑怎么看", "https://www.zhihu.com/question/2"),
            lead("另一则容貌焦虑", "https://www.zhihu.com/question/3"),
            lead("情商摘要怎么核对", "https://www.zhihu.com/question/4"),
            lead("赚钱讨论不能当结论", "https://www.zhihu.com/question/5"),
            lead("以小搏大先看原文", "https://www.zhihu.com/question/6"),
            lead("美妆介绍只保留原句", "https://www.zhihu.com/question/7"),
            lead("营养搭配看原文", "https://www.zhihu.com/question/8"),
        ]
        chosen, outsiders = select_leads(items, settings()["topic_directions"], 5)
        self.assertEqual([item["url"] for item, _match in chosen], [
            "https://www.zhihu.com/question/2",
            "https://www.zhihu.com/question/4",
            "https://www.zhihu.com/question/5",
            "https://www.zhihu.com/question/6",
            "https://www.zhihu.com/question/7",
        ])
        self.assertEqual([item["label"] for _item, item in chosen],
                         ["容貌焦虑", "情商", "赚钱", "以小搏大", "美妆"])
        self.assertEqual([item["title"] for item in outsiders], ["人工智能资料怎么读"])
        self.assertEqual(outsiders[0]["url"], "https://www.zhihu.com/question/1")

    def test_excerpt_match_ranks_below_a_title_match(self):
        items = [
            lead("讨论摘要", "https://www.zhihu.com/question/9", EXCERPT + "情商"),
            lead("情商写在标题里", "https://www.zhihu.com/question/10"),
        ]
        chosen, outsiders = select_leads(items, [{"label": "情商", "keywords": ["情商"], "weight": 1}], 1)
        self.assertEqual(chosen[0][0]["url"], "https://www.zhihu.com/question/10")
        self.assertEqual(outsiders, [])

    def test_search_plan_refuses_before_the_request_cap(self):
        directions = [{"label": f"方向{i}", "keywords": [f"词{i}"], "weight": 1} for i in range(11)]
        with self.assertRaisesRegex(WorkflowError, "direction_search_limit"):
            direction_search_plan(directions, tuple(f"s{i}" for i in range(10)))
        plan = direction_search_plan(list(DEFAULT_DIRECTIONS), ("wechat", "zhihu"))
        self.assertEqual(plan["requests"], 22)
        self.assertEqual(plan["keywords"][0], "容貌焦虑")
        self.assertLessEqual(plan["requests"], 100)


if __name__ == "__main__":
    unittest.main()
