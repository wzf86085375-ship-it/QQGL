import asyncio
import json
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

from astrbot.api.event.filter import EventMessageType

from . import member_events, rules

try:
    from botpy.http import Route
except Exception:
    Route = None


PLUGIN_DIR = Path(__file__).parent
DATA_DIR = Path(StarTools.get_data_dir("astrbot_plugin_group_manager")) if hasattr(StarTools, "get_data_dir") else PLUGIN_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATA_FILE = DATA_DIR / "group_data.json"


def _plain(value: Any) -> str:
    return str(value or "").strip()


def _get_attr(obj: Any, *names: str, default=None):
    for name in names:
        try:
            value = getattr(obj, name)
            if value is not None:
                return value
        except Exception:
            pass
    return default


class BotAPI:
    """QQ 官方 API v2 调用封装。通过 AstrBot 4.30.5 的 qq-botpy 客户端发起请求。"""
    class OfficialRoute(Route if Route else object):
        DOMAIN = "api.bot.qq.com"

    def __init__(self, bot):
        self.bot = bot

    async def request(self, method: str, path: str, *, params=None, payload=None):
        if Route is None or not self.bot:
            raise RuntimeError("当前事件不是 QQ 官方机器人事件，或 qq-botpy Route 不可用")
        route = self.OfficialRoute(method, path, **(params or {}))
        kwargs = {}
        if payload is not None:
            kwargs["json"] = payload
        return await self.bot.api._http.request(route, **kwargs)

    async def mute(self, group_id: str, member_id: str, seconds: int):
        from datetime import datetime, timedelta, timezone
        expires = (datetime.now(timezone.utc) + timedelta(seconds=int(seconds))).astimezone(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
        body = {"members": [{"op": "add", "member_openid": member_id, "mute_expire_at": expires}]}
        return await self.request("POST", "/v2/groups/{group_openid}/restrict_chat_setting", params={"group_openid": group_id}, payload=body)

    async def unmute(self, group_id: str, member_id: str):
        body = {"members": [{"op": "del", "member_openid": member_id, "mute_expire_at": ""}]}
        return await self.request("POST", "/v2/groups/{group_openid}/restrict_chat_setting", params={"group_openid": group_id}, payload=body)

    async def kick(self, group_id: str, member_id: str):
        body = {"member_openids": [member_id]}
        return await self.request("POST", "/v2/groups/{group_openid}/batch_remove_members", params={"group_openid": group_id}, payload=body)

    async def recall(self, group_id: str, message_id: str, member_id: str | None = None):
        params = {"group_openid": group_id, "message_id": message_id}
        if member_id:
            params["member_openid"] = member_id
        return await self.request("DELETE", "/v2/groups/{group_openid}/messages/{message_id}", params=params)


HELP_TEXT = """管理员指令
@目标 禁言
@目标 禁言（）分钟
@目标 解除禁言
@目标 踢了
@目标 白名单
@目标 解除白名单
@目标 特权
@目标 解除特权
@目标 消除警告（）次
@目标 清空警告
@目标 投票禁言

群员/特权指令
@群管理机器人 查询
@群管理机器人 格式
@目标 投票禁言（仅特权成员）
@目标 同意
@目标 反对"""


class GroupManagerPlugin(Star):
    def __init__(self, context: Context, config):
        super().__init__(context)
        self.config = config
        self.data = self._load()
        self.vote_tasks: dict[str, asyncio.Task] = {}
        self.bot_by_group = {}
        self.recent: dict[tuple, list] = {}  # (群, 成员) -> [(时间, 消息ID)]
        self._move_defaults()
        self._migrate_words()
        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text("utf-8"))
        self.group_keys = [k for k in schema["group_configs"]["templates"]["group"]["items"]
                           if k not in ("group_name", "group_id", "custom", "whitelist_view", "privileged_view")]
        for g in self.data.get("groups", {}).values():
            for vote in g.get("votes", {}).values():
                vote["closed"] = True
        self._sync_groups()
        self.member_state = member_events.install()
        self.member_state["enabled"] = True
        self.member_state["handler"] = self._on_member
        self.member_state["robot_handler"] = self._on_robot

    def _name(self, uid):
        return self.data.get("names", {}).get(uid) or "未知昵称"

    def _remember_names(self, event, uid):
        data = self._raw_data(event)
        author = data.get("author") or {}
        people = {uid: author.get("member_nickname") or author.get("username")}
        for m in data.get("mentions") or []:
            people[_plain(m.get("member_openid") or m.get("id"))] = m.get("member_nickname") or m.get("username")
        names = self.data.setdefault("names", {})
        changed = False
        for key, name in people.items():
            if key and name and names.get(key) != name:
                names[key] = name
                changed = True
        if changed:
            self._save()
            listed = {x for g in self.data.get("groups", {}).values() for x in g["whitelist"] + g["privileged"]}
            if listed & set(people):
                self._refresh_lists()

    def _member_lines(self, g, key):
        return [f"{self._name(uid)}（ID尾号 {uid[-6:]}）" for uid in g.get(key, [])]

    def _refresh_lists(self):
        """名单显示在各群的配置条目里。"""
        self._sync_groups()

    async def _on_member(self, client, data, joined):
        gid = data.get("group_openid")
        kind = "welcome" if joined else "leave"
        text = _plain(self._gcfg(gid, kind + "_text", ""))
        if not self._gcfg(gid, "enabled", True) or not self._gcfg(gid, kind + "_enabled", True) or not gid or not text:
            return
        async def send(**body):
            try:
                await client.api.post_group_message(group_openid=gid, event_id=data.get("event_id"), **body)
            except Exception:
                await client.api.post_group_message(group_openid=gid, **body)

        try:
            try:
                await send(msg_type=2, markdown={"content": self._member_card(client, data, joined, text)})
            except Exception as e:
                logger.warning("群管 Markdown 进退群消息发送失败，改发纯文字：%s", e)
                await send(msg_type=0, content=text)
        except Exception as e:
            logger.warning("群管进退群消息发送失败：%s", e)

    def _member_card(self, client, data, joined, text):
        """第一行：小头像 + @新成员（退群的人无法 @，显示昵称）；下面是自定义内容。"""
        uid = _plain(data.get("member_openid"))
        if not uid:
            return text
        avatar = self._avatar(client.api, uid)
        if joined:
            who = f'<qqbot-at-user id="{uid}" />'
        else:
            # 昵称是用户自定义内容，去掉 Markdown 和标签符号
            who = re.sub(r"[<>\[\]()!*_`#~|\\\r\n]", "", self.data.get("names", {}).get(uid, "")) or "一位成员"
        return f"{avatar}{who}\n\n{text}"

    def _migrate_words(self):
        """把旧版逐条规则里的违禁词并入统一词库。"""
        old = self._cfg("word_rules", []) or []
        if not old:
            return
        words = [str(w).strip() for w in self._cfg("banned_words", []) or []]
        words += [str(r.get("word", "")).strip() for r in old]
        merged = list(dict.fromkeys(w for w in words if w))
        if "default_config" in self.config:
            self.config["default_config"]["banned_words"] = merged
        else:
            self.config["banned_words"] = merged
        self.config["word_rules"] = []
        if hasattr(self.config, "save_config"):
            self.config.save_config()

    def _load(self):
        try:
            return json.loads(DATA_FILE.read_text("utf-8"))
        except Exception:
            return {"groups": {}}

    def _save(self):
        DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="gm_", dir=str(DATA_FILE.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, DATA_FILE)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _group(self, gid: str):
        groups = self.data.setdefault("groups", {})
        return groups.setdefault(gid, {"warnings": {}, "whitelist": [], "privileged": [], "votes": {}, "history": []})

    def _move_defaults(self):
        """v1.0.7：默认设置收进 default_config，把原来的值搬过去（只做一次）。"""
        if self.config.get("defaults_moved") or "default_config" not in self.config:
            return
        box = dict(self.config["default_config"])
        for key in box:
            if key in self.config:
                box[key] = self.config[key]
        self.config["default_config"] = box
        self.config["defaults_moved"] = True
        if hasattr(self.config, "save_config"):
            self.config.save_config()

    def _cfg(self, key, default=None):
        box = self.config.get("default_config") or {}
        if key in box:
            return box[key]
        try:
            return self.config.get(key, default)
        except Exception:
            return default

    def _override(self, gid):
        return next((e for e in self._cfg("group_configs", []) or [] if e.get("group_id") == gid), None)

    def _gcfg(self, gid, key, default=None):
        """群开启了独立配置就用群里的值，否则用默认配置。"""
        entry = self._override(gid)
        if entry and entry.get("custom") and key in entry:
            return entry[key]
        return self._cfg(key, default)

    def _group_label(self, gid):
        return self.data.get("groups", {}).get(gid, {}).get("name") or f"群尾号 {gid[-6:]}"

    def _seen_group(self, gid, name=None):
        g = self._group(gid)
        changed = g.pop("left", False)
        if name and g.get("name") != name:
            g["name"] = str(name)
            changed = True
        if changed or not self._override(gid):
            self._save()
            self._sync_groups()

    def _sync_groups(self):
        """面板群列表：补齐新群；未开独立配置的群跟随默认值。"""
        old = {e.get("group_id"): e for e in self._cfg("group_configs", []) or []}
        entries = []
        for gid, g in self.data.get("groups", {}).items():
            entry = old.get(gid)
            if g.get("left") and not (entry and entry.get("custom")):
                continue
            if not (entry and entry.get("custom")):
                entry = {"__template_key": "group", "custom": False}
                for key in self.group_keys:
                    value = self._cfg(key)
                    if value is not None:
                        entry[key] = list(value) if isinstance(value, list) else value
            # 名单按群保存，与是否开启独立配置无关
            entry["whitelist_view"] = self._member_lines(g, "whitelist")
            entry["privileged_view"] = self._member_lines(g, "privileged")
            entry["group_id"] = gid
            entry["group_name"] = self._group_label(gid) + ("（机器人已退出）" if g.get("left") else "")
            entries.append(entry)
        self.config["group_configs"] = entries
        if hasattr(self.config, "save_config"):
            self.config.save_config()

    async def _on_robot(self, data, joined):
        gid = _plain(_get_attr(data, "group_openid", default=""))
        if not gid:
            return
        if joined:
            self._seen_group(gid)
        else:
            self._group(gid)["left"] = True
            self._save()
            self._sync_groups()

    def _event_ids(self, event):
        msg = getattr(event, "message_obj", None)
        gid = _plain(_get_attr(msg, "group_id", default=""))
        sender = _get_attr(msg, "sender", default=None)
        uid = _plain(_get_attr(sender, "user_id", "id", default=""))
        raw = _get_attr(msg, "raw_message", default=None)
        if not uid:
            author = _get_attr(raw, "author", default=None)
            uid = _plain(_get_attr(author, "id", "user_openid", default=""))
        return gid, uid, raw

    def _raw_data(self, event):
        raw = _get_attr(getattr(event, "message_obj", None), "raw_message", default=None)
        data = _get_attr(raw, "raw_data", default=None)
        return data if isinstance(data, dict) else {}

    def _is_admin(self, event) -> bool:
        """QQ 群消息事件自带发言人的群角色：owner / admin / member。"""
        author = self._raw_data(event).get("author") or {}
        return str(author.get("member_role", "")).lower() in ("owner", "admin")

    def _at_bot(self, event) -> bool:
        if any(m.get("is_you") for m in self._raw_data(event).get("mentions") or []):
            return True
        # 仅 @ 消息模式下事件可能不带 mentions，AstrBot 会补一个指向机器人的 At
        get_messages = getattr(event, "get_messages", None)
        if not get_messages:
            return False
        me = str(event.get_self_id())
        return any(str(getattr(c, "qq", "")) == me for c in get_messages())

    def _mentions(self, event):
        """被 @ 的成员 OpenID，不含机器人。"""
        found = []
        for m in self._raw_data(event).get("mentions") or []:
            if m.get("is_you") or m.get("bot") or m.get("scope") == "all":
                continue
            uid = _plain(m.get("member_openid") or m.get("id"))
            if uid:
                found.append(uid)
        return found

    def _text(self, event):
        try:
            return event.get_message_str().strip()
        except Exception:
            return ""

    def _botapi(self, event):
        return BotAPI(_get_attr(event, "bot", default=None))

    async def _vote_finish(self, gid, vote_id):
        await asyncio.sleep(max(10, int(self._gcfg(gid, "vote_duration", 120))))
        g = self._group(gid)
        vote = g.get("votes", {}).get(vote_id)
        if not vote or vote.get("closed"):
            return
        vote["closed"] = True
        yes, no = len(vote.get("yes", [])), len(vote.get("no", []))
        total = yes + no
        passed = total >= int(self._gcfg(gid, "vote_min_votes", 3)) and yes / max(total, 1) >= float(self._gcfg(gid, "vote_pass_ratio", 0.6))
        result = "未通过"
        if passed:
            try:
                bot = self.bot_by_group.get(gid)
                if not bot:
                    raise RuntimeError("未找到该群机器人会话，请确认机器人仍在线")
                await BotAPI(bot).mute(gid, vote["target"], int(vote.get("minutes", self._gcfg(gid, "vote_mute_minutes", 10))) * 60)
                result = "已通过"
            except Exception as exc:
                logger.warning("群管投票禁言失败：%s", exc)
                result = "已通过（禁言失败，请管理员处理）"
        vote["result"] = result
        self._save()
        await self._send_vote_result(gid, vote, yes, no)

    async def _send_vote_result(self, gid, vote, yes, no):
        now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        by = vote.get("by", "")
        api = _get_attr(self.bot_by_group.get(gid), "api", default=None)

        def card(who):
            return "\n".join(["投票结束", f"同意：{yes}人", f"反对：{no}人", f"结果：{vote['result']}",
                              f"投票发起人：{who}", f"结束时间：{now}"])

        plain = card(f"@{self._name(by)}")
        try:
            try:
                await api.post_group_message(group_openid=gid, msg_type=2, markdown={
                    "content": card(f'<qqbot-at-user id="{by}" />')})
            except Exception as e:
                logger.warning("群管投票结果 Markdown 发送失败，改发纯文字：%s", e)
                await self.context.send_message(vote["umo"], MessageChain().message(plain))
        except Exception as exc:
            logger.warning("群管投票结果发送失败：%s", exc)

    def _say(self, event, text):
        # 回复后停止事件，避免大模型或其他插件再次回应
        return event.plain_result(text).stop_event()

    async def _punish(self, event, api, gid, uid, g, reason):
        """撤回、记一次警告，达到次数后禁言，返回群提示。"""
        count = int(g["warnings"].get(uid, 0)) + 1
        g["warnings"][uid] = count
        self._save()
        if self._gcfg(gid, "recall_enabled", True):
            try:
                mid = _plain(_get_attr(getattr(event, "message_obj", None), "message_id", default=""))
                if mid:
                    await api.recall(gid, mid)
            except Exception as e:
                logger.warning("群管撤回失败：%s", e)
        penalty = "警告1次"
        threshold = max(1, int(self._gcfg(gid, "default_warning_count", 3)))
        if self._gcfg(gid, "auto_mute", True) and count >= threshold:
            mins = max(1, min(int(self._gcfg(gid, "violation_mute_minutes", 60)), 43200))
            try:
                await api.mute(gid, uid, mins * 60)
                penalty = f"禁言{mins}分钟"
            except Exception as e:
                logger.warning("群管禁言失败：%s", e)
                penalty = "警告1次（自动禁言失败，请管理员处理）"
        now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        return (f"违规原因：{reason}\n处罚：{penalty}\n"
                f"累计警告次数：{count}次\n违规时间：{now}")

    def _avatar(self, api, uid):
        token = _get_attr(_get_attr(api, "_http", default=None), "_token", default=None)
        appid = _get_attr(token, "app_id", default=None)
        return f"![头像 #30px #30px](https://q.qlogo.cn/qqapp/{appid}/{uid}/640) " if appid else ""

    def _api_of(self, event):
        return _get_attr(_get_attr(event, "bot", default=None), "api", default=None)

    async def _notify(self, event, gid, uid, body):
        head = f'{self._avatar(self._api_of(event), uid)}<qqbot-at-user id="{uid}" />'
        await self._send_md(event, gid, f"{head}\n\n{body}", f"@{self._name(uid)}\n{body}")

    async def _send_warning_change(self, event, gid, admin, target, before, left):
        """left 为 None 表示全部清空。"""
        api = self._api_of(event)
        now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        who, label = ("清空", "清空") if left is None else ("消除", "消除")

        def card(mention):
            remain = "全部清空" if left is None else f"{left}次"
            return [mention(target), f"此前警告：{before}次", f"剩余警告：{remain}",
                    f"{who}人：{mention(admin)}", f"{label}时间：{now}"]

        md = card(lambda u: f'<qqbot-at-user id="{u}" />')
        # 首行带头像，和下面的内容之间空一行
        markdown = self._avatar(api, target) + md[0] + "\n\n" + "\n".join(md[1:])
        await self._send_md(event, gid, markdown, "\n".join(card(lambda u: f"@{self._name(u)}")))

    async def _send_action(self, event, gid, admin, target, line):
        """管理员手动指令的回复卡片。"""
        api = self._api_of(event)
        now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")

        def card(mention):
            return [mention(target), line, f"发起人：{mention(admin)}", f"发起时间：{now}"]

        md = card(lambda u: f'<qqbot-at-user id="{u}" />')
        markdown = self._avatar(api, target) + md[0] + "\n\n" + "\n".join(md[1:])
        await self._send_md(event, gid, markdown, "\n".join(card(lambda u: f"@{self._name(u)}")))

    async def _send_md(self, event, gid, markdown, plain):
        """用 Markdown 发送让 @ 生效；失败则改发纯文字。"""
        api = self._api_of(event)
        mid = _plain(_get_attr(getattr(event, "message_obj", None), "message_id", default=""))

        async def send(**kw):
            try:
                await api.post_group_message(group_openid=gid, msg_id=mid, **kw)
            except Exception:
                await api.post_group_message(group_openid=gid, **kw)

        try:
            try:
                await send(msg_type=2, markdown={"content": markdown})
            except Exception as e:
                logger.warning("群管 Markdown 发送失败，改发纯文字：%s", e)
                await send(msg_type=0, content=plain)
        except Exception as e:
            logger.warning("群管消息发送失败：%s", e)

    @filter.event_message_type(EventMessageType.GROUP_MESSAGE)
    async def on_message(self, event: AstrMessageEvent):
        if not event.get_platform_name().startswith("qq_official"):
            return
        gid, uid, _ = self._event_ids(event)
        if not gid or not uid:
            return
        group = getattr(event.message_obj, "group", None)
        self._seen_group(gid, getattr(group, "group_name", None))
        if not self._gcfg(gid, "enabled", True):
            return
        # 去掉 <@openid> 标记后的正文
        text = re.sub(r"<@!?[^>]*>", " ", self._text(event)).strip()
        cmd = re.sub(r"\s+", "", text).lstrip("/")
        mentions = self._mentions(event)
        target = mentions[0] if mentions else None
        g = self._group(gid)
        api = self._botapi(event)
        bot = _get_attr(event, "bot", default=None)
        if bot:
            self.bot_by_group[gid] = bot
        is_admin = self._is_admin(event)
        self._remember_names(event, uid)

        # 违禁词和消息管控走同一套处罚；群主、管理员、白名单成员豁免
        if not is_admin and uid not in g["whitelist"]:
            reason = None
            if self._gcfg(gid, "profanity_enabled", True):
                words = [str(w).strip() for w in self._gcfg(gid, "banned_words", []) or []]
                if any(w and w.lower() in text.lower() for w in words):
                    reason = "违禁消息"
            if not reason:
                hit = rules.match(self._raw_data(event), lambda k, d=None: self._gcfg(gid, k, d))
                if hit:
                    reason = rules.REASONS[hit]
            earlier = []
            if not reason and self._gcfg(gid, "flood_enabled", False):
                mid = _plain(_get_attr(getattr(event, "message_obj", None), "message_id", default=""))
                now = time.monotonic()
                window = max(1, int(self._gcfg(gid, "flood_minutes", 1))) * 60
                log = [x for x in self.recent.get((gid, uid), []) if now - x[0] < window]
                log.append((now, mid))
                self.recent[(gid, uid)] = log
                if len(log) >= max(2, int(self._gcfg(gid, "flood_count", 10))):
                    reason = "刷屏"
                    earlier = [m for _, m in log[:-1] if m]
                    self.recent.pop((gid, uid))
            if earlier and self._gcfg(gid, "recall_enabled", True):
                for old in earlier:
                    try:
                        await api.recall(gid, old)
                    except Exception as e:
                        logger.warning("群管撤回刷屏消息失败：%s", e)
            if reason:
                await self._notify(event, gid, uid, await self._punish(event, api, gid, uid, g, reason))
                event.stop_event()
                return

        if cmd == "格式" and self._at_bot(event):
            yield self._say(event, HELP_TEXT)
            return

        if cmd == "查询" and self._at_bot(event):
            now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
            await self._notify(event, gid, uid, "\n".join([
                f"警告：{int(g['warnings'].get(uid, 0))}次",
                f"白名单：{'是' if uid in g['whitelist'] else '否'}",
                f"特权：{'是' if uid in g['privileged'] else '否'}",
                f"查询时间：{now}"]))
            event.stop_event()
            return

        if not target:
            return

        if cmd in ("同意", "反对"):
            vote = next((v for v in g["votes"].values() if v["target"] == target and not v["closed"]), None)
            if vote:
                if uid in vote["yes"] or uid in vote["no"]:
                    yield self._say(event, "你已经投过票了。")
                else:
                    vote["yes" if cmd == "同意" else "no"].append(uid)
                    self._save()
                    yield self._say(event, f"投票已记录。赞成 {len(vote['yes'])}，反对 {len(vote['no'])}。")
            return

        if cmd == "投票禁言":
            if not (is_admin or uid in g["privileged"]):
                yield self._say(event, "只有管理员或特权成员可以发起投票禁言。")
                return
            if any(v["target"] == target and not v["closed"] for v in g["votes"].values()):
                yield self._say(event, "该成员已有正在进行的投票。")
                return
            vote_id = f"{target}:{int(time.time())}"
            g["votes"][vote_id] = {"target": target, "yes": [], "no": [], "closed": False,
                                   "minutes": int(self._gcfg(gid, "vote_mute_minutes", 10)),
                                   "umo": event.unified_msg_origin, "by": uid}
            self._save()
            self.vote_tasks[vote_id] = asyncio.create_task(self._vote_finish(gid, vote_id))
            minutes = g["votes"][vote_id]["minutes"]
            seconds = int(self._gcfg(gid, "vote_duration", 120))
            now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")

            def card(who):
                return "\n".join(["已发起投票", f"目标：{who}", f"禁言时长：{minutes}分钟",
                                  f"投票计时：{seconds}秒", "格式：@目标 同意｜@目标 反对",
                                  f"发起时间：{now}"])

            await self._send_md(event, gid, card(f'<qqbot-at-user id="{target}" />'),
                                card(f"@{self._name(target)}"))
            event.stop_event()
            return

        mute = re.fullmatch(r"禁言(?:[（(]?(\d+)[）)]?(?:分钟)?)?", cmd)
        list_cmds = {
            "白名单": ("whitelist", True, "已加入白名单。"),
            "解除白名单": ("whitelist", False, "已解除白名单。"),
            "特权": ("privileged", True, "已授予特权。"),
            "解除特权": ("privileged", False, "已解除特权。"),
        }
        reduce = re.fullmatch(r"消除警告[（(]?(\d+)[）)]?次?", cmd)
        if not (mute or reduce or cmd in list_cmds or cmd in ("解除禁言", "踢了", "踢出", "清空警告")):
            return
        if not is_admin:
            yield self._say(event, "只有群主或管理员可以使用这个指令。")
            return

        if cmd in list_cmds:
            key, add, done = list_cmds[cmd]
            g[key] = [x for x in g[key] if x != target] + ([target] if add else [])
            self._save()
            self._refresh_lists()
            label = "白名单" if key == "whitelist" else "特权"
            await self._send_action(event, gid, uid, target, f"{label}：{'已获取' if add else '已解除'}")
            event.stop_event()
        elif cmd == "清空警告" or reduce:
            before = int(g["warnings"].get(target, 0))
            if reduce and int(reduce.group(1)) < 1:
                yield self._say(event, "消除次数至少为 1。")
                return
            left = max(0, before - int(reduce.group(1))) if reduce else 0
            if left:
                g["warnings"][target] = left
            else:
                g["warnings"].pop(target, None)
            self._save()
            await self._send_warning_change(event, gid, uid, target, before, left if reduce else None)
            event.stop_event()
        else:
            try:
                if mute:
                    mins = max(1, min(int(mute.group(1) or self._gcfg(gid, "default_mute_minutes", 10)), 43200))
                    await api.mute(gid, target, mins * 60)
                    done, card = None, f"禁言：{mins}分钟"
                elif cmd == "解除禁言":
                    await api.unmute(gid, target)
                    done, card = None, "禁言：解除禁言"
                else:
                    await api.kick(gid, target)
                    done = "已提交移除成员请求。"
            except Exception as e:
                done = f"操作失败：{e}"
            if done is None:
                await self._send_action(event, gid, uid, target, card)
                event.stop_event()
            else:
                yield self._say(event, done)

    async def terminate(self):
        self.member_state["handler"] = None
        self.member_state["robot_handler"] = None
        self.member_state["enabled"] = False
        for task in self.vote_tasks.values():
            task.cancel()
        self.vote_tasks.clear()
