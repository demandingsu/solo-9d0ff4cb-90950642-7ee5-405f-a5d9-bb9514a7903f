import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from werkzeug.datastructures import MultiDict

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app  # noqa: E402


class WebAppTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test.db")
        self.app = create_app(
            {"TESTING": True, "DATABASE_PATH": self.db_path, "SECRET_KEY": "test"}
        )
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmpdir.cleanup()

    def post(self, url, data=None, follow_redirects=True):
        return self.client.post(url, data=data or {}, follow_redirects=follow_redirects)

    def analysis(self):
        return json.loads(self.client.get("/api/analysis").data)

    def build_gap_film(self):
        """Cup: shot1 full->half, shot2 (no cup), shot3 half->empty.

        shot3 also has a decoy take that enters 满, which cannot follow.
        """
        self.post("/props", {"name": "杯子", "states": "满, 半, 空"})
        props = json.loads(self.client.get("/api/analysis").data)  # warm-up only
        del props
        # prop id 1
        for title in ("开场", "空镜", "特写"):
            self.post("/shots", {"title": title})
        # shot 1: A 满->半 (viable), B 满->空 (leaves nothing for shot 3)
        self.post(
            "/shots/1/takes",
            {"label": "A", "prop_1_present": "on", "prop_1_entry": "满", "prop_1_exit": "半"},
        )
        self.post(
            "/shots/1/takes",
            {"label": "B", "prop_1_present": "on", "prop_1_entry": "满", "prop_1_exit": "空"},
        )
        # shot 2: empty inserts, no cup
        self.post("/shots/2/takes", {"label": "A 空镜"})
        self.post("/shots/2/takes", {"label": "B 空镜"})
        # shot 3: A half->empty (correct), B full->half (wrong entry)
        self.post(
            "/shots/3/takes",
            {"label": "A", "prop_1_present": "on", "prop_1_entry": "半", "prop_1_exit": "空"},
        )
        self.post(
            "/shots/3/takes",
            {"label": "B", "prop_1_present": "on", "prop_1_entry": "满", "prop_1_exit": "半"},
        )

    def test_gap_continuity_through_web(self):
        self.build_gap_film()
        report = self.analysis()
        self.assertTrue(report["valid"])
        shot3 = report["shots"][2]
        shot1 = report["shots"][0]
        # Take ids: shot1 A=1 B=2, shot2 A=3 B=4, shot3 A=5 B=6
        self.assertEqual(shot3["viable_take_ids"], [5])
        self.assertEqual(shot1["viable_take_ids"], [1])
        self.assertEqual(
            [item["take_id"] for item in report["selection"]], [1, 3, 5]
        )
        # Decoy take 6 enters 满 but cup left 半 in shot 1.
        decoy = next(t for t in shot3["takes"] if t["take_id"] == 6)
        self.assertFalse(decoy["viable"])
        # Page renders the gap situation and marks the decoy unusable.
        html = self.client.get("/").data.decode()
        self.assertIn("可用于完整选片", html)
        self.assertIn("不可用", html)
        self.assertIn("本版选", html)

    def test_gap_break_makes_film_unsolvable(self):
        self.build_gap_film()
        # Pin shot 1 to take A (ends 半), then re-code shot 3 A to enter 空.
        # Both shot-3 takes now enter a state other than 半, so the cup cannot
        # be reconnected across the empty shot 2.
        self.post("/takes/1/toggle-lock")
        self.post(
            "/takes/5/edit",
            {"label": "A", "prop_1_present": "on", "prop_1_entry": "空", "prop_1_exit": "满"},
        )
        report = self.analysis()
        self.assertFalse(report["valid"])
        self.assertEqual(report["failing_shot_id"], 3)
        html = self.client.get("/").data.decode()
        self.assertIn("全片无解", html)

    def test_lock_conflict_rolls_back(self):
        self.build_gap_film()
        # Lock shot 1 take A (id 1) — fine.
        self.post("/takes/1/toggle-lock")
        report = self.analysis()
        self.assertTrue(report["valid"])
        self.assertEqual(report["shots"][2]["viable_take_ids"], [5])
        before = json.dumps(self.analysis(), sort_keys=True, ensure_ascii=False)

        # Try to lock shot 3 take B (id 6): its 满 entry clashes with locked
        # 满->半 take 1, so the film would be unsolvable -> must roll back.
        response = self.post("/takes/6/toggle-lock")
        html = response.data.decode()
        self.assertIn("无法锁定", html)
        self.assertIn("原锁定与候选保持不变", html)

        after = json.dumps(self.analysis(), sort_keys=True, ensure_ascii=False)
        self.assertEqual(before, after)
        self.assertFalse(any(t["locked"] for t in self.analysis()["shots"][2]["takes"]))

    def test_lock_changes_candidates(self):
        self.build_gap_film()
        # With nothing locked, A on shot 1 is the only viable pick.
        # Lock shot 1 take B (id 2, 满->空) is itself unviable -> rejected.
        response = self.post("/takes/2/toggle-lock")
        self.assertIn("无法锁定", response.data.decode())
        self.assertEqual(self.analysis()["shots"][0]["locked_take_ids"], [])

        # Lock shot 2 take A (id 3); shot 1 A and shot 3 A stay viable.
        self.post("/takes/3/toggle-lock")
        report = self.analysis()
        self.assertTrue(report["valid"])
        self.assertEqual(report["shots"][1]["locked_take_ids"], [3])
        self.assertNotIn(4, report["shots"][1]["viable_take_ids"])

        # Unlock restores the choice in shot 2.
        self.post("/takes/3/toggle-lock")
        report = self.analysis()
        self.assertEqual(report["shots"][1]["viable_take_ids"], [3, 4])

    def test_demo_button_loads_gap_scenario(self):
        self.post("/demo")
        report = self.analysis()
        self.assertTrue(report["valid"])
        self.assertEqual(report["stats"]["shot_count"], 3)
        self.assertEqual(report["shots"][2]["viable_take_ids"], [5])

    def test_prop_limit(self):
        for name in ("杯子", "刀", "钥匙"):
            self.post("/props", {"name": name, "states": "有, 无"})
        response = self.post("/props", {"name": "伞", "states": "开, 合"})
        self.assertIn("最多只能跟踪 3 件道具", response.data.decode())
        self.assertEqual(len(self.analysis()["shots"]), 0)

    def test_invalid_state_is_rejected(self):
        self.post("/props", {"name": "杯子", "states": "满, 空"})
        self.post("/shots", {"title": "开场"})
        response = self.post(
            "/shots/1/takes",
            {"label": "A", "prop_1_present": "on", "prop_1_entry": "半", "prop_1_exit": "空"},
        )
        self.assertIn("状态无效", response.data.decode())
        self.assertEqual(self.analysis()["stats"]["take_count"], 0)

    # ------------------------------------------------------------------
    # Frame-accurate trial trimming
    # ------------------------------------------------------------------

    def _trim_form(self, enabled, trim_start="", trim_end="", segments=None):
        """Build the multi-row form payload posted to /takes/<id>/trim."""
        form = []
        if enabled:
            form.append(("trim_enabled", "on"))
        form.append(("trim_start", trim_start))
        form.append(("trim_end", trim_end))
        segments = segments or {}
        for prop_id, rows in segments.items():
            for start, end, state in rows:
                form.append((f"seg_{prop_id}_start", start))
                form.append((f"seg_{prop_id}_end", end))
                form.append((f"seg_{prop_id}_state", state))
        return MultiDict(form)

    def test_disabled_trim_keeps_original_pairs(self):
        self.build_gap_film()
        # Save segments without enabling trimming: analysis must stay identical
        # to the manually registered 满->半 pair.
        before = json.dumps(self.analysis(), sort_keys=True, ensure_ascii=False)
        response = self.post(
            "/takes/1/trim",
            self._trim_form(
                False,
                segments={1: [("0", "100", "满"), ("100", "200", "半")]},
            ),
        )
        self.assertEqual(response.status_code, 200)
        after = json.dumps(self.analysis(), sort_keys=True, ensure_ascii=False)
        self.assertEqual(before, after)
        report = self.analysis()
        take1 = report["shots"][0]["takes"][0]
        self.assertTrue(take1["viable"])

    def test_trim_derives_entry_and_exit_from_surviving_frames(self):
        self.build_gap_film()
        # Take 1 originally 满->半. Its segments span 满 [0,100), 半 [100,200),
        # 空 [200,300). Keeping [150, 250) derives 半->空, which leaves nothing
        # for shot 3 (only take 5 enters 半), so the film becomes unsolvable.
        response = self.post(
            "/takes/1/trim",
            self._trim_form(
                True,
                "150",
                "250",
                segments={
                    1: [
                        ("0", "100", "满"),
                        ("100", "200", "半"),
                        ("200", "300", "空"),
                    ]
                },
            ),
        )
        self.assertEqual(response.status_code, 200)
        report = self.analysis()
        self.assertFalse(report["valid"])
        self.assertEqual(report["failing_shot_id"], 3)
        html = response.data.decode()
        self.assertIn("试裁 [150, 250)", html)

    def test_trim_cutting_prop_marks_it_absent_and_restores_on_pull_back(self):
        self.build_gap_film()
        segments = {
            1: [
                ("0", "100", "满"),
                ("100", "200", "半"),
                ("200", "300", "空"),
            ]
        }
        # Cut the cup out of take 1 entirely: [400, 500) covers no segment.
        response = self.post(
            "/takes/1/trim",
            self._trim_form(True, "400", "500", segments=segments),
        )
        html = response.data.decode()
        self.assertIn("试裁后未出镜：杯子", html)
        report = self.analysis()
        # Take 1 now has no on-screen prop; shot 3 take 5 enters 半 as a first
        # appearance, which is unconstrained -> whole film solvable again.
        self.assertTrue(report["valid"])
        self.assertEqual(
            [item["take_id"] for item in report["selection"]], [1, 3, 5]
        )
        # Pull the trim range back so the cup reappears with 满->半.
        response = self.post(
            "/takes/1/trim",
            self._trim_form(True, "0", "200", segments=segments),
        )
        report = self.analysis()
        self.assertTrue(report["valid"])
        self.assertEqual(
            [item["take_id"] for item in report["selection"]], [1, 3, 5]
        )
        shot1 = report["shots"][0]
        self.assertEqual(shot1["viable_take_ids"], [1])
        # The surviving effective pair is rendered on the page.
        html = response.data.decode()
        self.assertIn("满", html)
        self.assertIn("半", html)
        self.assertNotIn("试裁后未出镜", html)

    def test_locked_take_trim_conflict_rolls_back_annotation_and_candidates(self):
        self.build_gap_film()
        # Lock take 1 (满->半); the solvable film's candidates are [1],[3,4],[5].
        self.post("/takes/1/toggle-lock")
        self.assertTrue(self.analysis()["valid"])
        before = json.dumps(self.analysis(), sort_keys=True, ensure_ascii=False)

        # A trim that derives 半->空 on the locked take breaks shot 3, whose
        # only viable take enters 半. The whole edit must be rejected.
        response = self.post(
            "/takes/1/trim",
            self._trim_form(
                True,
                "150",
                "250",
                segments={
                    1: [
                        ("0", "100", "满"),
                        ("100", "200", "半"),
                        ("200", "300", "空"),
                    ]
                },
            ),
        )
        html = response.data.decode()
        self.assertIn("接不上", html)
        self.assertIn("保留原标注、裁切和候选", html)

        # Full in-transaction validation: nothing changed, lock stays.
        after = json.dumps(self.analysis(), sort_keys=True, ensure_ascii=False)
        self.assertEqual(before, after)
        report = self.analysis()
        self.assertTrue(report["locked_take_ids"], [1])
        self.assertTrue(report["shots"][0]["takes"][0]["locked"])
        # No trim badge means the trim row was rolled back too.
        self.assertNotIn("试裁 [", html)

    def test_locked_take_edit_conflict_rolls_back(self):
        self.build_gap_film()
        self.post("/takes/1/toggle-lock")
        before = json.dumps(self.analysis(), sort_keys=True, ensure_ascii=False)
        # Re-code the locked take to 满->空 via the ordinary annotation editor.
        response = self.post(
            "/takes/1/edit",
            {"label": "A", "prop_1_present": "on", "prop_1_entry": "满", "prop_1_exit": "空"},
        )
        self.assertIn("接不上", response.data.decode())
        self.assertIn("保留原标注、裁切和候选", response.data.decode())
        self.assertEqual(
            before, json.dumps(self.analysis(), sort_keys=True, ensure_ascii=False)
        )

    def test_locked_take_repair_toward_solvability_is_allowed(self):
        self.build_gap_film()
        # Break the film first (unlocked), then lock take 1 and repair it back
        # to 满->半: an already-unsolvable film must not block the edit.
        self.post(
            "/takes/1/edit",
            {"label": "A", "prop_1_present": "on", "prop_1_entry": "满", "prop_1_exit": "空"},
        )
        self.assertFalse(self.analysis()["valid"])
        self.post("/takes/1/toggle-lock")
        response = self.post(
            "/takes/1/edit",
            {"label": "A", "prop_1_present": "on", "prop_1_entry": "满", "prop_1_exit": "半"},
        )
        self.assertNotIn("接不上", response.data.decode())
        self.assertTrue(self.analysis()["valid"])

    def test_invalid_trim_payloads_are_rejected(self):
        self.build_gap_film()
        # End <= start.
        response = self.post(
            "/takes/1/trim", self._trim_form(True, "100", "100")
        )
        self.assertIn("止帧必须大于起帧", response.data.decode())
        # Overlapping segments.
        response = self.post(
            "/takes/1/trim",
            self._trim_form(
                True,
                "0",
                "100",
                segments={1: [("0", "60", "满"), ("50", "100", "半")]},
            ),
        )
        self.assertIn("不能重叠", response.data.decode())
        # Enabled trim without a range.
        response = self.post(
            "/takes/1/trim", self._trim_form(True, "", "")
        )
        self.assertIn("保留起帧", response.data.decode())
        self.assertEqual(self.analysis()["stats"]["take_count"], 6)

    def test_segments_cascade_when_prop_or_take_is_deleted(self):
        import sqlite3

        self.build_gap_film()
        self.post(
            "/takes/1/trim",
            self._trim_form(
                True, "0", "200",
                segments={1: [("0", "100", "满"), ("100", "200", "半")]},
            ),
        )
        conn = sqlite3.connect(self.db_path)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM take_prop_segments").fetchone()[0],
            2,
        )
        conn.close()
        # Deleting the take removes its segments via the foreign key cascade.
        self.post("/takes/1/delete")
        conn = sqlite3.connect(self.db_path)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM take_prop_segments").fetchone()[0],
            0,
        )
        conn.close()

        # Re-create one trimmed take, then delete the prop itself.
        self.post(
            "/shots/1/takes",
            {"label": "C", "prop_1_present": "on", "prop_1_entry": "满", "prop_1_exit": "半"},
        )
        new_take_id = self.analysis()["stats"]["take_count"]
        self.post(
            f"/takes/{new_take_id}/trim",
            self._trim_form(True, "0", "50", segments={1: [("0", "50", "满")]}),
        )
        self.post("/props/1/delete")
        conn = sqlite3.connect(self.db_path)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM take_prop_segments").fetchone()[0],
            0,
        )
        conn.close()


if __name__ == "__main__":
    unittest.main()
