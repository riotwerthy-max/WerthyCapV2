import unittest

import numpy as np

import clipper


class MomentSelectionTests(unittest.TestCase):
    def test_heatmap_returns_non_overlapping_clips(self):
        heatmap = [
            {"start_time": i * 10, "end_time": (i + 1) * 10, "value": v}
            for i, v in enumerate([0.1, 0.2, 0.9, 0.8, 0.1, 0.7, 0.2, 0.6, 0.1, 0.5])
        ]
        moments = clipper.moments_from_heatmap(heatmap, 100, 12, 3, [])
        self.assertGreaterEqual(len(moments), 1)
        for i, first in enumerate(moments):
            for second in moments[i + 1:]:
                self.assertFalse(first.start < second.end + 2 and first.end > second.start - 2)

    def test_audio_selector_respects_requested_count_and_bounds(self):
        energy = np.array([0.05] * 120, dtype=np.float32)
        energy[25:40] = 0.8
        energy[70:90] = 1.0
        moments = clipper.moments_from_audio(energy, 120, 12, 3, [])
        self.assertLessEqual(len(moments), 3)
        for moment in moments:
            self.assertGreaterEqual(moment.start, 0)
            self.assertLessEqual(moment.end, 120)
            self.assertGreater(moment.duration, 0)

    def test_even_fallback_stays_inside_video(self):
        moments = clipper.moments_even(90, 15, 5, [])
        self.assertEqual(len(moments), 5)
        for moment in moments:
            self.assertGreaterEqual(moment.start, 0)
            self.assertLessEqual(moment.end, 90)

    def test_output_profiles_are_full_hd(self):
        self.assertEqual(clipper.FORMATS["blur"], (1080, 1920))
        self.assertEqual(clipper.FORMATS["crop"], (1080, 1920))
        self.assertEqual(clipper.FORMATS["wide"], (1920, 1080))

    def test_blur_filter_has_no_animated_overlay_or_second_video_input(self):
        graph = clipper._filter("blur")
        self.assertIn("boxblur", graph)
        self.assertNotIn("drawbox", graph)
        self.assertNotIn("vstack", graph)


if __name__ == "__main__":
    unittest.main()
