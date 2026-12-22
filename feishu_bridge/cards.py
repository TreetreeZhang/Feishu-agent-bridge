"""Interactive cards (Card JSON 2.0): the bridge's buttons and the `card.action.trigger` callback parser.

Facts this module relies on (verified 2026-12 against lark-cli 1.0.92 and open.feishu.cn docs):
- A card goes out as `im +messages-reply --msg-type interactive --content <card JSON>` and is updated with
  `im messages patch` (PATCH /open-apis/im/v1/messages/:id). Updates need `config.update_multi: true` before
  and after, the bot as sender, a message younger than 14 days, at most 5 updates/s per message and 30 KB.
  No edit-count cap is documented for card updates; the 20-edit cap (230072) belongs to text/post edits
  (PUT /im/v1/messages/:id, 编辑消息), so a status card can stay live for the whole run.
- A button with `behaviors: [{"type": "callback", "value": {...}}]` emits `card.action.trigger`. lark-cli
  flattens it to `operator_id` (clicker's open_id), `message_id` (the card), `chat_id`, `event_id`,
  `token` (delayed update: 30 min, 2 uses), `action_tag` and `action_value` (the value as a JSON string).
  There is no root/thread id, so our values carry the topic root.
- Card Markdown differs from post `md`: `<at id=ou_x></at>` mentions (and notifies), `<person id=...>`
  shows a name without notifying, and Markdown special characters are escaped with HTML entities
  (`&#42;`), not backslashes.
- `lark-cli event consume card.action.trigger` exits 2 with `error.subtype == "failed_precondition"`
  until the callback is enabled in the developer console (回调配置 → card.action.trigger, long connection).
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from feishu_bridge.lark import _FENCE_RE, _fence_states, _with_mention, code_span, neutralize_mentions

CARD_EVENT_TYPE = "card.action.trigger"
PAYLOAD_MARK = "fb"  # value key marking buttons of this bridge; its value is the payload version
PAYLOAD_VERSION = 1
# Button actions -> the text command each stands for; "join" (cards about a group the bot was added to, whose
# chat id rides in the value's topic field) has none.
# "grant" and "refuse" answer a member's request for a writable run (write_request_card); no command stands for them.
ACTIONS = {
    "ok": "/ok",
    "no": "/no",
    "stop": "/stop",
    "retry": "/retry",
    "menu": "/menu",
    "join": "",
    "grant": "",
    "refuse": "",
}
QUEUED_ACTIONS = frozenset({"retry", "grant"})  # runs an agent: same per-topic FIFO as messages
# Buttons of the 🧰 常用功能 card (action "menu"): reference -> the text command they stand for.
MENU_ITEMS = {
    "status": "/status",
    "stop": "/stop",
    "retry": "/retry",
    "projects": "/projects",
    "sessions": "/sessions",
    "cost": "/cost",
}
MENU_USE = "use:"  # reference prefix of the 🔀 buttons: "use:<profile>" stands for `/use <profile>`
MENU_QUEUED = frozenset({"retry", "use"})  # may run an agent: same per-topic FIFO as messages
MENU_MAX_PROFILES = 6
ACTIONS_ELEMENT_ID = "fb_actions"  # element_id of the button row, so an update can drop it
NOTE_ELEMENT_ID = "fb_note"
RESUME_ELEMENT_ID = "fb_resume"  # the 本地继续 line; kept when a click drops the buttons

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_REF_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


# ---------------------------------------------------------------- payloads and parsing


def menu_command(ref: str) -> str:
    """The text command a 常用功能 button stands for, e.g. "/status" or "/use codex"; "" for an unknown one."""
    if ref.startswith(MENU_USE):
        profile = ref[len(MENU_USE) :]
        return f"/use {profile}" if profile else ""
    return MENU_ITEMS.get(ref, "")


def action_value(name: str, root_id: str, ref: str = "") -> dict[str, Any]:
    """Callback value of one of our buttons: action, topic root, optional reference (approval id, run id, menu item)."""
    if name not in ACTIONS:
        raise ValueError(f"unknown card action: {name}")
    value: dict[str, Any] = {PAYLOAD_MARK: PAYLOAD_VERSION, "a": name, "t": root_id}
    if ref:
        value["r"] = ref
    return value


@dataclass(frozen=True)
class CardAction:
    """A click on one of the bridge's buttons. `operator_id` is NOT authorized yet; check it like a sender."""

    name: str  # one of ACTIONS
    chat_id: str
    root_id: str  # topic root from the button value
    ref: str  # approval request id / run reference / menu item; "" when absent
    operator_id: str
    message_id: str  # the card that was clicked
    event_id: str
    token: str = ""  # delayed-update token (30 min, 2 uses); unused while PATCH is enough
    card_content: str = ""  # the clicked card as lark-cli fetched it (JSON text); "" when unavailable

    @property
    def key(self) -> str:
        """Topic session key, same format as the bridge's `chat_id:root_id`."""
        return f"{self.chat_id}:{self.root_id}"

    @property
    def queued(self) -> bool:
        if self.name == "menu":
            return self.ref.split(":", 1)[0] in MENU_QUEUED
        return self.name in QUEUED_ACTIONS

    @property
    def command(self) -> str:
        """The equivalent text command, e.g. "/ok"; for a 常用功能 button the one it stands for."""
        return menu_command(self.ref) if self.name == "menu" else ACTIONS[self.name]


def _json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


def _flatten(event: dict[str, Any]) -> dict[str, Any]:
    """lark-cli's compact fields; also accepts the raw callback envelope (schema 2.0) in case it is passed through."""
    body = event.get("event")
    if not isinstance(body, dict):
        return event
    header = event.get("header") if isinstance(event.get("header"), dict) else {}
    action = body.get("action") if isinstance(body.get("action"), dict) else {}
    context = body.get("context") if isinstance(body.get("context"), dict) else {}
    operator = body.get("operator") if isinstance(body.get("operator"), dict) else {}
    return {
        "type": header.get("event_type"),
        "event_id": header.get("event_id"),
        "operator_id": operator.get("open_id"),
        "message_id": context.get("open_message_id"),
        "chat_id": context.get("open_chat_id"),
        "token": body.get("token"),
        "action_tag": action.get("tag"),
        "action_value": action.get("value"),
        "form_value": action.get("form_value"),
        "card_content": "",
    }


def parse_card_action(event: dict[str, Any]) -> CardAction | None:
    """A CardAction for a click on one of our buttons; None for anything else (other cards, forms, junk)."""
    event = _flatten(event)
    if event.get("type") not in {None, CARD_EVENT_TYPE} or event.get("action_tag") not in {None, "button"}:
        return None
    if event.get("form_value"):
        return None
    value = _json_object(event.get("action_value"))
    if value is None or value.get(PAYLOAD_MARK) != PAYLOAD_VERSION:
        return None
    name, root_id, ref = value.get("a"), value.get("t"), value.get("r", "")
    if name not in ACTIONS or not isinstance(root_id, str) or not _ID_RE.match(root_id):
        return None
    if not isinstance(ref, str) or (ref and not _REF_RE.match(ref)):
        return None
    if name == "menu" and not menu_command(ref):
        return None
    chat_id = str(event.get("chat_id") or "")
    operator_id = str(event.get("operator_id") or "")
    message_id = str(event.get("message_id") or "")
    event_id = str(event.get("event_id") or "")
    if not (chat_id.startswith("oc_") and operator_id.startswith("ou_") and message_id.startswith("om_")):
        return None
    if not all(_ID_RE.match(item) for item in (chat_id, operator_id, message_id)) or not event_id:
        return None
    content = event.get("card_content")
    return CardAction(
        name,
        chat_id,
        root_id,
        ref,
        operator_id,
        message_id,
        event_id,
        str(event.get("token") or ""),
        content if isinstance(content, str) else card_json(content) if isinstance(content, dict) else "",
    )


class CardCallbacks:
    """Whether button clicks reach the bridge; the event consumer updates it, card senders read it.

    Until the `card.action.trigger` consumer is up, the bridge keeps sending text hints instead of buttons.
    """

    def __init__(self) -> None:
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self.detail = "未启动"

    @property
    def available(self) -> bool:
        return self._ready.is_set()

    def mark_ready(self) -> None:
        with self._lock:
            self.detail = ""
            self._ready.set()

    def mark_unavailable(self, detail: str) -> None:
        with self._lock:
            self.detail = detail
            self._ready.clear()


# ---------------------------------------------------------------- card Markdown


def card_mention(open_id: str) -> str:
    """An @mention inside card Markdown (notifies the user)."""
    open_id = re.sub(r"[^A-Za-z0-9_-]", "", open_id or "")
    return f"<at id={open_id}></at>" if open_id else ""


def card_person(open_id: str) -> str:
    """The user's name inside card Markdown, without notifying them."""
    open_id = re.sub(r"[^A-Za-z0-9_-]", "", open_id or "")
    return f"<person id='{open_id}' show_avatar=false style='normal'></person>" if open_id else ""


_CARD_SPECIAL = re.compile(r"[\\`*_~\[\]()<>|#!&-]")


def escape_card_text(text: str) -> str:
    """Plain text that renders literally inside card Markdown (HTML entities, one line)."""
    return _CARD_SPECIAL.sub(lambda match: f"&#{ord(match.group(0))};", " ".join(text.split()))


_BACKSLASH_ESCAPE = re.compile(r"\\([\\`*_~\[\]<>|#])")
_CODE_SPAN = re.compile(r"(`+)(.+?)(?<!`)\1(?!`)")
_ANY_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]*)\)")


def _convert_inline(text: str) -> str:
    text = _BACKSLASH_ESCAPE.sub(lambda match: f"&#{ord(match.group(1))};", text)
    return _ANY_IMAGE.sub(r"[\1](\2)", text)


def card_markdown(text: str) -> str:
    """Bridge Markdown (post `md` flavour) for a card `markdown` element.

    Mentions are neutralized (the text may come from the agent), backslash escapes become HTML entities
    and images become links (an unknown image key would make Feishu reject the whole card). Code spans
    and fenced blocks are left alone.
    """
    lines = neutralize_mentions(text).split("\n")
    states = _fence_states(lines)
    out = []
    for line, fence in zip(lines, states, strict=True):
        if fence is not None or _FENCE_RE.match(line):
            out.append(line)
            continue
        parts, last = [], 0
        for match in _CODE_SPAN.finditer(line):
            parts.append(_convert_inline(line[last : match.start()]))
            parts.append(match.group(0))
            last = match.end()
        parts.append(_convert_inline(line[last:]))
        out.append("".join(parts))
    return "\n".join(out)


# ---------------------------------------------------------------- elements


def _markdown(content: str, *, size: str = "", element_id: str = "") -> dict[str, Any]:
    element: dict[str, Any] = {"tag": "markdown", "content": content}
    if size:
        element["text_size"] = size
    if element_id:
        element["element_id"] = element_id
    return element


def _plain(content: str, *, lines: int = 0) -> dict[str, Any]:
    text: dict[str, Any] = {"tag": "plain_text", "content": content}
    if lines:
        text["lines"] = lines
    return {"tag": "div", "text": text}


def _note(content: str) -> dict[str, Any]:
    """Secondary line in small grey type; `content` is card Markdown (`<font>` cannot wrap `<person>`)."""
    if "<person" not in content:
        content = f"<font color='grey'>{content}</font>"
    return _markdown(content, size="notation", element_id=NOTE_ELEMENT_ID)


def _resume_line(command: str) -> dict[str, Any]:
    """The terminal command that continues this topic's session, in small type at the bottom of a result."""
    return _markdown(
        f"<font color='grey'>本地继续：</font>{code_span(command)}", size="notation", element_id=RESUME_ELEMENT_ID
    )


def button(label: str, value: dict[str, Any], kind: str = "default") -> dict[str, Any]:
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": kind,
        "behaviors": [{"type": "callback", "value": value}],
    }


def button_row(*buttons: dict[str, Any], element_id: str = ACTIONS_ELEMENT_ID, flex_mode: str = "none") -> dict:
    """Buttons side by side; the row has a fixed element_id so a later update can remove it.

    Element ids must be unique within a card, so a card with several rows names each one; `flex_mode="flow"`
    wraps buttons that do not fit (narrow phone screens).
    """
    return {
        "tag": "column_set",
        "element_id": element_id,
        "flex_mode": flex_mode,
        "horizontal_spacing": "8px",
        "columns": [{"tag": "column", "width": "auto", "elements": [item]} for item in buttons],
    }


def card(
    title: str,
    template: str,
    elements: list[dict[str, Any]],
    *,
    subtitle: str = "",
    summary: str = "",
    forward: bool = True,
) -> dict:
    """A shared (update_multi) Card 2.0 message, which can be forwarded unless `forward` is False.

    A forwarded copy shows the card as it was when forwarded; its buttons do not call back
    (`enable_forward_interaction` is left at its default, false). Recipients of a card that may not be forwarded
    see 不支持查看. Feishu fixes this when the message is sent: a later PATCH cannot turn forwarding on (tried
    2026-12), so a card sent while it is still changing (a run's status, a pending approval) stays unforwardable.
    An empty `title` leaves out the header (`template` and `subtitle` then go unused).
    """
    config: dict[str, Any] = {"update_multi": True, "enable_forward": forward, "width_mode": "default"}
    if summary:
        config["summary"] = {"content": " ".join(summary.split())[:100]}
    value: dict[str, Any] = {"schema": "2.0", "config": config}
    if title:
        header: dict[str, Any] = {"title": {"tag": "plain_text", "content": title}, "template": template}
        if subtitle:
            header["subtitle"] = {"tag": "plain_text", "content": " ".join(subtitle.split())}
        value["header"] = header
    value["body"] = {"elements": elements}
    return value


def card_json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------- cards


def approval_card(summary: str, *, root_id: str, request_id: str, requester: str = "", timeout: str = "") -> dict:
    """🔐 request with 允许/拒绝 buttons; the text commands stay available for a reason or when buttons fail."""
    intro = f"{card_mention(requester)} agent 请求执行：" if requester else "agent 请求执行："
    expiry = f"{escape_card_text(timeout)}内未答复自动拒绝。" if timeout else ""
    return card(
        "🔐 需要批准",
        "orange",
        [
            _markdown(intro),
            _plain(summary or "（未知操作）", lines=6),
            button_row(
                button("允许", action_value("ok", root_id, request_id), "primary_filled"),
                button("拒绝", action_value("no", root_id, request_id), "danger"),
            ),
            _note(f"{expiry}也可回复 @我 /ok 或 /no 加原因"),
        ],
        summary=f"🔐 需要批准：{summary}",
        forward=False,  # only the topic can answer it; the decided card (approval_result_card) can be forwarded
    )


def write_request_card(
    request: str, plan: str, *, root_id: str, ref: str, requester: str, owners: Sequence[str]
) -> dict:
    """A member's run asks the owners to go on with write access; `plan` is shown whole, as plain text."""
    who = " ".join(card_mention(owner) for owner in owners)
    return card(
        "🔐 需要批准",
        "orange",
        [
            _markdown(f"{who} {card_person(requester)} 的请求需要你批准：".strip()),
            _plain(request),
            _markdown("**批准后会执行：**"),
            _plain(plan),
            button_row(
                button("允许", action_value("grant", root_id, ref), "primary_filled"),
                button("不允许", action_value("refuse", root_id, ref), "danger"),
            ),
            _note("允许后，agent 会以你的权限执行这一次，能修改项目文件和运行命令。7 天内有效。"),
        ],
        summary=f"🔐 需要批准：{plan}",
        forward=False,
    )


APPROVAL_OUTCOMES = {
    "allowed": ("✅ 已允许", "green"),
    "denied": ("🚫 已拒绝", "red"),
    "expired": ("⌛ 已失效", "grey"),  # timed out, run ended or service stopped
}


def approval_result_card(summary: str, outcome: str, *, operator: str = "", note: str = "") -> dict:
    """The approval card after the decision: no buttons, who decided and why."""
    title, template = APPROVAL_OUTCOMES[outcome]
    elements = [_plain(summary or "（未知操作）", lines=6)]
    details = []
    if operator:
        details.append(f"由 {card_person(operator)} 处理")
    if note.strip():
        details.append(f"原因：{escape_card_text(note)}")
    if details:
        elements.append(_note(" · ".join(details)))
    return card(title, template, elements, summary=f"{title}：{summary}")


STATUS_TEMPLATES = {"": "blue", "done": "green", "failed": "red", "stopped": "grey"}


def status_card(
    title: str,
    subtitle: str,
    body: str,
    *,
    outcome: str = "",
    stop_value: dict[str, Any] | None = None,
    process: str = "",
    process_title: str = "完整过程",
) -> dict:
    """Live status of one run; `body` is card Markdown. A ⏹ button while running when `stop_value` is set.

    A finished run's card keeps its whole `process` (card Markdown) in a folded section.
    """
    elements = [_markdown(body)] if body.strip() else []
    if process.strip():
        elements.append(collapsible_panel(process_title, [_markdown(process)]))
    if stop_value is not None and not outcome:
        elements.append(button_row(button("⏹ 停止", stop_value, "danger")))
        elements.append(_note("也可 @我 /stop"))  # still usable if clicks never arrive
    # Sent while running (a copy would say 运行中 forever), and later PATCHes cannot make it forwardable; the
    # answer that follows is a new card, which can be forwarded.
    template = STATUS_TEMPLATES.get(outcome, "blue")
    return card(title, template, elements, subtitle=subtitle, summary=title, forward=False)


RESULT_TITLES = {"failed": ("❌ 处理失败", "red"), "stopped": ("⏹ 已停止", "grey"), "done": ("✅ 完成", "green")}


def result_card(
    outcome: str,
    text: str,
    *,
    mention_id: str = "",
    retry_value: dict[str, Any] | None = None,
    note: str = "",
    resume: str = "",
) -> dict:
    """A failed/stopped result that @-mentions the requester (notifies) and offers 重试.

    `text` is bridge Markdown (post flavour) and is converted with card_markdown(); `note` is card Markdown;
    `resume` is the terminal command that continues the session.
    """
    title, template = RESULT_TITLES[outcome]
    body = card_markdown(text.strip()) or title
    if mention_id:
        body = _with_mention(card_mention(mention_id), body)
    elements = [_markdown(body)]
    if resume:
        elements.append(_resume_line(resume))
    if retry_value is not None:
        elements.append(button_row(button("🔁 重试", retry_value, "primary_filled")))
        note = note or "也可回复 @我 /retry"
    if note:
        elements.append(_note(note))
    return card(title, template, elements, summary=f"{title}：{' '.join(text.split())}")


PROCESS_ELEMENT_ID = "fb_process"


def collapsible_panel(
    title: str, elements: list[dict[str, Any]], *, element_id: str = PROCESS_ELEMENT_ID, expanded: bool = False
) -> dict:
    """A folded section (Card 2.0 `collapsible_panel`); `title` is plain text, shown with a ▾ on the right."""
    return {
        "tag": "collapsible_panel",
        "element_id": element_id,
        "expanded": expanded,
        "header": {
            "title": {"tag": "plain_text", "content": " ".join(title.split())},
            "vertical_align": "center",
            "icon": {"tag": "standard_icon", "token": "down-small-ccm_outlined", "size": "16px 16px"},
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "border": {"color": "grey", "corner_radius": "5px"},
        "vertical_spacing": "8px",
        "padding": "8px 8px 8px 8px",
        "elements": elements,
    }


def answer_card(
    outcome: str,
    text: str,
    *,
    subtitle: str = "",
    mention_id: str = "",
    process: str = "",
    process_title: str = "完整过程",
    retry_value: dict[str, Any] | None = None,
    empty: str = "",
    resume: str = "",
    header: bool = True,
) -> dict:
    """A run's result: the answer (or failure/stop notice), folded process, 本地继续, 🔁 重试.

    `text` is bridge Markdown (post flavour); `process` is card Markdown, omitted when empty; `resume` is the
    terminal command that continues the session. Without `header` it reads like a reply under the status card,
    which shows the outcome; the notification preview still starts with it.
    """
    title, template = RESULT_TITLES[outcome]
    body = card_markdown(text.strip()) or empty or title
    if mention_id:
        body = _with_mention(card_mention(mention_id), body)
    elements = [_markdown(body)]
    if process.strip():
        elements.append(collapsible_panel(process_title, [_markdown(process)]))
    if resume:
        elements.append(_resume_line(resume))
    if retry_value is not None:
        elements.append(button_row(button("🔁 重试", retry_value, "primary_filled")))
        elements.append(_note("也可回复 @我 /retry"))
    summary = f"{title}：{' '.join(text.split())}"
    return card(title if header else "", template, elements, subtitle=subtitle, summary=summary)


def notice_card(title: str, template: str, note: str) -> dict:
    """A card with just a title and a note; replaces a clicked card whose original content is unknown."""
    return card(title, template, [_note(note)] if note else [], summary=title)


def without_buttons(card_content: Any, note: str = "") -> dict | None:
    """The given card (dict or JSON text, e.g. a callback's `card_content`) minus our button row, plus a note.

    Returns None when it is not a Card 2.0 card built here, so the caller can fall back to a fresh card.
    """
    value = _json_object(card_content)
    if value is None or value.get("schema") != "2.0" or not isinstance(value.get("body"), dict):
        return None
    elements = value["body"].get("elements")
    if not isinstance(elements, list):
        return None
    kept = [
        item
        for item in elements
        if not (isinstance(item, dict) and item.get("element_id") in {ACTIONS_ELEMENT_ID, NOTE_ELEMENT_ID})
    ]
    if note:
        kept.append(_note(note))
    config = value.get("config") if isinstance(value.get("config"), dict) else {}
    return {**value, "config": {**config, "update_multi": True}, "body": {**value["body"], "elements": kept}}


# ---------------------------------------------------------------- groups the bot is added to (auto_bind)

JOIN_ALLOW, JOIN_IGNORE = "allow", "ignore"  # an owner's answer when someone else added the bot to a group
JOIN_SOLO, JOIN_OPEN, JOIN_UNBIND = "solo", "open", "unbind"  # buttons on the card in a group it bound
JOIN_OUTCOMES = {
    "bound": ("✅ 已开通", "green"),
    "ignored": ("已忽略", "grey"),
    "left": ("机器人已被移出群", "grey"),
}


def _group_name(name: str) -> str:
    return f"群「{escape_card_text(name)}」" if name.strip() else "这个群"


def join_request_card(chat_id: str, name: str, operator: str, folder: str, access: str, *, external: bool) -> dict:
    """🔔 sent privately to each owner: someone else added the bot to a group; 开通 binds it, 忽略 keeps it silent."""
    lines = [f"{card_person(operator)} 把我拉进了{_group_name(name)}。"]
    if external:
        lines.append("⚠️ 这是外部群，群里有其他企业的成员。")
    lines.append(f"开通后：工作目录 {code_span(folder)}；{access}")
    return card(
        "🔔 新群等你确认",
        "orange",
        [
            _markdown("\n".join(lines)),
            button_row(
                button("开通", action_value("join", chat_id, JOIN_ALLOW), "primary_filled"),
                button("忽略", action_value("join", chat_id, JOIN_IGNORE)),
            ),
            _note("忽略后群里 @我 不会有回应；之后你在群里 @我 也能开通"),
        ],
        summary=f"新群等你确认：{name}",
        forward=False,  # only an owner can answer it
    )


def join_result_card(name: str, outcome: str, *, folder: str = "", operator: str = "") -> dict:
    """The owner's 🔔 card once the group is bound, ignored, or the bot was removed from it."""
    title, template = JOIN_OUTCOMES[outcome]
    group = _group_name(name)
    if outcome == "bound":
        text = f"{group}已开通，工作目录 {code_span(folder)}。"
    elif outcome == "ignored":
        text = f"{group}里 @我 不会有回应；之后你在群里 @我 可以开通。"
    else:
        text = f"{group}已不需要处理。"
    elements = [_markdown(text)]
    if operator:
        elements.append(_note(f"由 {card_person(operator)} 处理"))
    return card(title, template, elements, summary=f"{title}：{name}")


def group_card(chat_id: str, folder: str, access: str, *, solo: bool) -> dict:
    """👋 in a group the bridge just bound: its folder and who may use it, with buttons for owners."""
    if solo:
        toggle = button("所有成员可用", action_value("join", chat_id, JOIN_OPEN))
    else:
        toggle = button("仅主人可用", action_value("join", chat_id, JOIN_SOLO))
    return card(
        "👋 本群已接入",
        "blue",
        [
            _markdown(f"工作目录：{code_span(folder)}\n{access}"),
            _markdown("新建话题 @我 描述任务即可；@我 /help 查看命令。"),
            button_row(toggle, button("解除绑定", action_value("join", chat_id, JOIN_UNBIND), "danger")),
            _note("按钮只对主人有效"),
        ],
        summary="本群已接入",
        forward=False,  # its buttons change it
    )


def group_unbound_card(folder: str, operator: str) -> dict:
    """The 👋 card after an owner pressed 解除绑定."""
    return card(
        "已解除绑定",
        "grey",
        [
            _markdown(f"本群不再响应 @；工作目录 {code_span(folder)} 保留。主人在群里 @我 可重新开通。"),
            _note(f"由 {card_person(operator)} 处理"),
        ],
        summary="已解除绑定",
    )


MENU_TITLE = "🧰 常用功能"


def menu_card(root_id: str, profiles: list[str], commands: str, *, expanded: bool = False) -> dict:
    """🧰 常用功能: buttons for the topic's common commands, with the full command list in a folded section.

    Every button stands for a text command (menu_command) and is handled like it, with the same checks, in the
    topic `root_id`. `profiles` get a 🔀 button each when there is more than one; names that cannot ride in a
    button value are left out. `commands` is bridge Markdown (post flavour); `expanded` unfolds it (/help).
    """

    def item(label: str, ref: str, kind: str = "default") -> dict[str, Any]:
        return button(label, action_value("menu", root_id, ref), kind)

    elements = [
        button_row(
            item("📊 状态", "status", "primary"),
            item("⏹ 停止", "stop", "danger"),
            item("🔁 重试", "retry"),
            element_id="fb_menu_topic",
            flex_mode="flow",
        )
    ]
    usable = [name for name in profiles if _REF_RE.match(MENU_USE + name)][:MENU_MAX_PROFILES]
    if len(usable) > 1:
        elements.append(_markdown("<font color='grey'>切换 agent（主人）</font>", size="notation"))
        switch = [item(f"🔀 {name}", MENU_USE + name) for name in usable]
        elements.append(button_row(*switch, element_id="fb_menu_use", flex_mode="flow"))
    elements.append(_markdown("<font color='grey'>本机（主人）</font>", size="notation"))
    elements.append(
        button_row(
            item("📁 已接入项目", "projects"),
            item("💻 本地会话", "sessions"),
            item("💰 花费", "cost"),
            element_id="fb_menu_local",
            flex_mode="flow",
        )
    )
    help_body = [_markdown(card_markdown(commands))]
    elements.append(collapsible_panel("全部命令", help_body, element_id="fb_menu_help", expanded=expanded))
    elements.append(_note("按钮作用于本话题，结果回复在下面；也可以 @我 输入命令"))
    return card(MENU_TITLE, "indigo", elements, summary=MENU_TITLE)
