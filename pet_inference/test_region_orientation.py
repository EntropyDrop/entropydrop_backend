"""Viewer-side face and outer-ear sampling with synthetic fur patches."""
import unittest

from PIL import Image

from pet_inference.appearance import fit
from pet_inference.regions import refine_regions, region_prompt


class SideRegionTests(unittest.TestCase):
    def setUp(self):
        self.im = Image.new("RGB", (200, 200), "#fffafa")
        self.ink = dict(color="#252424", points=[[130, 230], [220, 250]])
        self.ginger = dict(color="#df9753", points=[[510, 240], [570, 280]])
        self.im.paste(self.ink["color"], (10, 20, 70, 80))
        self.im.paste(self.ginger["color"], (95, 20, 160, 80))

    def cat(self, **regions):
        traits = dict(species="cat", preset="calico", coat="#df9753", accent="#252424")
        design = fit(self.im, traits)
        self.assertIn("leftFace", region_prompt(design, traits))
        refine_regions(self.im, design, regions)
        return design["config"]

    def test_face_flip_only_overrides_head_layout(self):
        original = self.cat()
        flipped = self.cat(leftFace=self.ink, rightFace=self.ginger)
        self.assertEqual(flipped, dict(original, calicoFace="flipped"))

    def test_narrow_ginger_patch_requires_local_evidence_at_multiple_sites(self):
        # The face can be off center. Use the relative locations of the
        # two sides and allow one patch-width of localization error.
        right = dict(self.ginger, points=[[420, 150], [420, 320]])
        self.im.paste("#df9753", (72, 23, 82, 38))
        self.assertNotIn("calicoFace", self.cat(leftFace=self.ink, rightFace=right))
        self.im.paste("#df9753", (72, 55, 82, 73))
        self.assertEqual(self.cat(leftFace=self.ink, rightFace=right)["calicoFace"], "flipped")

    def test_face_flip_requires_distinct_visible_patches_in_screen_order(self):
        for left, right in (
            (self.ginger, self.ink),
            (self.ink, None),
            (self.ink, dict(self.ginger, points=self.ink["points"])),
            (self.ink, dict(self.ginger, points=[[550, 860], [640, 850]])),
            (self.ink, dict(self.ginger, points=[[520, 230], [520, 230]])),
            (dict(self.ink, color="black"), self.ginger),
        ):
            with self.subTest(left=left, right=right):
                self.assertNotIn("calicoFace", self.cat(leftFace=left, rightFace=right))
        self.im.paste("#fffafa", (0, 0, 200, 200))
        self.assertNotIn("calicoFace", self.cat(leftFace=self.ink, rightFace=self.ginger))

    def dog(self, **overrides):
        traits = dict(species="dog", preset="dalmatian", pattern="spots",
                      coat="#ffffff", accent="#252424", ears="floppy")
        traits.update(overrides)
        return fit(self.im, traits)

    def test_outer_ear_color_is_separate_from_inner_ear_and_body(self):
        self.im.paste(self.ink["color"], (95, 20, 160, 80))
        regions = dict(leftEar=self.ink, rightEar=dict(self.ginger, color=self.ink["color"]))
        for traits in ({}, dict(preset="bulldog", head="wide", muzzle="flat",
                                pattern="bicolor", coat="#af7634", accent="#ffffff"),
                       dict(preset="pug", muzzle="flat", pattern="mask", coat="#eeccaa")):
            design = self.dog(**traits, marks={"innerEar": "#987655"})
            self.assertIn("leftEar", region_prompt(design, traits))
            original = self.dog(**traits)["config"]
            refine_regions(self.im, design, regions)
            self.assertEqual(design["config"], dict(original, marks={
                "innerEar": "#987655", "earFur": "#252424"}))

    def test_ear_sides_and_existing_marks(self):
        parts = dict(leftEar=self.ink, rightEar=self.ginger)
        for marks in ({}, {"earR": "#151515"}, {"earL": "#faddee"}):
            design = self.dog(marks=marks)
            refine_regions(self.im, design, parts)
            expected = {"earR": "#252424", "earL": "#df9753", **marks}
            self.assertEqual(design["config"]["marks"], expected)
        for marks in ({"earFur": "#444444"}, {"earR": "#151515", "earL": "#faddee"}):
            design = self.dog(marks=marks)
            self.assertIsNone(region_prompt(design, {}))
            refine_regions(self.im, design, parts)
            self.assertEqual(design["config"]["marks"], marks)

    def test_unconfirmed_ear_color_never_replaces_the_base(self):
        for left in (None, "black", [], self.ginger, dict(self.ink, points=[[1, True]]),
                     dict(self.ink, points=[[430, 720], [480, 790]])):
            design = self.dog()
            refine_regions(self.im, design, dict(leftEar=left, rightEar=self.ginger))
            self.assertEqual(design, self.dog())

    def test_shade_must_preserve_ear_hue(self):
        parts = dict(leftEar=dict(self.ink, color="#744423"),
                     rightEar=dict(self.ginger, color="#744423"))
        self.im.paste("#24150b", (0, 0, 200, 200))
        design = self.dog()
        refine_regions(self.im, design, parts)
        self.assertEqual(design["config"]["marks"], {"earFur": "#744423"})
        self.im.paste("#0b1524", (95, 20, 160, 80))
        design = self.dog()
        refine_regions(self.im, design, parts)
        self.assertEqual(design, self.dog())

    def test_existing_optional_checks_take_precedence(self):
        bulldog = self.dog(preset="bulldog", head="wide", muzzle="short", pattern="bicolor")
        self.assertIn("'bib'", region_prompt(bulldog, {"accent": "#252424"}))
        white = fit(self.im, dict(species="cat", preset="calico", coat="#ffffff", accent="#252424"))
        self.assertIn("'ginger'", region_prompt(white, {}))
