"""Run the plugin's actual handlers with fake AstrBot events and offline image providers."""
import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from test_seedream55 import ENDPOINT as ARK_ENDPOINT, MODEL as ARK_MODEL, b64, fixture, unpack


class At:
    def __init__(self, qq):
        self.qq = qq


class Plain:
    def __init__(self, text):
        self.text = text


class Reply:
    def __init__(self, uid, *chain):
        self.sender_id = uid
        self.chain = chain


class Image:
    def __init__(self, data):
        self.file = "base64://" + b64(data)

    fromBytes = staticmethod(lambda data: Image(data))


def load_plugin():
    def decorator(*args, **kwargs):
        return lambda fn: fn

    def tool(name):
        def register(fn):
            fn.tool_name = name
            return fn
        return register

    class Star:
        def __init__(self, context):
            self.context = context

    filters = NS(llm_tool=tool, on_llm_request=decorator, event_message_type=decorator,
                 command=decorator, EventMessageType=NS(ALL=0))
    package = types.ModuleType("avatar_test_package")
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    modules = {
        package.__name__: package,
        "astrbot": NS(logger=MagicMock()),
        "astrbot.api.event": NS(filter=filters),
        "astrbot.api.star": NS(Star=Star, Context=object, StarTools=MagicMock(), register=decorator),
        "astrbot.core": NS(AstrBotConfig=dict),
        "astrbot.core.message.components": NS(At=At, Image=Image, Reply=Reply, Plain=Plain, Node=object, Nodes=object),
        "astrbot.core.platform.astr_message_event": NS(AstrMessageEvent=object),
        "quart": NS(jsonify=lambda data: data, request=None, send_file=None),
    }
    with patch.dict(sys.modules, modules):
        return importlib.import_module(package.__name__ + ".main")


def event(*segments, sender="10001", platform="aiocqhttp"):
    parts = [Plain(seg) if isinstance(seg, str) else seg for seg in segments]
    text = "".join(seg.text for seg in parts if isinstance(seg, Plain))
    return NS(message_obj=NS(message=parts, message_id="test"), message_str=text,
              self_id="90001", get_sender_id=lambda: sender, get_group_id=lambda: "20001",
              get_platform_name=lambda: platform, unified_msg_origin="test", is_at_or_wake_command=True,
              send=AsyncMock(), chain_result=lambda parts: parts, stop_event=MagicMock())


class AvatarToolTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_plugin()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.main.StarTools.get_data_dir.return_value = tmp.name
        self.p = self.main.ShoubanhuaPlugin(NS(get_config=dict), {
            "enable_user_limit": False, "llm_cooldown_seconds": 0, "enable_rebellious_mode": False,
            "llm_show_progress": False, "interface_mode": "openai_image",
            "model": "gpt-image-2.6-flare", "base_url": "https://api.openai.com", "api_keys": ["test"]
        })
        self.p._maybe_stage_after_grace = AsyncMock(return_value=False)
        self.p.data_mgr.record_usage = AsyncMock()
        self.p.data_mgr.record_generated_image = AsyncMock()
        self.photos = dict(zip(["10001", "10002", "10003", "90001"], map(fixture, ["red", "green", "blue", "orange"])))
        self.avatar = self.p.img_mgr.get_avatar = AsyncMock(side_effect=self.photos.get)
        self.generate = self.p.api_mgr.call_api = AsyncMock(return_value=fixture("pink"))
        self.tools = [self.p.avatar_edit_tool, self.p.image_edit_tool,
                      self.p.text_to_image_tool, self.p.smart_generate_tool]

    async def test_registered_and_guidance_is_scoped_to_active_tools(self):
        self.assertEqual(self.p.avatar_edit_tool.tool_name, "shoubanhua_avatar_edit")
        req = NS(func_tool=NS(get_tool=lambda name: NS(active=True)), system_prompt="original")
        for e in (event("帮我画一个新头像"), event("我的头像好看吗"), event("看看今天的天气")):
            await self.p.hint_avatar_tool(e, req)
            self.assertEqual(req.system_prompt, "original")
        e = event("给我的头像戴帽子")
        await self.p.hint_avatar_tool(e, req)
        await self.p.hint_avatar_tool(e, req)
        self.assertEqual(req.system_prompt.count("shoubanhua_avatar_edit"), 1)
        for tool in [None, NS(active=False)]:
            req = NS(func_tool=NS(get_tool=lambda name: tool), system_prompt="")
            await self.p.hint_avatar_tool(e, req)
            self.assertEqual(req.system_prompt, "")
        self.avatar.assert_not_awaited()
        self.generate.assert_not_awaited()

    async def test_all_tools_resolve_self_without_at_and_ignore_model_supplied_numbers(self):
        for tool in self.tools:
            with self.subTest(tool=tool.tool_name):
                self.avatar.reset_mock()
                self.generate.reset_mock()
                e = event("给我的头像戴一顶红帽子")
                opts = {"use_message_images": False} if tool == self.p.image_edit_tool else {}
                result = await tool(e, "add a red hat @10002", **opts)
                self.assertIn("TOOL_SUCCESS", result)
                self.avatar.assert_awaited_once_with("10001")
                self.generate.assert_awaited_once()
                self.assertEqual(self.generate.await_args.args[0], [self.photos["10001"]])
                self.assertFalse(self.generate.await_args.kwargs["use_text_to_image_api"])
                e.send.assert_awaited_once()

    async def test_mention_only_is_one_download_and_one_edit_in_every_route(self):
        for tool in self.tools:
            self.avatar.reset_mock()
            e = event(At("90001"), "帮我给", At(10002), "的头像加一顶帽子")
            await tool(e, "add a hat")
            self.avatar.assert_awaited_once_with("10002")
            self.assertEqual(self.generate.await_args.args[0], [self.photos["10002"]])

    async def test_implicit_self_only_without_an_attached_source(self):
        for text in ["帮我改一下头像", "给我把头像换成水彩", "把自己的 QQ 头像改成漫画风"]:
            with self.subTest(text=text):
                self.avatar.reset_mock()
                await self.p.smart_generate_tool(event(text), "水彩")
                self.avatar.assert_awaited_once_with("10001")
        self.avatar.reset_mock()
        await self.p.image_edit_tool(event(Image(fixture("yellow")), "帮我改一下头像"), "水彩")
        self.avatar.assert_not_awaited()

    async def test_smart_tool_recognizes_two_group_members_without_photo_attachments(self):
        e = event(At("90001"), "让", At("10002"), "和", At("10003"), "一起吃火锅")
        await self.p.smart_generate_tool(e)
        self.generate.assert_awaited_once()
        self.assertEqual(self.generate.await_args.args[0], [self.photos["10002"], self.photos["10003"]])

    async def test_successful_joint_edit_uses_one_quota_and_one_gallery_record(self):
        self.p.conf["enable_user_limit"] = True
        self.p.data_mgr.user_counts = {"10001": 2}
        self.p.data_mgr.decrease_user_count = AsyncMock()
        await self.p.avatar_edit_tool(event("把我和", At("10002"), "画在一起"), "合影")
        self.generate.assert_awaited_once()
        self.p.data_mgr.decrease_user_count.assert_awaited_once_with("10001", 1)
        self.p.data_mgr.record_generated_image.assert_awaited_once()

    async def test_dry_run_reports_targets_without_fetching_or_charging(self):
        self.p.is_admin = lambda e: True
        e = event("测试智能判断 把我和", At("10002"), "画在一起")
        result = [r async for r in self.p.on_test_smart_detect(e)]
        self.assertIn("识别到 2 个 QQ 头像", result[0][0].text)
        self.avatar.assert_not_awaited()
        self.generate.assert_not_awaited()

    async def test_attachments_stay_first_when_used_with_avatars(self):
        original = fixture("yellow")
        e = event("把我的头像和", At("10002"), "一起放到这张照片里", Image(original))
        await self.p.image_edit_tool(e, "合照")
        images = self.generate.await_args.args[0]
        self.assertEqual(images, [self.p.img_mgr._extract_first_frame_sync(original),
                                  self.photos["10001"], self.photos["10002"]])

    async def test_reference_order_duplicates_and_bot_wakeup(self):
        cases = [
            (event(At("90001"), "把我和", At("10002"), "画在一起"), ["10001", "10002"]),
            (event("让", At("10002"), "和我一起合照"), ["10002", "10001"]),
            (event("帮我画", At("10003"), At("10002"), At("10003"), At("all")), ["10003", "10002"]),
            (event("帮我画 @10002 2K 图"), ["10002"]),
            (event("让我的头像和你的头像同框"), ["10001", "90001"]),
            (event(Reply("10003"), "把他的头像和我的头像画在一起"), ["10003", "10001"]),
            (event(At("10001"), "和我的头像合照"), ["10001"]),
        ]
        for e, ids in cases:
            with self.subTest(text=e.message_str):
                self.generate.reset_mock()
                self.avatar.reset_mock()
                await self.p.avatar_edit_tool(e, "同框")
                self.assertEqual([c.args[0] for c in self.avatar.await_args_list], ids)
                self.generate.assert_awaited_once()
                self.assertEqual(self.generate.await_args.args[0], [self.photos[uid] for uid in ids])

    async def test_bot_avatar_is_distinct_from_persona_selfie(self):
        self.p._persona_mode = True
        self.p.persona_photo_tool = AsyncMock(return_value="persona")
        for tool in self.tools:
            await tool(event(At("90001"), "把你的头像改成穿西装的样子"), "换装")
            self.assertEqual(self.generate.await_args.args[0], [self.photos["90001"]])
        self.p.persona_photo_tool.assert_not_awaited()
        await self.p.text_to_image_tool(event("给我看看你的自拍"), "给我看看你的自拍")
        self.p.persona_photo_tool.assert_awaited_once()

    async def test_reply_avatar_excludes_quoted_photo_and_automatic_at(self):
        e = event(Reply(10002, Image(fixture("yellow"))), At(10002), "把他的头像改成手办")
        await self.p.smart_generate_tool(e, "手办化")
        self.avatar.assert_awaited_once_with("10002")
        self.assertEqual(self.generate.await_args.args[0], [self.photos["10002"]])

    async def test_ordinary_reply_uses_photo_and_ignores_automatic_at(self):
        e = event(Reply(10002, Image(fixture("yellow"))), At(10002), "把这张照片改成水彩")
        await self.p.image_edit_tool(e, "水彩")
        self.avatar.assert_not_awaited()
        self.assertEqual(len(self.generate.await_args.args[0]), 1)

    async def test_missing_or_incomplete_avatar_never_uses_history_or_charges(self):
        self.p._get_recent_session_image_context = AsyncMock(return_value=[fixture("black")])
        self.p.data_mgr.decrease_user_count = AsyncMock()
        self.p.conf["enable_user_limit"] = True
        self.p.data_mgr.user_counts = {"10001": 5}
        for tool in self.tools:
            for e in (event("把我和", At("10004"), "画在一起"),
                      event("把他的头像改成手办"), event("把我的头像改成手办", sender="openid"),
                      event("把我的头像改成手办", platform="telegram")):
                with self.subTest(tool=tool.tool_name, text=e.message_str):
                    result = await tool(e, "手办化")
                    self.assertIn("TOOL_FAILED", result)
        self.p._get_recent_session_image_context.assert_not_awaited()
        self.p.data_mgr.decrease_user_count.assert_not_awaited()
        self.generate.assert_not_awaited()
        self.assertEqual(self.p._user_last_image_gen, {})

    async def test_no_target_does_not_guess_self(self):
        result = await self.p.avatar_edit_tool(event("把小明改成水彩"), "我的头像")
        self.assertIn("没有确定头像主人", result)
        self.avatar.assert_not_awaited()
        self.generate.assert_not_awaited()

    async def test_no_billing_on_avatar_chat_or_text_only_nickname(self):
        self.assertIn("没有识别到", await self.p.image_edit_tool(event("帮我修改 @小明 的头像"), "水彩"))
        await self.p.smart_generate_tool(event("我的头像好看吗"))
        self.avatar.assert_not_awaited()
        self.generate.assert_not_awaited()

    async def test_ordinary_text_generation_and_followup_still_work(self):
        await self.p.text_to_image_tool(event("帮我画一张新头像"), "a new avatar")
        self.assertEqual(self.generate.await_args.args[0], [])
        self.assertTrue(self.generate.await_args.kwargs["use_text_to_image_api"])
        await self.p.image_edit_tool(event("把刚才那张改成水彩"), "继续改")
        self.assertEqual(self.generate.await_args.args[0], [fixture("pink")])
        self.avatar.assert_not_awaited()

    async def test_disabled_cooldown_and_quota_guards(self):
        self.p.conf["enable_llm_tool"] = False
        e = event("把我的头像改成水彩")
        for tool in self.tools:
            self.assertIn("TOOL_UNAVAILABLE", await tool(e, "水彩"))
        self.p.conf["enable_llm_tool"] = True
        self.p._image_cooldown_seconds = 60
        self.p._update_image_cooldown("10001")
        self.assertIn("冷却", await self.p.avatar_edit_tool(e, "水彩"))
        self.avatar.assert_not_awaited()
        self.p._image_cooldown_seconds = 0
        self.p.conf["user_blacklist"] = ["10001"]
        self.assertIn("TOOL_FAILED", await self.p.avatar_edit_tool(e, "水彩"))
        self.generate.assert_not_awaited()

    async def test_bnn_self_and_no_fallback_on_missing_member(self):
        for i, (e, success) in enumerate([(event("bnn 把我的头像改成水彩"), True),
                                          (event("bnn 把", At("10004"), "头像改成水彩"), False)]):
            e.message_obj.message_id = str(i)
            self.generate.reset_mock()
            replies = [r async for r in self.p.on_figurine_request(e)]
            if success:
                self.assertEqual(self.generate.await_args.args[0], [self.photos["10001"]])
            else:
                self.assertIn("头像", replies[0][0].text)
                self.generate.assert_not_awaited()

    async def test_invalid_qq_response_uses_second_source_only_for_valid_images(self):
        mgr = self.main.ImageManager({})
        mgr._download_image = AsyncMock(side_effect=[b"<html>error</html>", fixture("green"), None, None])
        self.assertIsNotNone(await mgr.get_avatar("10001"))
        self.assertIsNone(await mgr.get_avatar("10002"))
        self.assertIn("q1.qlogo.cn", mgr._download_image.await_args_list[1].args[0])

    async def test_openai_and_ark_receive_both_avatars_in_order(self):
        for base_url, model in [("https://api.openai.com", "gpt-image-2.6-flare"), (ARK_ENDPOINT, ARK_MODEL)]:
            self.p.conf.update(base_url=base_url, model=model)
            self.p.api_mgr = self.main.ApiManager(self.p.conf)
            session = MagicMock()
            self.p.api_mgr._get_session = AsyncMock(return_value=session)
            resp = session.post.return_value.__aenter__.return_value
            resp.status = 200
            resp.text = AsyncMock(return_value=json.dumps({"data": [{"b64_json": b64(fixture("white"))}]}))
            await self.p.smart_generate_tool(event("把我和", At(10003), "画在一起"), "合照")
            session.post.assert_called_once()
            body = session.post.call_args.kwargs["json"]
            refs = body["image"] if model == ARK_MODEL else [r["image_url"] for r in body["images"]]
            self.assertEqual(list(map(unpack, refs)), [self.photos["10001"], self.photos["10003"]])
