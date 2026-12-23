"""仅从当前消息确定 QQ 头像来源。不要从模型生成的提示词或群聊历史猜测 QQ 号。"""
import re
from collections import Counter
from dataclasses import dataclass

from astrbot.core.message.components import At, Image, Reply

from .utils import norm_id


class AvatarError(ValueError):
    """本次请求缺少指定头像，不能改用旧图或文生图。"""


@dataclass(frozen=True)
class AvatarRequest:
    ids: tuple[str, ...]
    explicit: bool = False
    use_reply: bool = False
    error: str = ""


_AVATAR = r"的?(?:(?:当前|现在|原来)的?)?(?:qq|群)?头像"
_SELF = re.compile(r"(?:我(?:自己|本人)?|(?<![他她你])自己|(?<![他她你])本人)" + _AVATAR)
_SELF_EDIT = re.compile(r"(?:帮|给|替)我(?:把|将|改|修改|美化|重绘|处理|修|调整)(?:一下|下)?(?:qq|群)?头像")
_BOT = re.compile(r"(?:你(?:自己|本人)?|机器人|bot)" + _AVATAR)
_REPLY = re.compile(r"(?:他|她|ta|对方|楼上|(?:被)?(?:引用|回复)(?:消息)?的?(?:人|用户|群友|发送者)?)" + _AVATAR)
_TOGETHER = re.compile(r"我(?=[和跟与、及]@)|(?<=@)[和跟与、及]我")
_ACTION = re.compile(
    r"画|绘|生成|做|改|换|加|戴|变|合成|合影|合照|同框|手办|[qQ]版|设计|创作|打扮|"
    r"制作|转成|处理|编辑|修图|美化|[Pp]图|[Pp]个|来一?张|让.{0,64}一起"
)


def is_drawing_request(text: str) -> bool:
    """仅在有绘图意图时提示对话模型或跳过智能工具的关键词分类。"""
    if not text or any(word in text for word in ("怎么改", "如何修改", "好看吗", "不要画", "别画")):
        return False
    return bool(_ACTION.search(text))


def _message_parts(event, bot_id):
    """保留真实 At 与文本的相对位置。引用中的正文和昵称不参与目标识别。"""
    segments = getattr(event.message_obj, "message", None) or []
    reply_id = ""
    counts = Counter()
    for seg in segments:
        if isinstance(seg, Reply):
            reply_id = norm_id(getattr(seg, "sender_id", None))
            if reply_id in ("", "0"):
                reply_id = norm_id(getattr(seg, "qq", None))
        elif isinstance(seg, At):
            counts[norm_id(seg.qq)] += 1

    # 仅解析原消息里的显式 @数字。先提取号码，再去空白，避免把后面的 2K 等拼进号码。
    text = ""
    targets = []

    def mention(uid):
        nonlocal text
        if not uid or uid == "all" or (uid in (bot_id, reply_id) and counts[uid] < 2):
            return
        targets.append((len(text), uid))
        text += "@"

    def plain(value):
        nonlocal text
        pieces = re.split(r"@([0-9]+)", value)
        for index, part in enumerate(pieces):
            if index % 2:
                mention(part)
            else:
                text += re.sub(r"\s+", "", part).lower()

    if not any(getattr(seg, "text", None) for seg in segments if not isinstance(seg, Reply)):
        plain(str(getattr(event, "message_str", "") or ""))
    for seg in segments:
        if isinstance(seg, At):
            mention(norm_id(seg.qq))
        elif not isinstance(seg, Reply) and getattr(seg, "text", None):
            plain(seg.text)
    has_attachment = any(isinstance(seg, (Image, Reply)) for seg in segments)
    return text, reply_id, targets, has_attachment


def resolve_avatars(event, bot_id: str, *, mentions_only: bool = False) -> AvatarRequest | None:
    """返回有序去重的目标。原有的非绘图场景仅提取显式 @。"""
    bot_id = norm_id(bot_id)
    text, reply_id, targets, has_attachment = _message_parts(event, bot_id)
    platform = norm_id(getattr(event, "get_platform_name", lambda: "")()).lower()
    qq_platform = not platform or platform in {"aiocqhttp", "onebot", "onebot11", "onebot_v11", "qq", "qq_official"}
    if mentions_only:
        if not targets or not qq_platform:
            return None
        return AvatarRequest(tuple(dict.fromkeys(uid for _, uid in targets)))

    has_mentions = bool(targets)
    self_match = _SELF.search(text)
    if not self_match and has_mentions:
        # “把我和 @群友 画在一起”包含发送者，“帮我画 @群友”仅包含群友。
        self_match = _TOGETHER.search(text)
    elif not self_match and not has_attachment:
        # “帮我改一下头像”指向本人，但有附件或引用时仍按普通图片编辑。
        self_match = _SELF_EDIT.search(text)
    if self_match:
        targets.append((self_match.start(), norm_id(event.get_sender_id())))
    bot_match = _BOT.search(text)
    if bot_match:
        targets.append((bot_match.start(), bot_id))

    reply_match = _REPLY.search(text)
    use_reply = bool(reply_match and (not has_mentions or "引用" in text or "回复" in text))
    if use_reply:
        if not reply_id or reply_id == "0":
            return AvatarRequest((), explicit=True, error="找不到被引用消息的发送者，请回复对方的消息或直接 @ 对方。")
        targets.append((reply_match.start(), reply_id))
    if not targets:
        if "@" in text and "头像" in text:
            return AvatarRequest((), explicit=True, error="没有识别到群友的 QQ 号，请在群里实际 @ 对方。")
        return None

    explicit = "头像" in text or bool(self_match)
    if not qq_platform:
        if not explicit:
            return None
        return AvatarRequest((), explicit=True, error="当前平台无法读取 QQ 头像，请直接发送图片。")

    ids = tuple(dict.fromkeys(uid for _, uid in sorted(targets)))
    if any(not re.fullmatch(r"[1-9][0-9]*", uid) for uid in ids):
        return AvatarRequest((), explicit=True, error="没有拿到有效的 QQ 号，请直接发送头像图片。")
    return AvatarRequest(ids, explicit=explicit, use_reply=use_reply)
