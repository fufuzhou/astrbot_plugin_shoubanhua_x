import pathlib
import types
import unittest
from html.parser import HTMLParser
from unittest.mock import AsyncMock

from test_gallery_regressions import load_web_api
from test_seedream55 import MODEL, b64, fixture


class StudioReferenceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.web = load_web_api()
        self.a, self.b = fixture("red"), fixture("blue", "JPEG")
        self.generate = AsyncMock(return_value=self.a)
        self.plugin = types.SimpleNamespace(
            context=None, conf={},
            api_mgr=types.SimpleNamespace(call_api=self.generate),
            img_mgr=types.SimpleNamespace(proxy=None),
            data_mgr=types.SimpleNamespace(record_generated_image=AsyncMock()),
            _get_current_model=lambda: MODEL,
            _get_text_to_image_model=lambda: "text-model",
            _process_prompt_and_preset=lambda s: (s, "手办化" if s.startswith("手办化") else "自定义", ""),
            _load_preset_ref_images=AsyncMock(return_value=[self.b, self.a]),
        )
        self.handler = self.web.WebApiHandler(self.plugin)

    async def submit(self, **fields):
        self.web.request.get_json = AsyncMock(return_value={"prompt": "组合两张图", **fields})
        return await self.handler.handle_generate_image()

    async def test_uploads_override_preset_in_order_in_one_request(self):
        result = await self.submit(
            preset="手办化",
            images_base64=["data:image/png;base64," + b64(self.a), b64(self.b)],
        )
        self.generate.assert_awaited_once()
        self.assertEqual(self.generate.await_args.args[:3], ([self.a, self.b], "手办化 组合两张图", MODEL))
        self.assertFalse(self.generate.await_args.kwargs["use_text_to_image_api"])
        self.assertEqual(result["data"]["reference_count"], 2)
        self.plugin._load_preset_ref_images.assert_not_awaited()
        self.plugin.data_mgr.record_generated_image.assert_awaited_once()

    async def test_old_single_image_and_model_override(self):
        result = await self.submit(image_base64=b64(self.a), model="override")
        self.assertEqual(self.generate.await_args.args[0], [self.a])
        self.assertEqual(self.generate.await_args.args[2], "override")
        self.assertEqual(result["data"]["reference_count"], 1)

    async def test_empty_selection_falls_back_to_preset(self):
        result = await self.submit(images_base64=[], preset="手办化")
        self.assertEqual(self.generate.await_args.args[0], [self.b, self.a])
        self.assertEqual(result["data"]["reference_count"], 2)

    async def test_text_only_after_clear(self):
        result = await self.submit(images_base64=[])
        self.assertEqual(self.generate.await_args.args[0], [])
        self.assertEqual(self.generate.await_args.args[2], "text-model")
        self.assertTrue(self.generate.await_args.kwargs["use_text_to_image_api"])
        self.assertEqual(result["data"]["reference_count"], 0)

    async def test_invalid_image_does_not_submit_partial_request(self):
        for invalid in ["", None, 123, "not base64", b64(b"not an image"), "data:text/plain;base64,QQ=="]:
            with self.subTest(invalid=invalid):
                result, status = await self.submit(images_base64=[b64(self.a), invalid])
                self.assertEqual(status, 400)
                self.assertIn("第 2 张", result["message"])
        self.generate.assert_not_awaited()

    async def test_persona_photos_save_in_order_and_reject_bad_data(self):
        save = AsyncMock(return_value="stored.png")
        self.plugin.data_mgr.save_preset_ref_image = save
        for image in (self.a, self.b):
            self.web.request.get_json = AsyncMock(return_value={"image_base64": b64(image)})
            response = await self.handler.handle_upload_persona_ref()
            self.assertEqual(response["status"], "ok")
        self.web.request.get_json = AsyncMock(return_value={"image_base64": b64(b"not a photo")})
        _, status = await self.handler.handle_upload_persona_ref()
        self.assertEqual(status, 400)
        self.assertEqual([call.args for call in save.await_args_list], [("_persona_", self.a), ("_persona_", self.b)])

    async def test_invalid_container_rejected(self):
        result, status = await self.submit(images_base64=b64(self.a))
        self.assertEqual(status, 400)
        self.assertIn("数组", result["message"])
        self.generate.assert_not_awaited()


class ReferencePickerTest(unittest.TestCase):
    def test_studio_and_persona_inputs_allow_multiple_files(self):
        inputs = {}

        class Inputs(HTMLParser):
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == "input" and attrs.get("type") == "file":
                    inputs[attrs.get("id")] = attrs

        ui = pathlib.Path(__file__).resolve().parents[1] / "pages" / "shoubanhua"
        Inputs().feed((ui / "index.html").read_text(encoding="utf-8"))
        for name in ["studioFileInput", "personaFileInput"]:
            self.assertIn("multiple", inputs[name])
