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
