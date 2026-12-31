"""Photo-derived face styles are opt-in. Legacy designs retain their old defaults."""
import unittest

from PIL import Image

from pet_inference.appearance import fit
from pet_inference.regions import refine_regions, region_prompt


class FaceRegionTests(unittest.TestCase):
    def setUp(self):
        self.im = Image.new("RGB", (200, 200), "#995533")
        self.brown = {"color": "#995533", "points": [[270, 500], [310, 550]]}
        self.white = {"color": "#ffffff", "points": [[710, 400], [820, 450]]}
        self.im.paste("#ffffff", (100, 0, 200, 200))

    def cat(self, parts):
        design = fit(self.im, dict(species="cat", preset="american", pattern="tabby", coat="#995533"))
        refine_regions(self.im, design, parts)
        return design["config"]

    def test_white_whisker_pads_do_not_force_a_white_chest_or_cheeks(self):
        parts = dict(whiteFur="mouth", muzzle=self.white, cheek=self.brown, belly=self.brown)
        cat = self.cat(parts)
        self.assertNotIn("muzzleColor", cat)
        self.assertEqual(cat["cheekColor"], "#995533")
        self.assertEqual(cat["bellyColor"], "#995533")
        # The model can label the bib white while sampling pigmented fur.
        parts.update(whiteFur="bib", belly=dict(self.brown, color="#ffffff"))
        self.assertEqual(self.cat(parts)["bellyColor"], "#bb8e77")
        actual = self.cat(dict(parts, belly=self.white))
        self.assertEqual(actual["bellyColor"], "#ffffff")

    def test_colored_muzzle_and_cheeks_require_corresponding_pixels(self):
        parts = dict(whiteFur="none", muzzle=self.brown, cheek=self.brown, belly=self.brown)
        cat = self.cat(parts)
        self.assertEqual((cat["muzzleColor"], cat["cheekColor"]), ("#995533", "#995533"))
        self.assertNotIn("muzzleColor", self.cat(dict(parts, muzzle=dict(self.white, color="#995533"))))
        self.assertNotIn("cheekColor", self.cat(dict(parts, cheek={"color": "auto"})))
        for item in (None, True, {"color": "#000000", "points": [True, 1]}, [], {"points": []}):
            cat = self.cat(dict(whiteFur=[], cheek=item, muzzle=item, belly=item))
            self.assertNotIn("muzzleColor", cat)
            self.assertNotIn("cheekColor", cat)

    def test_a_white_face_needs_cheek_evidence_independent_of_bib_and_cap(self):
        t = dict(species="cat", preset="tuxedo", pattern="tuxedo", coat="#ffffff", accent="#995533")
        for cheek, expected in ((self.white, None), (self.brown, None),
                                (dict(self.white, points=[[730, 200], [800, 250]]), "#ffffff")):
            design = fit(self.im, t)
            refine_regions(self.im, design, dict(bib=self.white, cap=self.brown, cheek=cheek))
            self.assertEqual(design["config"].get("cheekColor"), expected)
            self.assertEqual(design["config"]["coat"], "#995533")

    def test_shadowed_paws_on_a_dark_cat_do_not_gain_white_socks(self):
        self.im.paste("#373332", (100, 0, 200, 200))
        self.im.paste("#26211d", (100, 140, 200, 200))
        c = fit(self.im, dict(species="cat", preset="bengal", pattern="tabby", coat="#897f78"))
        fur = dict(color="#948e84", points=self.white["points"])
        toes = dict(fur, points=[[700, 900], [850, 890]])
        refine_regions(self.im, c, dict(whiteFur="none", muzzle=fur, cheek=fur, belly=fur, paws=toes))
        self.assertEqual(c["config"]["pawColor"], "#897f78")

    def test_bicolor_hound_requests_the_regions_used_by_the_hound_refiner(self):
        traits = dict(species="dog", preset="bloodhound", pattern="bicolor", coat="#ffffff",
                      accent="#995533", ears="long-floppy", muzzle="long")
        design = fit(self.im, traits)
        self.assertIn("'ears'", region_prompt(design, traits))
        self.assertIn("'muzzle'", region_prompt(design, traits))
        refine_regions(self.im, design, dict(ears=self.brown, muzzle=self.white))
        self.assertEqual(design["config"]["marks"]["earFur"], "#995533")

    def test_derived_styles_require_shape_evidence_and_ignore_user_supplied_fields(self):
        def dog(preset, **traits):
            return fit(self.im, dict(species="dog", preset=preset, coat="#995533", **traits))
        for preset in ("bloodhound", "bulldog", "chihuahua"):
            c = dog(preset, faceStyle="hound", earStyle="butterfly")["config"]
            self.assertFalse({"faceStyle", "earStyle"}.intersection(c))
        hound = dog("bloodhound", muzzle="long", ears="long-floppy", head="wide")
        self.assertTrue(region_prompt(hound, {}))
        refine_regions(self.im, hound, dict(ears=self.brown, muzzle=self.brown))
        c = hound["config"]
        self.assertEqual((c["faceStyle"], c["head"], c["muzzle"]), ("hound", "narrow", "long"))
        self.assertEqual(c["marks"], {"earFur": "#995533", "muzzleFur": "#995533"})
        self.assertNotIn("faceStyle", dog("dachshund", muzzle="long", ears="long-floppy")["config"])
        c = dog("bulldog", head="wide", muzzle="short", ears="floppy")["config"]
        self.assertEqual((c["faceStyle"], c["muzzle"], c["ears"]), ("bulldog", "flat", "folded"))
        for fur in ("feathered", "smooth"):
            c = dog("chihuahua", ears="bat", body="toy", fur=fur)["config"]
            self.assertEqual(c.get("earStyle"), "butterfly" if fur == "feathered" else None)
