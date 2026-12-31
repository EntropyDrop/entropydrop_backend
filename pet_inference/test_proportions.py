"""Only observed traits may opt into the additional dog meshes."""
import unittest

from PIL import Image

from pet_inference.appearance import PRESETS, SCHEMA, fit


class DogProportionTests(unittest.TestCase):
    def setUp(self):
        self.photo = Image.new("RGB", (64, 64))

    def dog(self, preset, **traits):
        coat = PRESETS["dog"][preset]["coat"]
        config = fit(self.photo, dict(species="dog", preset=preset, coat=coat, **traits))["config"]
        for key in ("headHeight", "bodyLength", "faceStyle", "earStyle"):
            if key in config:
                self.assertIn(config[key], SCHEMA["dog"]["optionalOptions"][key])
        return config

    def test_preset_alone_and_model_supplied_extensions_keep_legacy_defaults(self):
        supplied = dict(faceStyle="chihuahua", earStyle="drop", headHeight="tall",
                        bodyLength="long", bodyScale=999, legScale=1)
        for species, presets in PRESETS.items():
            for preset, defaults in presets.items():
                with self.subTest(species=species, preset=preset):
                    traits = dict(species=species, preset=preset, coat=defaults["coat"])
                    self.assertEqual(fit(self.photo, traits)["config"], defaults)
                    self.assertEqual(fit(self.photo, dict(traits, **supplied))["config"], defaults)

    def test_taller_head_requires_breed_ear_muzzle_and_head_match(self):
        for preset in ("labrador", "rottweiler"):
            for head in ("standard", "wide"):
                with self.subTest(preset=preset, head=head):
                    traits = dict(ears="floppy", muzzle="regular", head=head)
                    self.assertEqual(self.dog(preset, **traits),
                                     dict(PRESETS["dog"][preset], headHeight="tall", **traits))
            for mismatch in (dict(ears="floppy"), dict(muzzle="regular"),
                             dict(ears="floppy", muzzle="short"), dict(ears="folded", muzzle="regular"),
                             dict(ears="floppy", muzzle="regular", head="narrow")):
                with self.subTest(preset=preset, mismatch=mismatch):
                    self.assertNotIn("headHeight", self.dog(preset, **mismatch))
        self.assertNotIn("headHeight", self.dog("retriever", ears="floppy", muzzle="regular"))

    def test_only_explicit_toy_build_lengthens_torso_without_rescaling_legs(self):
        for preset in ("chihuahua", "pomeranian", "bichon"):
            with self.subTest(preset=preset):
                self.assertEqual(self.dog(preset, body="toy"),
                                 dict(PRESETS["dog"][preset], body="toy", bodyLength="long"))
                for body in ("compact", "long", "unknown", None):
                    self.assertNotIn("bodyLength", self.dog(preset, body=body))

    def test_ear_shapes_preserve_legacy_ear_values_and_independent_colors(self):
        marks = dict(earFur="#412d1e", earL="#332211")
        for preset, ears, extra, legacy, style in (
            ("borderCollie", ("bat", "upright"), {}, "upright", "pointed"),
            ("dalmatian", ("floppy", "long-floppy"), dict(pattern="spots"), "floppy", "drop"),
            ("pug", ("folded", "floppy"), dict(muzzle="flat"), "folded", "button"),
        ):
            for observed in ears:
                with self.subTest(preset=preset, ears=observed):
                    c = self.dog(preset, ears=observed, marks=marks, earStyle="butterfly", **extra)
                    self.assertEqual((c["ears"], c["earStyle"], c["marks"]), (legacy, style, marks))

    def test_incompatible_evidence_keeps_ordinary_ears(self):
        for preset, traits in (
            ("borderCollie", dict(ears="semi")),
            ("shepherd", dict(ears="upright")),
            ("dalmatian", dict(ears="floppy", pattern="patches")),
            ("dalmatian", dict(ears="folded", pattern="spots")),
            ("beagle", dict(ears="floppy", pattern="spots")),
            ("pug", dict(ears="folded")),
            ("pug", dict(ears="folded", muzzle="short")),
            ("pug", dict(ears="upright", muzzle="flat")),
            ("frenchie", dict(ears="folded", muzzle="flat")),
        ):
            with self.subTest(preset=preset, traits=traits):
                c = self.dog(preset, **traits)
                self.assertNotIn("earStyle", c)
                self.assertEqual(c["ears"], traits["ears"])

    def test_chihuahua_short_face_and_existing_feathered_ears_are_distinct(self):
        for ears in ("bat", "upright"):
            for head in ("standard", "narrow"):
                with self.subTest(ears=ears, head=head):
                    traits = dict(ears=ears, head=head, muzzle="short", body="toy")
                    c = self.dog("chihuahua", fur="smooth", faceStyle="hound", **traits)
                    self.assertEqual(c, dict(PRESETS["dog"]["chihuahua"], faceStyle="chihuahua",
                                             ears="upright", earStyle="pointed", bodyLength="long"))
                    c = self.dog("chihuahua", fur="feathered", **traits)
                    self.assertEqual((c["ears"], c["earStyle"], c["bodyLength"]),
                                     ("bat", "butterfly", "long"))
                    self.assertNotIn("faceStyle", c)

    def test_chihuahua_face_is_not_a_generic_short_muzzle(self):
        traits = dict(preset="chihuahua", ears="bat", muzzle="short", body="toy", fur="smooth")
        for mismatch in (dict(preset="pomeranian"), dict(ears="semi"), dict(muzzle="regular"),
                         dict(body="compact"), dict(head="wide"), dict(fur="plush"),
                         dict(fur=None), dict(muzzle=None), dict(ears=None)):
            with self.subTest(mismatch=mismatch):
                c = self.dog(**dict(traits, **mismatch))
                self.assertFalse({"faceStyle", "earStyle"}.intersection(c))
