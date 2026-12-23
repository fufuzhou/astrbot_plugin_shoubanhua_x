"""Offline checks for the direct Ark route. Run unittest discovery from the plugin root."""
import base64
import io
import json
import sys
import types
import unittest
from importlib import import_module
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image
from test_api_manager_urls import PACKAGE, load_api_manager

ORIGIN = "https://ark.cn-beijing.volces.com"
ENDPOINT = ORIGIN + "/api/v3/images/generations"
MODEL = "doubao-seedream-5-5-261028"
PROMPT = "把图一和图二的物件摆在同一张桌上"


def fixture(color, fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, fmt)
    return buf.getvalue()


def b64(raw):
    return base64.b64encode(raw).decode("ascii")


def unpack(uri):
    return base64.b64decode(uri.split(",", 1)[1], validate=True)


class ArkImageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = dict(base_url=ENDPOINT, model=MODEL, interface_mode="custom_endpoint",
                           api_keys=["fake-key"], image_quality="high")
        self.manager = load_api_manager()(self.config)
        self.a, self.b = fixture("red"), fixture("blue", "JPEG")
        self.session = MagicMock()
        self.manager._get_session = AsyncMock(return_value=self.session)
        self.response = self.session.post.return_value.__aenter__.return_value
        self.response.status = 200
        self.response.text = AsyncMock(return_value=json.dumps({"data": [{"b64_json": b64(self.a)}]}))

    async def capture(self, refs, **kwargs):
        self.session.reset_mock()
        result = await self.manager.call_api(refs, PROMPT, MODEL, **kwargs)
        self.assertEqual(result, self.a)
        self.session.post.assert_called_once()
        args, opts = self.session.post.call_args
        self.assertEqual(args, (ENDPOINT,))
        self.assertEqual(opts["headers"]["Content-Type"], "application/json")
        self.assertEqual(opts["headers"]["Authorization"], "Bearer fake-key")
        data = json.loads(json.dumps(opts["json"]))
        expected = {"prompt", "model", "size", "response_format"}
        if refs:
            expected.add("image")
        self.assertEqual(set(data), expected)
        self.assertEqual(data["prompt"], PROMPT)
        self.assertEqual(data["model"], MODEL)
        self.assertEqual(data["response_format"], "b64_json")
        return data

    async def test_chat_with_two_images_keeps_both_in_order(self):
        components = types.ModuleType("astrbot.core.message.components")
        components.At = type("At", (), {})
        components.Reply = type("Reply", (), {})
        components.Image = type("Image", (), {})
        event_module = types.ModuleType("astrbot.core.platform.astr_message_event")
        event_module.AstrMessageEvent = type("AstrMessageEvent", (), {})
        with patch.dict(sys.modules, {components.__name__: components, event_module.__name__: event_module}):
            image_manager = import_module(PACKAGE + ".image_manager").ImageManager({})
            msg = [components.Image(), components.Image()]
            msg[0].file = "base64://" + b64(self.a)
            msg[1].file = "base64://" + b64(self.b)
            event = types.SimpleNamespace(message_obj=types.SimpleNamespace(message=msg), message_str=PROMPT)
            refs = await image_manager.extract_images_from_event(event, ignore_id="123")
        self.assertEqual(len(refs), 2)
        self.assertNotEqual(*refs)
        data = await self.capture(refs)
        self.assertEqual([unpack(u) for u in data["image"]], refs)
        self.assertEqual(data["size"], "1152x864")

    async def test_openai_image_ark_roots_and_full_url(self):
        self.config["interface_mode"] = "openai_image"
        for url in [ORIGIN, ORIGIN + "/api", ORIGIN + "/api/v3/", ENDPOINT]:
            with self.subTest(url=url):
                self.config["base_url"] = url
                data = await self.capture([self.a, self.b], resolution="2K")
                self.assertEqual(data["image"], ["data:image/png;base64," + b64(self.a),
                                                 "data:image/jpeg;base64," + b64(self.b)])

    async def test_primary_respects_the_selected_model(self):
        self.config["model"] = "different-default"
        await self.capture([self.a, self.b])

    async def test_ark_as_backup_keeps_its_own_model(self):
        self.config.update(
            interface_mode="openai_image_multipart",
            model="single-image-provider",
            base_url="https://other.example/v1",
            backup_providers=[dict(base_url=ENDPOINT, interface_mode="custom_endpoint",
                                   model=MODEL, api_keys=["backup"])],
        )
        result = await self.manager.call_api([self.a, self.b], PROMPT, "single-image-provider")
        self.assertEqual(result, self.a)
        self.session.post.assert_called_once()
        args, opts = self.session.post.call_args
        self.assertEqual(args, (ENDPOINT,))
        self.assertEqual(opts["json"]["model"], MODEL)
        self.assertEqual([unpack(u) for u in opts["json"]["image"]], [self.a, self.b])

    async def test_no_references(self):
        data = await self.capture([])
        self.assertNotIn("image", data)

    async def test_single_reference(self):
        data = await self.capture([self.b])
        self.assertEqual(data["image"], "data:image/jpeg;base64," + b64(self.b))

    async def test_ten_references(self):
        refs = [fixture((20 * i, 0, 0)) for i in range(10)]
        data = await self.capture(refs)
        self.assertEqual([unpack(u) for u in data["image"]], refs)

    async def test_eleven_rejected_before_network(self):
        result = await self.manager.call_api([self.a] * 11, PROMPT, MODEL)
        self.assertIn("最多支持 10 张", result)
        self.session.post.assert_not_called()

    async def test_json_error_does_not_retry_multipart(self):
        self.response.status = 400
        self.response.text.return_value = '{"error":"unsupported media type"}'
        result = await self.manager.call_api([self.a, self.b], PROMPT, MODEL)
        self.assertIn("400", result)
        self.session.post.assert_called_once()

    async def test_other_image_provider_unchanged(self):
        self.config.update(base_url="https://other.example/api/v3", interface_mode="openai_image")
        await self.manager.call_api([self.a, self.b], PROMPT, MODEL)
        args, opts = self.session.post.call_args
        self.assertEqual(args, ("https://other.example/api/v1/images/edits",))
        self.assertEqual(unpack(opts["json"]["image"]), self.a)
        self.assertEqual([unpack(u) for u in opts["json"]["image_urls"]], [self.a, self.b])
        self.assertEqual(opts["json"]["quality"], "high")

    async def test_ark_custom_endpoint_respects_other_paths(self):
        other = ORIGIN + "/api/v3/other"
        self.config["base_url"] = other
        await self.manager.call_api([self.a, self.b], PROMPT, MODEL)
        self.assertEqual(self.session.post.call_args.args[0], other)

    async def test_supported_sizes(self):
        params = import_module(PACKAGE + ".generation_params")
        for res in params.IMAGE_SIZE_MAP:
            for ratio in params.SUPPORTED_ASPECT_RATIOS:
                with self.subTest(res=res, ratio=ratio):
                    data = await self.capture([], resolution=res, aspect_ratio=ratio)
                    w, h = map(int, data["size"].split("x"))
                    self.assertTrue(921600 <= w * h <= 8294400)
                    rw, rh = map(int, ratio.split(":"))
                    self.assertAlmostEqual(w / h, rw / rh, delta=0.02)

    async def test_single_provider_path(self):
        self.config.update(enable_luxury_mode=True, luxury_request_count=1)
        data = await self.capture([self.a, self.b])
        self.assertEqual([unpack(u) for u in data["image"]], [self.a, self.b])
