import base64
import importlib
import io
import pathlib
import sys
import types
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image


ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGE = "shoubanhua_test_package"


def load_api_manager():
    if PACKAGE not in sys.modules:
        package = types.ModuleType(PACKAGE)
        package.__path__ = [str(ROOT)]
        sys.modules[PACKAGE] = package

    if "astrbot" not in sys.modules:
        astrbot = types.ModuleType("astrbot")
        astrbot.logger = types.SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
            error=lambda *args, **kwargs: None,
        )
        sys.modules["astrbot"] = astrbot

    return importlib.import_module(f"{PACKAGE}.api_manager").ApiManager


class ApiEndpointBuildTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ApiManager = load_api_manager()

    def setUp(self):
        self.manager = self.ApiManager({})

    def test_chat_mode_replaces_version_and_endpoint(self):
        self.assertEqual(
            self.manager._normalize_generic_chat_url(
                "https://api.example.com/openai/v1beta/chat/completions"
            ),
            "https://api.example.com/openai/v1/chat/completions",
        )

    def test_image_mode_replaces_version_and_endpoint(self):
        self.assertEqual(
            self.manager._convert_to_images_api_url(
                "https://api.example.com/v1/images/generations"
            ),
            "https://api.example.com/v1/images/generations",
        )

    def test_gemini_mode_always_uses_v1beta(self):
        self.assertEqual(
            self.manager._build_gemini_api_url(
                "https://generativelanguage.googleapis.com/v1/models/old:generateContent",
                "models/gemini-2.5-flash-image",
            ),
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash-image:generateContent",
        )


class ImagesApiMultipartTest(unittest.IsolatedAsyncioTestCase):
    model = "flux2-klein-9b"
    mode = "openai_image_multipart"

    async def asyncSetUp(self):
        self.requests = []
        app = web.Application()
        app.router.add_post("/{path:.*}", self.capture_request)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)

        image = io.BytesIO()
        Image.new("RGB", (16, 16), "red").save(image, format="PNG")
        self.reference = image.getvalue()

        self.manager = load_api_manager()({
            "base_url": str(self.server.make_url("/v1")),
            "interface_mode": self.mode,
            "api_keys": ["test-key"],
            "model": self.model,
        })
        self.addAsyncCleanup(self.close_client)

    async def close_client(self):
        if self.manager._session is not None:
            await self.manager._session.close()

    async def capture_request(self, request):
        files = []
        if request.content_type == "multipart/form-data":
            fields = {}
            for name, value in (await request.post()).items():
                if isinstance(value, web.FileField):
                    files.append((name, value.file.read()))
                else:
                    fields[name] = value
        else:
            fields = await request.json()
        self.requests.append((request.path, request.content_type, fields, files))
        if request.path.startswith("/unavailable/"):
            return web.json_response({"error": "Unavailable"}, status=503)
        return web.json_response({"data": [{"b64_json": base64.b64encode(b"output").decode()}]})

    async def test_multipart_edits_upload_one_file_on_first_request(self):
        result = await self.manager.call_api([self.reference], "Create a figurine", self.model)

        self.assertEqual(result, b"output")
        self.assertEqual(len(self.requests), 1)
        path, content_type, fields, files = self.requests[0]
        self.assertEqual(path, "/v1/images/edits")
        self.assertEqual(content_type, "multipart/form-data")
        self.assertEqual(files, [("image", self.reference)])
        self.assertEqual(fields["model"], self.model)
        self.assertEqual(fields["prompt"], "Create a figurine")
        self.assertEqual(fields["size"], "1024x1024")
        self.assertEqual(fields["n"], "1")

    async def test_new_mode_still_sends_json_for_text_to_image(self):
        result = await self.manager.call_api([], "Create a figurine", self.model)

        self.assertEqual(result, b"output")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0][:2], ("/v1/images/generations", "application/json"))

    async def test_existing_mode_still_sends_json_for_edits(self):
        self.manager.config["interface_mode"] = "openai_image"
        result = await self.manager.call_api([self.reference], "Create a figurine", self.model)

        self.assertEqual(result, b"output")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0][:2], ("/v1/images/edits", "application/json"))

    async def test_multiple_references_return_an_error_before_upload(self):
        result = await self.manager.call_api([self.reference] * 2, "Create a figurine", self.model)

        self.assertIn("只接受一张参考图", result)
        self.assertEqual(self.requests, [])

    async def test_backup_supplier_can_select_multipart_independently(self):
        self.manager.config.update({
            "base_url": str(self.server.make_url("/unavailable/v1")),
            "interface_mode": "openai_image",
            "backup_providers": [{
                "base_url": str(self.server.make_url("/v1")),
                "interface_mode": self.mode,
                "model": self.model,
                "api_keys": ["backup-key"],
            }],
        })

        result = await self.manager.call_api([self.reference], "Create a figurine", self.model)

        self.assertEqual(result, b"output")
        self.assertEqual([record[:2] for record in self.requests], [
            ("/unavailable/v1/images/edits", "application/json"),
            ("/v1/images/edits", "multipart/form-data"),
        ])
        self.assertEqual(self.requests[1][3], [("image", self.reference)])

if __name__ == "__main__":
    unittest.main()
