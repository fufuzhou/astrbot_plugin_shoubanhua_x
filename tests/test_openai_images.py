"""Offline serialization and provider isolation tests for the official Images API."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from test_api_manager_urls import load_api_manager
from test_gallery_regressions import load_web_api
from test_seedream55 import ENDPOINT as ARK_ENDPOINT, MODEL as ARK_MODEL, PROMPT, b64, fixture


ROOT = "https://api.openai.com"
EDITS = ROOT + "/v1/images/edits"
GENERATIONS = ROOT + "/v1/images/generations"
MODEL = "gpt-image-2.6-flare"


def response(status, payload):
    context = MagicMock()
    resp = context.__aenter__.return_value
    resp.status = status
    resp.text = AsyncMock(return_value=json.dumps(payload))
    return context


class OpenAIImagesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = dict(interface_mode="openai_image", base_url=ROOT, model=MODEL,
                           api_keys=["primary"], image_quality="high")
        self.manager = load_api_manager()(self.config)
        self.refs = [fixture("red"), fixture("blue", "JPEG")]
        self.urls = ["data:image/png;base64," + b64(self.refs[0]),
                     "data:image/jpeg;base64," + b64(self.refs[1])]
        self.output = fixture("green")
        self.session = MagicMock()
        self.manager._get_session = AsyncMock(return_value=self.session)
        self.post = self.session.post
        self.post.return_value = response(200, {"data": [{"b64_json": b64(self.output)}]})

    async def capture(self, refs):
        self.post.reset_mock()
        self.assertEqual(await self.manager.call_api(refs, PROMPT, MODEL), self.output)
        self.post.assert_called_once()
        args, opts = self.post.call_args
        self.assertEqual(opts["headers"]["Authorization"], "Bearer primary")
        self.assertEqual(opts["headers"]["Content-Type"], "application/json")
        return args[0], opts["json"]

    async def test_official_roots_and_complete_urls(self):
        for base in (ROOT, ROOT + "/v1/", EDITS, GENERATIONS, "https://API.OpenAI.com:443/v1"):
            with self.subTest(base=base):
                self.config["base_url"] = base
                url, payload = await self.capture(self.refs)
                self.assertEqual(url.lower().replace(":443/", "/"), EDITS)
                self.assertEqual(payload, dict(
                    model=MODEL, prompt=PROMPT, size="1024x768", n=1, quality="high",
                    images=[{"image_url": u} for u in self.urls],
                ))

    async def test_single_image_and_generation(self):
        self.config.update(base_url=EDITS, image_quality="auto")
        url, body = await self.capture(self.refs[1:])
        self.assertEqual(url, EDITS)
        self.assertEqual(body.pop("images"), [{"image_url": self.urls[1]}])
        self.assertEqual(body, dict(model=MODEL, prompt=PROMPT, size="1024x768", n=1))
        self.assertEqual(await self.capture([]), (GENERATIONS, body))

    async def test_sixteen_images_and_overflow(self):
        refs = [fixture((i, 0, 0)) for i in range(16)]
        _, body = await self.capture(refs)
        self.assertEqual(body["images"], [{"image_url": "data:image/png;base64," + b64(v)} for v in refs])
        self.post.reset_mock()
        error = await self.manager.call_api(refs + self.refs[:1], PROMPT, MODEL)
        self.assertIn("最多支持 16 张", error)
        self.assertIn("17 张", error)
        self.post.assert_not_called()

    async def test_single_provider_path(self):
        self.config.update(enable_luxury_mode=True, luxury_request_count=1)
        _, body = await self.capture(self.refs[::-1])
        self.assertEqual(body["images"], [{"image_url": u} for u in self.urls[::-1]])

    def test_official_limit_only_for_matching_mode_and_address(self):
        for mode in ("openai_chat", "openai_image_multipart", "custom_endpoint", "gemini_official"):
            self.config["interface_mode"] = mode
            self.assertIsNone(self.manager.openai_reference_limit)
        self.config.update(interface_mode="openai_image", base_url="https://[invalid")
        self.assertIsNone(self.manager.openai_reference_limit)

    async def test_other_hosts_and_proxy_prefix_keep_compatibility_fields(self):
        for base in ("https://api.openai.com.relay.example/v1", "https://relay.example/api.openai.com",
                     ROOT + "@relay.example", ROOT + ":8443", ROOT + "/relay/v1", "http://api.openai.com"):
            with self.subTest(base=base):
                self.config["base_url"] = base
                self.assertIsNone(self.manager.openai_reference_limit)
                _, body = await self.capture(self.refs)
                for alias in ("image", "image_url", "input_image"):
                    self.assertEqual(body[alias], self.urls[0])
                self.assertEqual(body["image_urls"], self.urls)
                self.assertEqual(body["images"], [{"image_url": u, "url": u} for u in self.urls])

    async def test_explicit_modes_unchanged_on_official_host(self):
        self.config.update(interface_mode="custom_endpoint", base_url=GENERATIONS)
        url, body = await self.capture(self.refs)
        self.assertEqual(url, GENERATIONS)
        self.assertEqual(body["image_urls"], self.urls)
        self.config["interface_mode"] = "openai_image_multipart"
        self.post.reset_mock()
        result = await self.manager.call_api(self.refs, PROMPT, MODEL)
        self.assertIn("只接受一张", result)
        self.post.assert_not_called()

    async def test_multipart_retry_only_on_relay(self):
        error = response(400, {"error": "expected multipart/form-data"})
        self.post.side_effect = [error, error, self.post.return_value]
        result = await self.manager.call_api(self.refs, PROMPT, MODEL)
        self.assertIn("400", result)
        self.post.assert_called_once()
        self.config["base_url"] = "https://relay.example"
        self.assertEqual(await self.manager.call_api(self.refs, PROMPT, MODEL), self.output)
        self.assertEqual(self.post.call_count, 3)
        self.assertIn("data", self.post.call_args.kwargs)

    async def test_ark_primary_to_openai_backup(self):
        self.config.update(base_url=ARK_ENDPOINT, model=ARK_MODEL, backup_providers=[
            dict(base_url=ROOT + "/v1", interface_mode="openai_image", api_keys="backup", model=MODEL)
        ])
        self.post.side_effect = [response(429, {"error": "busy"}), self.post.return_value]
        self.assertEqual(await self.manager.call_api(self.refs, PROMPT, ARK_MODEL), self.output)
        first, second = self.post.call_args_list
        self.assertEqual(first.args, (ARK_ENDPOINT,))
        self.assertEqual(first.kwargs["json"]["image"], self.urls)
        self.assertNotIn("images", first.kwargs["json"])
        self.assertEqual(second.args, (EDITS,))
        self.assertEqual(second.kwargs["headers"]["Authorization"], "Bearer backup")
        self.assertEqual(second.kwargs["json"]["model"], MODEL)
        self.assertEqual(second.kwargs["json"]["images"], [{"image_url": u} for u in self.urls])
        self.assertNotIn("image", second.kwargs["json"])

    async def test_openai_primary_to_relay_backup(self):
        self.config["backup_providers"] = [dict(base_url="https://relay.example/v1", api_keys="backup")]
        self.post.side_effect = [response(429, {"error": "busy"}), self.post.return_value]
        self.assertEqual(await self.manager.call_api(self.refs, PROMPT, MODEL), self.output)
        first, second = self.post.call_args_list
        self.assertEqual(first.args, (EDITS,))
        self.assertNotIn("image", first.kwargs["json"])
        self.assertEqual(second.args, ("https://relay.example/v1/images/edits",))
        self.assertEqual(second.kwargs["headers"]["Authorization"], "Bearer backup")
        self.assertEqual(second.kwargs["json"]["image_urls"], self.urls)

    async def test_studio_order_and_limit_after_switching_provider(self):
        web = load_web_api()
        plugin = SimpleNamespace(
            context=None, conf=self.config, api_mgr=self.manager, img_mgr=MagicMock(),
            data_mgr=SimpleNamespace(record_generated_image=AsyncMock(), daily_stats={}, prompt_map={},
                                     user_counts={}, group_counts={}, get_generated_storage_stats=dict),
            _get_current_model=lambda: MODEL, _save_config=MagicMock(),
            _process_prompt_and_preset=lambda s: (s, "自定义", ""),
        )
        plugin.img_mgr.proxy = None
        handler = web.WebApiHandler(plugin)
        self.assertEqual((await handler.handle_status())["data"]["openai_reference_limit"], 16)
        web.request.get_json = AsyncMock(return_value={"prompt": PROMPT, "images_base64": self.urls[::-1]})
        result = await handler.handle_generate_image()
        self.assertEqual(result["data"]["reference_count"], 2)
        self.assertEqual(self.post.call_args.kwargs["json"]["images"], [{"image_url": u} for u in self.urls[::-1]])
        for base, limit in [("https://relay.example/v1", None), (ROOT, 16)]:
            web.request.get_json = AsyncMock(return_value={"config": {"base_url": base}})
            self.assertEqual((await handler.handle_save_config())["data"]["openai_reference_limit"], limit)
