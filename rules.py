"""消息管控：判断一条消息命中了哪条撤回规则。"""
import re

# 配置键 -> 面板名称
SWITCHES = {
    "card": "撤回所有卡片消息", "contact_card": "撤回名片", "miniapp": "撤回小程序",
    "tuwen": "撤回图文H5", "feed": "撤回图文卡片（群相册、频道帖子、分享卡片）",
    "video_share": "撤回视频分享", "map": "撤回位置消息", "music_together": "撤回一起听歌邀请",
    "chat_record": "撤回聊天记录", "voice": "撤回语音消息", "link": "撤回含链接的消息",
    "image": "撤回含图片的消息", "video": "撤回含视频的消息", "file": "撤回含文件的消息",
    "emoji": "撤回含表情的消息", "digits": "撤回含一长串数字的消息", "long": "撤回超长消息",
}
# 违规提示里的具体原因
REASONS = {
    "card": "卡片消息", "contact_card": "名片", "miniapp": "小程序", "tuwen": "图文H5",
    "feed": "图文卡片", "video_share": "视频分享", "map": "位置消息", "music_together": "一起听歌邀请",
    "chat_record": "聊天记录", "voice": "语音消息", "link": "含链接的消息", "image": "含图片的消息",
    "video": "含视频的消息", "file": "含文件的消息", "emoji": "含表情的消息",
    "digits": "含长串数字的消息", "long": "超长消息",
}
ARK = ("contact_card", "miniapp", "tuwen", "feed", "video_share", "map", "music_together")
LINK = re.compile(r"https?://|www\.|(?<![\w.@-])[a-z0-9-]+(\.[a-z0-9-]+)*\.(com|cn|net|org|top|xyz|cc|io|me)(?![a-z0-9])", re.I)
EMOJI = re.compile(r"<faceType=|[\U0001F300-\U0001FAFF\u2600-\u27BF]")


def match(data: dict, cfg) -> str | None:
    on = lambda key: bool(cfg("block_" + key, False))
    mtype = data.get("message_type") or 0
    ark = data.get("ark_data") or {}
    content = str(data.get("content") or "")
    if mtype == 3 or ark:
        if on("card"):
            return "card"
        kind = ark.get("ark_type")
        if kind in ARK and on(kind):
            return kind
    # 引用消息(103)里嵌套的是被引用内容，不能算在发送者头上
    elements = data.get("msg_elements") or []
    if on("chat_record") and mtype != 103 and (mtype == 102 or any(e.get("message_type") == 102 for e in elements)):
        return "chat_record"
    for att in data.get("attachments") or []:
        ctype = str(att.get("content_type") or "").lower()
        for key, hit in (("image", ctype.startswith("image")), ("video", ctype.startswith("video")),
                         ("voice", ctype == "voice" or ctype.startswith("audio")), ("file", ctype == "file")):
            if hit and on(key):
                return key
    if mtype == 3 or ark:
        return None
    if on("emoji") and EMOJI.search(content):
        return "emoji"
    text = re.sub(r"<@!?[^>]*>|<faceType=[^>]*>", "", content).strip()
    if on("link") and LINK.search(text):
        return "link"
    if on("digits"):
        low, high = int(cfg("digits_min", 7)), int(cfg("digits_max", 15))
        if any(low <= len(n) <= high for n in re.findall(r"\d+", text)):
            return "digits"
    if on("long") and len(text) > int(cfg("long_limit", 100)):
        return "long"
    return None
