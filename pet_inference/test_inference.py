"""Offline tests for the worker, run with python -m unittest pet_inference.test_inference."""
import base64
from io import BytesIO
import json
import os
import re
import unittest
from unittest.mock import patch
from urllib.request import OpenerDirector

from PIL import Image

from pet_inference import infer_pet
from pet_inference.appearance import PRESETS, SCHEMA, DOG_MARKS


def photo(image=None, **options):
    stream = BytesIO()
    (image or Image.new("RGB", (120, 80), "#cc8a50")).save(stream, "PNG", **options)
    return stream.getvalue()


def reply(content, reason="stop"):
    value = content if isinstance(content, str) else json.dumps(content)
    result = {"choices": [{"finish_reason": reason, "message": {"content": value}}]}
    return BytesIO(json.dumps(result).encode())


def infer(traits, data=None):
    with patch.object(OpenerDirector, "open", return_value=reply(traits)):
        return infer_pet(data or photo())


class PhotoTests(unittest.TestCase):
    def test_all_presets_are_complete_and_use_the_api_vocabulary(self):
        self.assertLessEqual(set(DOG_MARKS), set(SCHEMA["dog"]["marks"]))
        for species, schema in SCHEMA.items():
            self.assertEqual(set(PRESETS[species]), set(schema["options"]["preset"]))
            for preset, original in PRESETS[species].items():
                with self.subTest(species=species, preset=preset):
                    result = infer(dict(species=species, preset=preset, coat=original["coat"]))
                    self.assertEqual(result, {"species": species, "config": original})
                    config = result["config"]
                    self.assertEqual(set(config), {*schema["options"], *schema["colors"], "bodyScale", "legScale"})
                    for key, choices in schema["options"].items():
                        self.assertIn(config[key], choices)
                    for key in schema["colors"]:
                        if species == "cat" and (key, config[key]) in (("nose", "auto"), ("eyes", "odd")):
                            continue
                        self.assertIsNotNone(re.fullmatch("#[0-9a-f]{6}", config[key]))
                    for key, low, high in (("bodyScale", 70, 145), ("legScale", 55, 155)):
                        self.assertIs(type(config[key]), int)
                        self.assertTrue(low <= config[key] <= high and config[key] % 5 == 0)

    def test_dog_color_patch_and_markings_follow_the_photo_without_importing_model_data(self):
        image = Image.new("RGB", (160, 90), "#ca814b")
        image.paste("#fafafa", (80, 0, 160, 90))
        traits = {
            "species": "dog", "preset": "aussie", "coat": "#C17E48", "accent": "#f4f4f4",
            "samples": {"coat": [250, 510], "accent": [750, 510]},
            "ears": "folded", "eyeMode": "split", "eyes": "#512c1e", "leftEye": "#5685c0",
            "marks": {"blaze": "#FEF3DD", "patchR": "#2e160d", "earL": None, "url": "#fab312"},
            "body": ["compact"], "tail": "unknown", "bodyScale": 999,
            "markingMap": {"face": ["?"]}, "config": {}, "name": "unknown",
        }
        result = infer(traits, photo(image))
        expected = dict(PRESETS["dog"]["aussie"], coat="#c7804a", accent="#f8f8f8",
                        ears="folded", eyes="#512c1e", leftEye="#5685c0",
                        marks={"blaze": "#fef3dd", "patchR": "#2e160d"})
        self.assertEqual(result, {"species": "dog", "config": expected})
        self.assertNotIn("marks", PRESETS["dog"]["aussie"])

    def test_husky_mask_matches_cap_to_coat_and_chest_to_accent_regardless_of_breed(self):
        image = Image.new("RGB", (100, 100), "#f0eadf")
        image.paste("#403d40", (10, 10, 40, 30))
        traits = dict(species="dog", preset="samoyed", pattern="husky",
                      samples={"cap": [250, 200], "chest": [500, 700]})
        for coat, accent in (("#faf4e9", "#4a474a"), ("#4a474a", "#faf4e9")):
            with self.subTest(coat=coat):
                result = infer(dict(traits, coat=coat, accent=accent), photo(image))
                expected = dict(PRESETS["dog"]["samoyed"], pattern="husky",
                                coat="#434043", accent="#f3ede2")
                self.assertEqual(result["config"], expected)

    def test_husky_mask_preserves_reverse_markings_and_never_swaps_on_weak_evidence(self):
        traits = dict(species="dog", preset="husky", coat="#ffffff", accent="#333333")
        image = Image.new("RGB", (100, 100), "#333333")
        image.paste("#ffffff", (0, 0, 100, 40))
        for samples in (
            {"cap": [250, 200], "chest": [500, 700]},  # genuinely pale cap
            {"cap": [500, 700]},  # no second sample
            {"cap": [500, 700], "chest": [500, 1001]},
            {"cap": [500, 700], "chest": [500, 700]},  # both on one color
            {"coat": [500, 700], "accent": [250, 200]},  # generic samples
        ):
            with self.subTest(samples=samples):
                config = infer(dict(traits, samples=samples), photo(image))["config"]
                self.assertEqual((config["coat"], config["accent"]), ("#ffffff", "#333333"))
        for pattern in ("mask", "saddle"):
            config = infer(dict(traits, pattern=pattern, samples={
                "cap": [500, 700], "chest": [250, 200],
            }), photo(image))["config"]
            self.assertEqual((config["coat"], config["accent"]), ("#ffffff", "#333333"))

    def test_ragdoll_face_defaults_and_overrides_are_independent_of_head_and_pattern(self):
        traits = dict(species="cat", preset="ragdoll", coat="#f6f5f2")
        default = infer(traits)["config"]
        self.assertEqual(default["face"], "ragdoll")
        self.assertEqual(default["pattern"], "ragdoll")
        self.assertEqual(infer(dict(traits, face="wide"))["config"], default)
        classic = infer(dict(traits, face="classic", head="wide"))["config"]
        self.assertEqual(classic, dict(default, face="classic", head="wide"))
        tabby = infer(dict(traits, preset="orange-tabby", face="ragdoll"))["config"]
        self.assertEqual((tabby["face"], tabby["pattern"]), ("ragdoll", "tabby"))

    def test_cat_preserves_odd_eyes_and_distinctive_face_without_using_background_colors(self):
        traits = {
            "species": "cat", "preset": "scottish", "head": "wide", "cheeks": "round",
            "coat": "#DDDDDD", "accent": "#343444", "pattern": "tuxedo", "eyes": "odd",
            "nose": "#CC898D", "marks": {"brows": "#ffaa22"}, "fur": "curly",
            "samples": {"coat": [500, 500], "accent": [500, 1001]},
        }
        result = infer(traits, photo(Image.new("RGB", (100, 120), "green")))
        expected = dict(PRESETS["cat"]["scottish"], head="wide", cheeks="round", coat="#dddddd",
                        accent="#343444", pattern="tuxedo", eyes="odd", nose="#cc898d")
        self.assertEqual(result, {"species": "cat", "config": expected})

    def test_image_is_oriented_and_stripped_before_the_only_request(self):
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = "private-photo-description"
        data = photo(Image.new("RGBA", (1200, 600), (10, 130, 180, 0)), exif=exif)
        with patch.dict(os.environ, PET_QWEN_BASE_URL="http://localhost:1234/v1/"), \
                patch.object(OpenerDirector, "open", return_value=reply(
                    {"species": "cat", "preset": "british", "coat": "#777777"})) as send:
            infer_pet(data)
        send.assert_called_once()
        req = send.call_args.args[0]
        self.assertEqual(req.full_url, "http://localhost:1234/v1/chat/completions")
        payload = json.loads(req.data)
        self.assertEqual(payload["model"], "qwen4-35b")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["chat_template_kwargs"], {"reasoning_effort": "off"})
        encoded = payload["messages"][0]["content"][0]["image_url"]["url"]
        self.assertTrue(encoded.startswith("data:image/png;base64,"))
        with Image.open(BytesIO(base64.b64decode(encoded.split(",")[1]))) as thumbnail:
            self.assertEqual(thumbnail.size, (400, 800))
            self.assertFalse(thumbnail.getexif())
            self.assertEqual(thumbnail.getpixel((200, 400)), (255, 255, 255))

    def test_reject_invalid_and_animated_images_before_inference(self):
        animated = photo(Image.new("RGB", (24, 24), "black"), save_all=True,
                         append_images=[Image.new("RGB", (24, 24), "white")])
        with patch.object(OpenerDirector, "open") as send:
            for data in (b"", b"not a photo", photo()[:40], animated):
                with self.assertRaisesRegex(ValueError, "invalid_image"):
                    infer_pet(data)
            send.assert_not_called()

    def test_explicit_negative_classification_is_not_a_model_failure(self):
        for species, reason in (("multiple", "multiple_pets"), ("other", "no_clear_cat_or_dog"),
                                ("rabbit", "not_a_single_pet")):
            with self.subTest(species=species), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                infer({"species": species})

    def test_truncation_invalid_responses_and_unavailable_service_are_private_failures(self):
        dog = {"species": "dog", "preset": "shiba", "coat": "#ffffff"}
        for data in ("invalid json", [], {}, dict(dog, preset="british"), dict(dog, coat="https://example.org")):
            with self.assertRaisesRegex(RuntimeError, "^invalid_pet_response$"):
                infer(data)
        with patch.object(OpenerDirector, "open", return_value=reply(dog, "length")):
            with self.assertRaisesRegex(RuntimeError, "^invalid_pet_response$"):
                infer_pet(photo())
        with patch.object(OpenerDirector, "open", side_effect=TimeoutError("private image info")):
            with self.assertRaisesRegex(RuntimeError, "^pet_model_unavailable$"):
                infer_pet(photo())


class ColorSamplingTests(unittest.TestCase):
    def test_points_are_unique_integer_pairs_and_cost_is_bounded(self):
        from pet_inference.appearance import _points, MAX_POINTS
        self.assertEqual(_points([0, 1000]), [(0, 1000)])
        for invalid in (None, "500", True, [True, 2], [0.0, 1], [-1, 0], [0, 1001], [[[1, 1]]], [50], {}):
            self.assertEqual(_points(invalid), [])
        self.assertEqual(_points([[5, 10], [5, 10], None, [], [1000, 0], [1, False]]), [(5, 10), (1000, 0)])
        self.assertEqual(len(_points([[i, i] for i in range(1000)])), MAX_POINTS)

    def test_filter_before_median_and_reject_points_on_the_other_patch(self):
        from pet_inference.appearance import _sample
        image = Image.new("RGB", (100, 40), "#806040")
        image.paste("#886644", (25, 0, 50, 40))
        image.paste("#603820", (50, 0, 75, 40))
        image.paste("#158022", (75, 0, 100, 40))
        coords = [[900, 0], [640, 800], [120, 500], [390, 500], [120, 500]]
        self.assertEqual(_sample(image, coords, "#806040", "#603820"), [132, 99, 66])
        c = infer(dict(species="dog", preset="shiba", coat="#806040", accent="#603820",
                       samples={"coat": coords, "accent": [[900, 0]]}), photo(image))["config"]
        self.assertEqual((c["coat"], c["accent"]), ("#836241", "#603820"))

    def test_distant_multi_points_cannot_grey_out_white_fur(self):
        traits = dict(species="cat", preset="british", coat="#ffffff",
                      samples={"coat": [[500, 500], [250, 120], ["bad", None]]})
        self.assertEqual(infer(traits, photo(Image.new("RGB", (80, 80), "#c5c5c5")))["config"]["coat"], "#ffffff")

    def test_husky_multi_points_must_agree_on_both_regions(self):
        image = Image.new("RGB", (80, 80), "#eeeeee")
        image.paste("#111111", (0, 0, 80, 32))
        traits = dict(species="dog", preset="husky", coat="#eeeeee", accent="#111111")
        for chest, coat in (([[100, 900], [650, 800]], "#111111"), (None, "#eeeeee")):
            got = infer(dict(traits, samples={"cap": [[250, 250], [740, 230]], "chest": chest}), photo(image))
            self.assertEqual(got["config"]["coat"], coat)

    def test_optional_chest_and_feet_are_independent_and_follow_actual_fur(self):
        pic = Image.new("RGB", (100, 100), "#917050")
        pic.paste("#434341", (0, 70, 100, 100))
        traits = dict(species="cat", preset="american", coat="#977758", pattern="tabby")
        details = {"belly": {"color": "#917050", "points": [[400, 500], [500, 600]]},
                   "paws": {"color": "#434341", "points": [[320, 900], [600, 920]]},
                   "coat": "#123456", "pattern": "spotted"}
        with patch.object(OpenerDirector, "open", side_effect=[reply(traits), reply(details)]) as send:
            c = infer_pet(photo(pic))["config"]
        self.assertEqual(send.call_count, 2)
        self.assertEqual((c["bellyColor"], c["pawColor"], c["coat"], c["pattern"]),
                         ("#917050", "#434341", "#977758", "tabby"))
        with patch.object(OpenerDirector, "open", side_effect=[reply(dict(traits, pattern="spotted")), reply(details)]):
            c = infer_pet(photo(pic))["config"]
        self.assertNotIn("pawColor", c)
        self.assertEqual(c["bellyColor"], "#917050")

    def test_unavailable_or_invalid_detail_does_not_lose_a_valid_design(self):
        t = dict(species="cat", preset="american", coat="#998855", pattern="tabby")
        from pet_inference.appearance import fit
        image = Image.new("RGB", (60, 60), "#987315")
        expected = fit(image, t)
        for details in [TimeoutError(), reply([]), reply("bad"), reply({"belly": {"color": True}}),
                        reply({"belly": {"points": [[500, 500]], "color": "#00ff00"},
                               "paws": {"color": "#111111", "points": [False]}})]:
            with patch.object(OpenerDirector, "open", side_effect=[reply(t), details]):
                self.assertEqual(infer_pet(photo(image)), expected)

    def test_bicolor_evidence_places_patch_on_correct_side_and_never_guesses_from_brightness(self):
        from pet_inference.regions import refine_regions
        from pet_inference.appearance import fit
        image = Image.new("RGB", (100, 100), "#fefefe")
        image.paste("#202020", (65, 0, 100, 40))
        t = dict(species="dog", preset="jackRussell", pattern="bicolor", coat="#fefefe", accent="#202020")
        pale = {"color": "#fefefe", "points": [[400, 650], [450, 700]]}
        patch_r = {"color": "#202020", "points": [[700, 250], [750, 240]]}
        for details in ({"back": pale, "cap": patch_r}, {"bib": pale, "cap": pale},
                        {"bib": pale, "cap": patch_r, "back": pale, "right": {"color": "#202020"}}):
            y = fit(image, t)
            refine_regions(image, y, details)
            self.assertEqual(y, fit(image, t))
        y = fit(image, t)
        refine_regions(image, y, {"bib": pale, "cap": patch_r, "back": pale, "right": patch_r, "left": pale})
        self.assertEqual(y["config"]["marks"], {"patchL": "#202020", "earL": "#202020"})
        self.assertEqual(y["config"]["pattern"], "solid")

    def test_calico_requires_ginger_pixels_not_just_a_color_guess(self):
        t = dict(species="cat", preset="calico", coat="#ffffff", accent="#333333")
        detail = {"ginger": {"color": "#df9753", "points": [[200, 320], [780, 800]]}}
        for color, expected in (("#ffffff", "#ffffff"), ("#df9753", "#df9753")):
            with patch.object(OpenerDirector, "open", side_effect=[reply(t), reply(detail)]):
                c = infer_pet(photo(Image.new("RGB", (60, 60), color)))["config"]
                self.assertEqual(c["coat"], expected)

    def test_unrelated_patches_cannot_average_into_husky_inversion(self):
        image = Image.new("RGB", (120, 90), "#808080")
        image.paste("#000000", (0, 0, 35, 90))
        image.paste("#ffffff", (85, 0, 120, 90))
        t = dict(species="dog", preset="husky", coat="#c0c0c0", accent="#404040",
                 samples={"cap": [[100, 200], [500, 200]], "chest": [[500, 750], [900, 750]]})
        c = infer(t, photo(image))["config"]
        self.assertEqual((c["coat"], c["accent"]), ("#c0c0c0", "#404040"))

    def test_tuxedo_requires_independent_bib_and_cap_before_swapping(self):
        image = Image.new("RGB", (100, 100), "#898989")
        t = dict(species="cat", preset="tuxedo", coat="#ffffff", accent="#898989")
        cap = {"color": "#898989", "points": [[200, 100], [300, 150]]}
        white = {"color": "#ffffff", "points": [[400, 800], [500, 710]]}
        def config(bib):
            with patch.object(OpenerDirector, "open", side_effect=[
                    reply(t), reply({"bib": bib, "cap": cap, "back": white})]):
                return infer_pet(photo(image))["config"]
        self.assertEqual(config(dict(white, points=cap["points"]))["coat"], "#ffffff")
        self.assertEqual(config(white)["coat"], "#ffffff")
        image.paste("#ffffff", (0, 30, 100, 100))
        c = config(white)
        self.assertEqual((c["coat"], c["accent"], c["backColor"]), ("#898989", "#ffffff", "#ffffff"))

    def test_skip_optional_regions_when_first_call_exhausted_its_budget(self):
        from unittest.mock import Mock
        with patch("pet_inference.time", Mock(monotonic=Mock(side_effect=[1, 48]))), \
             patch.object(OpenerDirector, "open", return_value=reply({
                 "species": "cat", "preset": "american", "pattern": "tabby", "coat": "#ababab"})) as send:
            self.assertEqual(infer_pet(photo())["species"], "cat")
            send.assert_called_once()
