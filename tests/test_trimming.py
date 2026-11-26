import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from continuity import Prop  # noqa: E402
from trimming import (  # noqa: E402
    Segment,
    clip_segments,
    cut_prop_ids,
    derive_presence,
    parse_frame,
    parse_segments,
    parse_trim,
)


class Form:
    """Minimal stand-in for a Flask request with getlist-style arrays."""

    def __init__(self, data):
        self._data = data

    def getlist(self, key):
        return list(self._data.get(key, []))


CUP = Prop(id=1, name="杯子", states=("满", "半", "空"))


class TrimParsingTests(unittest.TestCase):
    def test_parse_frame_accepts_non_negative_integers(self):
        self.assertEqual(parse_frame("0", "x"), 0)
        self.assertEqual(parse_frame(" 120 ", "x"), 120)
        for bad in ("", "  ", "-1", "1.5", "abc"):
            with self.assertRaises(ValueError):
                parse_frame(bad, "帧号")

    def test_parse_trim_requires_half_open_ordering(self):
        self.assertEqual(parse_trim("10", "30"), (10, 30))
        for start, end in (("10", "10"), ("30", "10"), ("", "10")):
            with self.assertRaises(ValueError):
                parse_trim(start, end)

    def test_parse_segments_ignores_blank_rows_and_sorts(self):
        form = Form(
            {
                "seg_1_start": ["100", "", "0"],
                "seg_1_end": ["200", "", "50"],
                "seg_1_state": ["半", "", "满"],
            }
        )
        segments = parse_segments(form, CUP)
        self.assertEqual(
            segments,
            [Segment(0, 50, "满"), Segment(100, 200, "半")],
        )

    def test_parse_segments_rejects_partial_row(self):
        form = Form({"seg_1_start": ["10"], "seg_1_end": [""], "seg_1_state": ["满"]})
        with self.assertRaises(ValueError):
            parse_segments(form, CUP)

    def test_parse_segments_rejects_overlap(self):
        # Touching end == next start is allowed (half-open); strict overlap fails.
        ok = Form(
            {
                "seg_1_start": ["0", "50"],
                "seg_1_end": ["50", "90"],
                "seg_1_state": ["满", "半"],
            }
        )
        self.assertEqual(len(parse_segments(ok, CUP)), 2)
        bad = Form(
            {
                "seg_1_start": ["0", "40"],
                "seg_1_end": ["50", "90"],
                "seg_1_state": ["满", "半"],
            }
        )
        with self.assertRaises(ValueError):
            parse_segments(bad, CUP)

    def test_parse_segments_rejects_unknown_state(self):
        form = Form(
            {"seg_1_start": ["0"], "seg_1_end": ["10"], "seg_1_state": ["碎"]}
        )
        with self.assertRaises(ValueError):
            parse_segments(form, CUP)


class TrimDerivationTests(unittest.TestCase):
    SEGMENTS = {
        1: [
            Segment(0, 100, "满"),
            Segment(100, 200, "半"),
            Segment(200, 300, "空"),
        ]
    }

    def test_clip_uses_half_open_intersection(self):
        clipped = clip_segments(self.SEGMENTS[1], 50, 250)
        self.assertEqual(
            clipped,
            [
                Segment(50, 100, "满"),
                Segment(100, 200, "半"),
                Segment(200, 250, "空"),
            ],
        )

    def test_boundary_frames_respect_include_start_exclude_end(self):
        # Keeping exactly [100, 200) drops both neighbouring segments.
        clipped = clip_segments(self.SEGMENTS[1], 100, 200)
        self.assertEqual(clipped, [Segment(100, 200, "半")])

    def test_entry_and_exit_come_from_earliest_and_latest_surviving(self):
        presence = derive_presence(self.SEGMENTS, 50, 250)
        self.assertEqual(presence, {1: ("满", "空")})
        presence = derive_presence(self.SEGMENTS, 150, 220)
        self.assertEqual(presence, {1: ("半", "空")})
        presence = derive_presence(self.SEGMENTS, 0, 1)
        self.assertEqual(presence, {1: ("满", "满")})

    def test_fully_cut_prop_is_absent(self):
        self.assertEqual(derive_presence(self.SEGMENTS, 300, 400), {})
        self.assertEqual(derive_presence(self.SEGMENTS, 500, 600), {})
        self.assertEqual(cut_prop_ids(self.SEGMENTS, 300, 400), [1])

    def test_partial_overlap_keeps_prop_with_clipped_states(self):
        # Range ends at 100: only the 满 segment survives (frame 100 excluded).
        self.assertEqual(derive_presence(self.SEGMENTS, 90, 100), {1: ("满", "满")})
        self.assertEqual(cut_prop_ids(self.SEGMENTS, 90, 100), [])

    def test_multiple_props_are_independent(self):
        knife = Prop(id=2, name="刀", states=("入鞘", "出鞘"))
        segments = {
            1: [Segment(0, 100, "满")],
            2: [Segment(0, 50, "入鞘"), Segment(50, 100, "出鞘")],
        }
        presence = derive_presence(segments, 60, 100)
        self.assertEqual(presence, {1: ("满", "满"), 2: ("出鞘", "出鞘")})
        # Knife fully cut, cup survives.
        presence = derive_presence(segments, 0, 40)
        self.assertEqual(presence, {1: ("满", "满"), 2: ("入鞘", "入鞘")})
        self.assertEqual(cut_prop_ids(segments, 100, 200), [1, 2])


if __name__ == "__main__":
    unittest.main()
