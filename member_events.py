"""让 AstrBot 的 QQ 官方 WebSocket 适配器接收群成员进出事件。需在连接建立前安装（重启 AstrBot 生效）。"""
import botpy
from botpy.connection import ConnectionState
from botpy.gateway import BotWebSocket
from botpy import logging

INTENT = 1 << 24
state = {"enabled": False, "handler": None}


def install():
    if getattr(botpy.Client, "_gm_patched", False):
        # 插件重载：复用第一次安装的补丁与状态
        return botpy.Client._gm_state
    original_login = botpy.Client._bot_login

    async def _bot_login(self, token):
        if state["enabled"] and not state.get("rejected"):
            self.intents |= INTENT
        return await original_login(self, token)

    def parser(event_name):
        def parse(self, payload):
            self._dispatch(event_name, {"event_id": payload.get("id"), **(payload.get("d") or {})})
        return parse

    def listener(joined):
        async def on_event(self, data):
            if state["handler"]:
                await state["handler"](self, data, joined)
        return on_event

    for name, joined in (("group_member_add", True), ("group_member_remove", False)):
        setattr(ConnectionState, f"parse_{name}", parser(name))
        setattr(botpy.Client, f"on_{name}", listener(joined))
    def robot_listener(joined):
        async def on_event(self, data):
            if state.get("robot_handler"):
                await state["robot_handler"](data, joined)
        return on_event

    # qq-botpy 自带这两个事件的解析，只需挂监听
    botpy.Client.on_group_add_robot = robot_listener(True)
    botpy.Client.on_group_del_robot = robot_listener(False)
    original_closed = BotWebSocket.on_closed

    async def on_closed(self, code, msg):
        # 4013/4014：没有该事件权限。去掉订阅后重连，保证机器人不掉线
        if code in (4013, 4014) and self._session["intent"] & INTENT:
            state["rejected"] = True
            self._session["intent"] &= ~INTENT
            logging.get_logger().warning("群管：机器人没有进群/退群事件权限，已取消订阅，其他功能不受影响")
        return await original_closed(self, code, msg)

    BotWebSocket.on_closed = on_closed
    botpy.Client._bot_login = _bot_login
    botpy.Client._gm_patched = True
    botpy.Client._gm_state = state
    return state
