"""Metadata of other exports: Slack, Telegram, Discord, Mattermost bulk, Jira/YouTrack JSON and XML,
Redmine, Confluence XML/JSON, Trello board JSON, Close, Intercom, Figma JSON and e-mail.

Formats are recognized by the structure of their records, never by file or company names.
JSON is streamed with ijson: record collections (messages, issues, cards, ...) are walked
item by item, only single records are built in memory. JSON Lines are parsed line by line.
XML exports (Jira entity-engine, Confluence hibernate-generic) are streamed with expat and
only the selected top-level records are built.
"""

from __future__ import annotations

import io
import re
from html.parser import HTMLParser
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from xml.etree.ElementTree import TreeBuilder
from xml.parsers import expat

from ..core import Source
from .facts import Facts

# Entities each record family measures. A recognized record marks all of them as measured
# (count 0), so the table shows 0 instead of "not measured" when, for example, no replies exist.
# Channel and thread are measured only where the channel is known (or IDs are global).
_CHAT = ("message", "reply", "message_author", "message_file")
_TASK = ("project", "task", "task_comment", "task_assignee", "task_author", "task_attachment")
_WIKI = ("document", "doc_comment", "doc_author", "doc_attachment")

_BOM = b"\xef\xbb\xbf"
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_MAX_DEPTH = 64
# Memory budget of one streamed object (its fields outside record collections), estimated as
# a fixed cost per JSON value plus string lengths. Larger objects are skipped, not built.
_MAX_RECORD_BYTES = 16 << 20
_EVENT_COST = 64
_SKIP = object()
_MAX_LINE = 64 << 20  # one JSON Lines row
_MAX_DEFERRED = 65536  # Telegram messages waiting for a chat ID declared after them
# Slack daily file: <channel>/<YYYY-MM-DD>.json. The channel is the parent folder name.
_DAILY = re.compile(r"(?:^|/)([^/]+)/\d{4}-\d{2}-\d{2}\.json$", re.I)

# Keys whose array values are record collections: streamed item by item.
_COLLECTIONS = frozenset((
    "messages", "posts", "chats", "left_chats", "list", "issues", "rows", "results", "result",
    "data", "items", "records", "cards", "lists", "actions", "conversations",
))
# Keys whose object values are envelopes around collections: streamed as well.
_WRAPPERS = frozenset(("chats", "left_chats", "result", "results", "issue"))
_TRELLO = frozenset(("cards", "lists", "actions"))

# Slack subtypes that are channel service events, not messages.
_SLACK_SERVICE = frozenset((
    "channel_join", "channel_leave", "channel_topic", "channel_purpose", "channel_name",
    "channel_archive", "channel_unarchive", "group_join", "group_leave", "group_topic",
    "group_purpose", "group_name", "group_archive", "group_unarchive", "pinned_item",
    "unpinned_item", "bot_add", "bot_remove",
))
# Discord system messages: DiscordChatExporter kinds and API message types.
_DISCORD_SYSTEM = frozenset((
    "RecipientAdd", "RecipientRemove", "Call", "ChannelNameChange", "ChannelIconChange",
    "ChannelPinnedMessage", "GuildMemberJoin", "ThreadCreated",
))
_DISCORD_USER_TYPES = frozenset((0, 19, 20, 23))
_TRELLO_CREATE = frozenset(("createCard", "copyCard", "convertToCardFromCheckItem", "emailCard"))
_MAIL_KEYS = frozenset((
    "mailbox", "email_datetime", "direction", "sender", "recipient", "cc", "subject",
    "body_main", "body_quoted", "has_attachments",
))
_SLACK_TS = re.compile(r"\d{9,10}\.\d{6}")
_MM_ID = re.compile(r"[a-z0-9]{26}")
_SNOWFLAKE = re.compile(r"\d{15,20}")
_CLOSE_ACTIVITIES = frozenset((
    "Call", "Email", "EmailThread", "Meeting", "Note", "SMS", "WhatsAppMessage", "LeadStatusChange",
    "OpportunityStatusChange", "TaskCompleted", "Created", "CustomActivity", "FormSubmission",
))
_MESSAGE_ID = re.compile(r"<([^<>\s\x00-\x1f]{1,998})>")


# --- small helpers -------------------------------------------------------------------------

def _get(row, *keys):
    if isinstance(row, dict):
        for key in keys:
            value = row.get(key)
            if value is not None and value != "":
                return value
    return None


def _id(value):
    """ID of a record or reference: a scalar, or the first ID-like key of an object."""
    if isinstance(value, dict):
        value = _get(value, "id", "accountId", "key", "idReadable", "login")
    if type(value) in (str, int):
        return str(value).strip() or None
    return None


def _person(value):
    """Person ID: a scalar or a user object from any of the supported trackers and chats."""
    if isinstance(value, dict):
        value = _get(value, "id", "accountId", "key", "login", "username", "name", "emailAddress", "email")
    if type(value) in (str, int):
        return str(value).strip() or None
    return None


def _rows(items):
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                yield item


def _length(items) -> int:
    return len(items) if isinstance(items, list) else 0


def _cost(value) -> int:
    return _EVENT_COST + (len(value) if isinstance(value, str) else 0)


def _snowflake(value) -> bool:
    return (type(value) is int and value > 10 ** 14) or (isinstance(value, str) and bool(_SNOWFLAKE.fullmatch(value)))


def _measure(facts: Facts, platform: str, entities) -> None:
    counts = facts.counts
    for entity in entities:
        if (platform, entity) not in counts:
            facts.count(platform, entity, 0)


def _attachments(f: Facts, platform: str, entity: str, items, owner) -> None:
    """Attachment records by ID; without an ID, by position within their owning record."""
    if not isinstance(items, list):
        return
    for index, item in enumerate(items):
        ident = _id(item) if isinstance(item, dict) else None
        if ident is not None:
            f.unique(platform, entity, ident)
        elif owner is not None:
            f.unique(platform, entity, f"{owner}#{index}")
        else:
            f.count(platform, entity)


class _Env:
    """An object being streamed: fields seen so far and records waiting for its late fields."""

    __slots__ = ("row", "late", "discord", "trello")

    def __init__(self, row: dict):
        self.row = row
        self.late: list | None = None  # Telegram (message, parent) pairs before the chat ID
        self.discord = False  # Discord messages that take the channel from this envelope
        self.trello = False  # Trello cards without idBoard


class _Ctx:
    def __init__(self, facts: Facts, daily: str | None = None, file: str | None = None):
        self.facts = facts
        self.daily = daily
        # One chat or board per file when the export omits its ID (a bare message list, a board
        # without "id"): the file path then scopes message IDs and names the board.
        self.file = file
        # Folder of the file: per-channel exports keep messages.jsonl and replies.jsonl of one
        # Slack channel in a folder named after it, without a channel field in the records.
        self.folder = file.replace("\\", "/").rsplit("/", 1)[0] if file and "/" in file else None
        self.recognized = False


# --- chats ---------------------------------------------------------------------------------

def _unaddressed(f: Facts, platform: str, parent, files: int) -> None:
    f.count(platform, "message")
    if parent is not None:
        f.count(platform, "reply")
    f.count(platform, "message_file", files)


def _address(f: Facts, platform: str, channel, message, parent, files: int, scoped: bool) -> None:
    """Record a message by its key; a repeated message (also its replies and files) counts once.

    Here the message is addressable: its channel is known, or its IDs are global (scoped=False).
    """
    _measure(f, platform, ("thread",))
    if channel is not None:
        _measure(f, platform, ("channel",))
        f.unique(platform, "channel", channel)
    if message is None:
        _unaddressed(f, platform, parent, files)
        if parent is not None and (channel is not None or not scoped):
            f.unique(platform, "thread", f"{channel}/{parent}" if scoped else parent)
        return
    key = f"{channel}/{message}" if scoped else message
    f.unique(platform, "message", key)
    for index in range(files):
        f.unique(platform, "message_file", f"{key}#{index}")
    if parent is not None:
        f.unique(platform, "reply", key)
        f.unique(platform, "thread", f"{channel}/{parent}" if scoped else parent)


def _chat(ctx: _Ctx, platform, message, channel, author, timestamp, files, parent, env=None) -> None:
    """One message. Slack timestamps and Telegram IDs are unique only within their channel."""
    f = ctx.facts
    _measure(f, platform, _CHAT)
    f.unique(platform, "message_author", _person(author))
    f.created(timestamp)
    if parent == message:
        parent = None
    scoped = platform in ("slack", "telegram")
    if scoped and channel is None:
        if env is not None and env.late is not None and len(env.late) < _MAX_DEFERRED:
            env.late.append((message, parent, files))
            return
        _unaddressed(f, platform, parent, files)  # without its channel the ID is not addressable
        return
    _address(f, platform, channel, message, parent, files, scoped)


def _slack(ctx: _Ctx, r: dict, env) -> bool:
    if r.get("type") != "message" or not (isinstance(r.get("ts"), str) and _SLACK_TS.fullmatch(r["ts"])):
        return False
    if r.get("subtype") in _SLACK_SERVICE:
        _measure(ctx.facts, "slack", _CHAT)
        return True
    channel = _id(_get(r, "channel", "channel_id")) or ctx.daily or ctx.folder
    files = _length(r.get("files")) or (1 if isinstance(r.get("file"), dict) else 0)
    _chat(ctx, "slack", _id(r["ts"]), channel, r.get("user"), r["ts"], files, _id(r.get("thread_ts")))
    return True


def _telegram(ctx: _Ctx, r: dict, env) -> bool:
    if not (("date_unixtime" in r or ("date" in r and ("from_id" in r or "actor_id" in r)))
            and r.get("type") in ("message", "service")):
        return False
    if r["type"] == "service":  # joins, pins, calls and other service events are not messages
        _measure(ctx.facts, "telegram", _CHAT)
        return True
    envelope = env.row if env is not None else {}
    channel = _id(r.get("chat_id")) or _id(envelope.get("id")) or (ctx.file if env is None else None)
    files = {v for v in (r.get("file"), r.get("photo")) if isinstance(v, str) and v.strip()}
    _chat(ctx, "telegram", _id(r.get("id")), channel, r.get("from_id"), _get(r, "date_unixtime", "date"),
          len(files), _id(r.get("reply_to_message_id")), env)
    return True


def _discord(ctx: _Ctx, r: dict, env, key) -> bool:
    # Snowflake IDs and an author object with a name: DiscordChatExporter and API messages.
    author = r.get("author")
    if not (_snowflake(r.get("id")) and isinstance(author, dict) and _snowflake(author.get("id"))
            and any(k in author for k in ("name", "username"))):
        return False
    envelope = env.row if env is not None else {}
    timestamped = "timestamp" in r and (
        "channel_id" in r or ("content" in r and ("channel" in envelope or key == "messages")))
    dated = "created_at" in r and "content" in r and "attachments" in r and ("embeds" in r or "reply_to" in r)
    if not (timestamped or dated):
        return False
    kind = r.get("type")
    if kind in _DISCORD_SYSTEM or (type(kind) is int and kind not in _DISCORD_USER_TYPES):
        _measure(ctx.facts, "discord", _CHAT)
        return True
    parent = _get(_get(r, "message_reference", "reference"), "message_id", "messageId")
    if parent is None:
        parent = r.get("reply_to")
    channel = _id(r.get("channel_id"))
    if channel is None:
        channel = _id(envelope.get("channel"))
        if channel is None and env is not None:
            env.discord = True  # DiscordChatExporter may write the channel after the messages
        elif channel is None and ctx.file and "/threads/" not in ctx.file.replace("\\", "/"):
            channel = ctx.file  # one file per channel; thread files are not channels
    _chat(ctx, "discord", _id(r["id"]), channel, r["author"], _get(r, "timestamp", "created_at"),
          _length(r.get("attachments")), _id(parent))
    return True


def _mattermost(ctx: _Ctx, r: dict) -> bool:
    # Post records (database or API dumps): 26-character IDs and post-only fields, so that an
    # ordinary log line with id/message/user_id/channel_id is not taken for a post.
    if not ("message" in r and isinstance(r.get("id"), str) and _MM_ID.fullmatch(r["id"])
            and any(k in r for k in ("userid", "user_id", "userId"))
            and any(k in r for k in ("channelid", "channel_id", "channelId"))
            and any(k in r for k in ("rootid", "root_id", "rootId", "props", "type", "updateat", "update_at",
                                     "updateAt"))):
        return False
    if isinstance(r.get("type"), str) and r["type"].startswith("system_"):
        _measure(ctx.facts, "mattermost", _CHAT)
        return True
    _chat(ctx, "mattermost", _id(r["id"]), _id(_get(r, "channelid", "channel_id", "channelId")),
          _get(r, "userid", "user_id", "userId"), _get(r, "createat", "create_at", "createAt"),
          _length(_get(r, "fileids", "file_ids", "fileIds", "files")), _id(_get(r, "rootid", "root_id", "rootId")))
    return True


def _mattermost_bulk(ctx: _Ctx, r: dict) -> bool:
    """mmctl bulk export line: {"type": "post"|"direct_post", "post": {...}} with nested replies.

    Bulk posts carry no IDs; a post is identified by channel, author and creation time,
    the same fields Mattermost uses to match posts on import.
    """
    kind = r.get("type")
    post = r.get(kind) if kind in ("post", "direct_post") else None
    if not isinstance(post, dict) or "message" not in post or "user" not in post:
        return False
    if kind == "post":
        channel = f"{post.get('team') or ''}/{post.get('channel') or ''}"
    else:
        members = post.get("channel_members")
        names = sorted(str(m) for m in members if type(m) in (str, int)) if isinstance(members, list) else []
        channel = "dm:" + ",".join(names)

    def key(item):
        user, created = _person(item.get("user")), item.get("create_at")
        return f"{channel}/{user}/{created}" if user is not None and type(created) in (int, str) else None

    root = key(post)
    _chat(ctx, "mattermost", root, channel, post.get("user"), post.get("create_at"),
          _length(post.get("attachments")), None)
    for reply in _rows(post.get("replies")):
        _chat(ctx, "mattermost", key(reply), channel, reply.get("user"), reply.get("create_at"),
              _length(reply.get("attachments")), root)
    return True


# --- task trackers -------------------------------------------------------------------------

def _comment(f: Facts, platform: str, comment: dict, author_key=("author",)) -> None:
    f.record(platform, "task_comment", _id(comment.get("id")))
    f.unique(platform, "task_author", _person(_get(comment, *author_key)))
    f.created(_get(comment, "created", "created_on", "createdAt"))


def _assignees(f: Facts, platform: str, value) -> None:
    for person in value if isinstance(value, list) else [value]:
        person = _person(person)
        f.unique(platform, "task_assignee", person)
        f.unique(platform, "task_author", person)


def _jira(ctx: _Ctx, row: dict) -> None:
    f, fields = ctx.facts, row["fields"]
    _measure(f, "jira", _TASK)
    f.record("jira", "task", _id(row))
    f.unique("jira", "project", _id(fields.get("project")))
    for role in ("reporter", "creator"):
        f.unique("jira", "task_author", _person(fields.get(role)))
    _assignees(f, "jira", fields.get("assignee"))
    f.created(fields.get("created"))
    _attachments(f, "jira", "task_attachment", fields.get("attachment"), _id(row))
    comments = _get(fields, "comment", "comments")
    if isinstance(comments, dict):
        comments = comments.get("comments")
    for comment in _rows(comments):
        _comment(f, "jira", comment)


def _youtrack(ctx: _Ctx, row: dict) -> None:
    f = ctx.facts
    _measure(f, "youtrack", _TASK)
    f.record("youtrack", "task", _id(_get(row, "id", "idReadable")))
    f.unique("youtrack", "project", _id(row.get("project")))
    f.unique("youtrack", "task_author", _person(row.get("reporter")))
    _assignees(f, "youtrack", row.get("assignee"))
    for field in _rows(row.get("customFields")):
        if field.get("name") in ("Assignee", "Assignees"):
            _assignees(f, "youtrack", field.get("value"))
    f.created(row.get("created"))
    _attachments(f, "youtrack", "task_attachment", row.get("attachments"), _id(_get(row, "id", "idReadable")))
    for comment in _rows(row.get("comments")):
        _comment(f, "youtrack", comment)


_REDMINE = frozenset(("id", "project", "status", "tracker", "subject", "created_on", "updated_on", "author"))


def _redmine(ctx: _Ctx, row: dict) -> bool:
    if not (isinstance(row.get("journals"), list) and _REDMINE.issubset(row)):
        return False
    f = ctx.facts
    _measure(f, "redmine", _TASK)
    f.record("redmine", "task", _id(row["id"]))
    f.unique("redmine", "project", _id(row["project"]))
    f.unique("redmine", "task_author", _person(row["author"]))
    _assignees(f, "redmine", row.get("assigned_to"))
    f.created(row["created_on"])
    _attachments(f, "redmine", "task_attachment", row.get("attachments"), _id(row["id"]))
    for journal in _rows(row["journals"]):
        notes = journal.get("notes")
        if isinstance(notes, str) and notes.strip():  # journals without notes are field changes
            f.record("redmine", "task_comment", _id(journal.get("id")))
            f.unique("redmine", "task_author", _person(journal.get("user")))
            f.created(journal.get("created_on"))
    return True


def _trello_created(card_id):
    """Trello IDs are MongoDB ObjectIds: the first 8 hex digits are the creation time."""
    if isinstance(card_id, str) and re.fullmatch(r"[0-9a-f]{24}", card_id):
        return int(card_id[:8], 16)
    return None


def _trello(ctx: _Ctx, key: str, item, env: _Env) -> None:
    if not isinstance(item, dict):
        return
    f = ctx.facts
    if key == "cards" and "idList" in item and "id" in item:
        ctx.recognized = True
        _measure(f, "trello", _TASK)
        f.unique("trello", "task", _id(item["id"]))
        board = _id(item.get("idBoard"))
        if board is None:
            env.trello = True
        f.unique("trello", "project", board)
        _assignees(f, "trello", item.get("idMembers") or None)
        attachments = item.get("attachments")
        if isinstance(attachments, list):
            _attachments(f, "trello", "task_attachment", attachments, _id(item["id"]))
        elif type(_get(item.get("badges"), "attachments")) is int:
            f.count("trello", "task_attachment", item["badges"]["attachments"])
        f.created(_trello_created(item["id"]))
    elif key == "actions" and isinstance(item.get("type"), str) and (
            "idMemberCreator" in item or "data" in item):
        kind = item["type"]
        if kind == "commentCard":
            ctx.recognized = True
            _measure(f, "trello", _TASK)
            f.record("trello", "task_comment", _id(item.get("id")))
            f.unique("trello", "task_author", _id(item.get("idMemberCreator")))
            f.created(item.get("date"))
        elif kind in _TRELLO_CREATE:
            ctx.recognized = True
            _measure(f, "trello", _TASK)
            f.unique("trello", "task_author", _id(item.get("idMemberCreator")))


# --- wikis, design, CRM, support, mailbox JSON ---------------------------------------------

_CONFLUENCE_PAGE = frozenset(("id", "spaceId", "authorId", "createdAt", "title", "version", "_links"))
_CONFLUENCE_PARENTS = ("pageId", "blogPostId", "attachmentId", "customContentId", "parentCommentId")


def _confluence_json(ctx: _Ctx, row: dict) -> bool:
    f = ctx.facts
    if _CONFLUENCE_PAGE.issubset(row):
        _measure(f, "confluence", ("document", "doc_author"))
        f.unique("confluence", "document", _id(row["id"]))
        f.unique("confluence", "doc_author", _person(row["authorId"]))
        f.unique("confluence", "doc_author", _person(_get(row["version"], "authorId")))
        f.created(row["createdAt"])
        return True
    if {"id", "version", "body", "_links"}.issubset(row) and any(k in row for k in _CONFLUENCE_PARENTS):
        _measure(f, "confluence", ("doc_comment", "doc_author"))
        f.unique("confluence", "doc_comment", _id(row["id"]))
        version = row["version"]
        f.unique("confluence", "doc_author", _person(_get(version, "authorId")))
        f.created(_get(version, "createdAt"))
        return True
    return False


def _figma_comment_shape(row) -> bool:
    return (isinstance(row, dict) and {"id", "message", "user", "created_at"}.issubset(row)
            and any(k in row for k in ("file_key", "client_meta", "order_id")))


def _figma_comment(f: Facts, comment: dict) -> None:
    f.record("figma", "doc_comment", _id(comment.get("id")))
    f.unique("figma", "doc_author", _person(_get(comment, "user", "author")))
    f.created(_get(comment, "created_at", "createdAt"))


def _figma(ctx: _Ctx, row: dict) -> bool:
    f = ctx.facts
    node = row.get("node")
    if ("schema" in row and isinstance(row.get("comments"), list) and isinstance(node, dict)
            and {"id", "name", "type", "children"}.issubset(node)):
        _measure(f, "figma", ("document", "doc_comment", "doc_author"))
        f.record("figma", "document", _id(_get(row, "file_key", "fileKey", "key")) or _id(node["id"]))
        f.created(None)  # a design file reports no creation time
        for comment in _rows(row["comments"]):
            _figma_comment(f, comment)
        return True
    comments = row.get("comments")
    if isinstance(comments, list) and comments and all(_figma_comment_shape(c) for c in comments):
        _measure(f, "figma", ("doc_comment", "doc_author"))
        for comment in comments:
            _figma_comment(f, comment)
        return True
    if _figma_comment_shape(row):
        _measure(f, "figma", ("doc_comment", "doc_author"))
        _figma_comment(f, row)
        return True
    return False


def _mail_json(ctx: _Ctx, row: dict) -> bool:
    if not _MAIL_KEYS.issubset(row):
        return False
    f = ctx.facts
    f.count("email", "email", 0)
    f.record("email", "email", _id(_get(row, "message_id", "messageId")))
    if isinstance(row.get("attachments"), list):
        _attachments(f, "email", "email_attachment", row["attachments"], None)
    f.created(row["email_datetime"])
    return True


def _close(ctx: _Ctx, r: dict) -> bool:
    # Close object IDs carry their type as a prefix: lead_, cont_, acti_.
    ident = r.get("id")
    if not isinstance(ident, str) or "date_created" not in r:
        return False
    f = ctx.facts
    if ident.startswith("lead_") and isinstance(r.get("contacts"), list):
        _measure(f, "close", ("lead", "contact"))
        f.unique("close", "lead", _id(r["id"]))
        for contact in _rows(r["contacts"]):
            f.unique("close", "contact", _id(contact.get("id")))
        f.created(r["date_created"])
    elif isinstance(r.get("lead_id"), str) and r["lead_id"].startswith("lead_"):
        if ident.startswith("cont_"):  # a contact exported on its own
            _measure(f, "close", ("contact",))
            f.unique("close", "contact", ident)
            return True
        if not (ident.startswith("acti_") or r.get("_type") in _CLOSE_ACTIVITIES):
            return False
        _measure(f, "close", ("crm_activity",))
        f.record("close", "crm_activity", _id(r["id"]))
        f.created(r["date_created"])
    else:
        return False
    return True


def _intercom(ctx: _Ctx, row: dict) -> bool:
    if not isinstance(row.get("conversation_parts"), dict) or not isinstance(row.get("source"), dict):
        return False
    f = ctx.facts
    _measure(f, "intercom", ("conversation",))
    f.record("intercom", "conversation", _id(row.get("id")))
    f.created(row.get("created_at"))
    return True


def _issue(ctx: _Ctx, r: dict) -> bool:
    payload = r.get("payload")
    if isinstance(payload, dict) and isinstance(payload.get("issue"), dict) and (
            "entity" in r or "idReadable" in payload["issue"]):
        fields = dict(payload["issue"])
        for key in ("comments", "attachments"):
            if key in payload:
                fields[key] = payload[key]
        _youtrack(ctx, fields)
    elif isinstance(r.get("fields"), dict) and ("key" in r or "id" in r) and (
            "key" in r or any(k in r["fields"] for k in ("issuetype", "project", "summary"))):
        _jira(ctx, r)
    elif "idReadable" in r and any(k in r for k in ("summary", "project", "comments", "customFields")):
        _youtrack(ctx, r)
    else:
        return False
    return True


def _leaf(ctx: _Ctx, row: dict, env: _Env | None, key: str | None) -> bool:
    """Recognize one record; the first matching format wins."""
    if (_redmine(ctx, row) or _confluence_json(ctx, row) or _mail_json(ctx, row) or _figma(ctx, row)
            or _intercom(ctx, row) or _slack(ctx, row, env) or _telegram(ctx, row, env)
            or _discord(ctx, row, env, key) or _mattermost(ctx, row) or _mattermost_bulk(ctx, row)
            or _close(ctx, row) or _issue(ctx, row)):
        ctx.recognized = True
        return True
    return False


# --- JSON streaming ------------------------------------------------------------------------

class _Walker:
    """Walk ijson basic events: stream collections and envelopes, build single records."""

    def __init__(self, events, ctx: _Ctx):
        self.events = events
        self.next = iter(events).__next__
        self.ctx = ctx

    def run(self) -> None:
        event, value = self.next()
        self.value(event, value, None, None, 0)
        for _ in self.events:  # raises on trailing data
            pass

    def value(self, event, value, env, key, depth) -> None:
        if event == "start_map":
            self.object(env, key, depth)
        elif event == "start_array":
            self.array(key or "", env, depth)

    def build(self, event, value, left: int):
        """Build one value within the remaining byte budget of its object.

        Returns (value, left); value is _SKIP when the budget ran out. The rest of an
        oversized value is walked without keeping it.
        """
        if event == "start_map":
            root = {}
        elif event == "start_array":
            root = []
        else:
            left -= _cost(value)
            return (value if left >= 0 else _SKIP), left
        left -= _EVENT_COST
        stack, name = [root], None
        nxt = self.next
        while stack:
            event, value = nxt()
            if event == "map_key":
                name = value
                left -= _EVENT_COST + len(value)
                continue
            if event in ("end_map", "end_array"):
                stack.pop()
                continue
            left -= _cost(value)
            if left < 0:
                self._skip(len(stack) + (event in ("start_map", "start_array")))
                return _SKIP, left
            if event == "start_map":
                item = {}
            elif event == "start_array":
                item = []
            else:
                item = value
            parent = stack[-1]
            if type(parent) is dict:
                parent[name] = item
            else:
                parent.append(item)
            if event in ("start_map", "start_array"):
                stack.append(item)
        return root, left

    def _skip(self, depth: int) -> None:
        while depth:
            event, _ = self.next()
            if event in ("start_map", "start_array"):
                depth += 1
            elif event in ("end_map", "end_array"):
                depth -= 1

    def object(self, parent: _Env | None, key, depth) -> None:
        """Stream one object: collections and envelopes are walked, other fields are kept
        within a byte budget. An object over the budget (a dump keyed by IDs, a huge record)
        is not a readable record: its remaining fields are skipped and it is not recognized."""
        if depth > _MAX_DEPTH:
            raise ValueError("JSON nesting too deep")
        row: dict = {}
        env = _Env(row)
        left, oversized = _MAX_RECORD_BYTES, False
        while True:
            event, name = self.next()
            if event == "end_map":
                break
            event, value = self.next()
            if name in _COLLECTIONS and event == "start_array":
                if name == "messages" and "id" not in row:
                    env.late = []
                self.array(name, env, depth + 1)
            elif name in _WRAPPERS and event == "start_map":
                self.object(env, name, depth + 1)
            elif oversized:
                if event in ("start_map", "start_array"):
                    self._skip(1)
                elif name == "id":  # an envelope ID still scopes the streamed messages
                    row[name] = value
            else:
                left -= _EVENT_COST + len(name)
                item, left = self.build(event, value, left)
                if item is _SKIP or left < 0:
                    oversized = True
                    # Free what was kept; only the scalar envelope ID matters for streamed collections.
                    ident = row.get("id")
                    row.clear()
                    if type(ident) in (str, int):
                        row["id"] = ident
                else:
                    row[name] = item
        self.close(env, depth)
        if not oversized:
            _leaf(self.ctx, row, parent, key)

    def array(self, key: str, env: _Env | None, depth) -> None:
        if depth > _MAX_DEPTH:
            raise ValueError("JSON nesting too deep")
        while True:
            event, value = self.next()
            if event == "end_array":
                return
            if event == "start_map" and key in _TRELLO and env is not None:
                item, _ = self.build(event, value, _MAX_RECORD_BYTES)
                if item is not _SKIP:
                    _trello(self.ctx, key, item, env)
            elif event == "start_map":
                self.object(env, key, depth + 1)
            elif event == "start_array":
                self.array(key, env, depth + 1)

    def close(self, env: _Env, depth: int = 1) -> None:
        f, row = self.ctx.facts, env.row
        root = self.ctx.file if depth == 0 else None  # the file's own object
        if env.late:
            channel = _id(row.get("id")) or root
            for message, parent, files in env.late:
                if channel is not None:
                    _address(f, "telegram", channel, message, parent, files, True)
                else:  # no chat ID at all: count the message, its ID is not addressable
                    _unaddressed(f, "telegram", parent, files)
        if env.discord and _id(row.get("channel")) is not None:
            _measure(f, "discord", ("channel",))
            f.unique("discord", "channel", _id(row.get("channel")))
        if env.trello:
            f.unique("trello", "project", _id(row.get("id")) or root)


def _events(stream):
    import ijson

    return ijson.basic_parse(stream, use_float=True, buf_size=1 << 16)


def _strip_bom(stream):
    if stream.read(3) != _BOM:
        stream.seek(0)
    return stream


def _parse_json(src: Source, facts: Facts, daily) -> bool:
    import ijson

    ctx = _Ctx(Facts(), daily, src.path)
    try:
        with src.open() as stream:
            _Walker(_events(_strip_bom(stream)), ctx).run()
    except (ijson.JSONError, ValueError, RecursionError, StopIteration) as error:
        # Concatenated objects in a .json file are JSON Lines.
        if "trailing garbage" in str(error) or "Additional data" in str(error):
            return _parse_jsonl(src, facts)
        if ctx.recognized:
            raise ValueError("invalid JSON after recognized records") from None
        return False
    if ctx.recognized:
        facts.merge(ctx.facts)
    return ctx.recognized


def _lines(stream):
    while True:
        line = stream.readline(_MAX_LINE)
        if not line:
            return
        if len(line) == _MAX_LINE and not line.endswith(b"\n"):
            while (rest := stream.readline(_MAX_LINE)) and not rest.endswith(b"\n"):
                pass
            yield None  # oversized row: skipped
            continue
        yield line


def _parse_jsonl(src: Source, facts: Facts) -> bool:
    import ijson

    ctx = _Ctx(Facts(), file=src.path)
    with src.open() as stream:
        for number, line in enumerate(_lines(stream)):
            if line is None:
                continue
            if number == 0:
                line = line.removeprefix(_BOM)
            if not line.strip():
                continue
            try:
                _Walker(_events(io.BytesIO(line)), ctx).run()
            except (ijson.JSONError, ValueError, RecursionError, StopIteration):
                continue  # an invalid row does not stop the file
    if ctx.recognized:
        facts.merge(ctx.facts)
    return ctx.recognized


def handle_json(src: Source, rel: str, facts: Facts) -> bool:
    if src.ext != ".json":
        return False
    head = src.head(4096).removeprefix(_BOM).lstrip()
    if head[:1] not in (b"{", b"["):
        return False
    # The folder is taken from the full display path: with --path on the export root the
    # channel folder is the source itself and is not part of rel.
    match = _DAILY.search(src.path.replace("\\", "/").replace("!/", "/"))
    return _parse_json(src, facts, match[1] if match else None)


def handle_jsonl(src: Source, rel: str, facts: Facts) -> bool:
    if src.ext not in (".jsonl", ".ndjson"):
        return False
    return _parse_jsonl(src, facts)


# --- XML: Jira entity-engine and Confluence hibernate-generic ------------------------------

_JIRA_XML = frozenset(("Issue", "Action", "FileAttachment"))
_CONFLUENCE_XML = frozenset(("Page", "BlogPost", "Comment", "Attachment"))
_XML_ROOTS = (b"<entity-engine-xml", b"<hibernate-generic")


class _Stop(Exception):
    pass


def _jira_xml(f: Facts, el) -> bool:
    fields = dict(el.attrib)
    for child in el:
        fields.setdefault(child.tag, child.text or "")
    if el.tag == "Issue":
        if not fields.get("id"):
            return False
        _measure(f, "jira", _TASK)
        f.unique("jira", "task", fields["id"])
        f.unique("jira", "project", fields.get("project"))
        for role in ("reporter", "creator"):
            f.unique("jira", "task_author", fields.get(role) or None)
        _assignees(f, "jira", fields.get("assignee") or None)
        f.created(fields.get("created"))
    elif el.tag == "Action" and fields.get("issue") and fields.get("type", "comment") == "comment":
        _measure(f, "jira", _TASK)
        _comment(f, "jira", fields)
    elif el.tag == "FileAttachment" and fields.get("issue"):
        _measure(f, "jira", _TASK)
        f.record("jira", "task_attachment", fields.get("id"))
    else:
        return False
    return True


def _confluence_xml(f: Facts, el) -> bool:
    kind = el.get("class", "").rsplit(".", 1)[-1]
    props = {p.get("name"): p for p in el.findall("property")}

    def value(name):
        prop = props.get(name)
        if prop is None:
            return None
        return (prop.findtext("id") if len(prop) else prop.text or "").strip() or None

    oid = (el.findtext("id") or "").strip() or None
    _measure(f, "confluence", _WIKI)
    for role in ("creator", "lastModifier"):
        if kind != "Attachment":
            f.unique("confluence", "doc_author", value(role))
    if value("originalVersion") is not None:
        return True  # a historical version of a page, comment or attachment: authors only
    if kind in ("Page", "BlogPost"):
        f.record("confluence", "document", oid)
        f.created(value("creationDate"))
    elif kind == "Comment":
        f.record("confluence", "doc_comment", oid)
        f.created(value("creationDate"))
    else:
        f.record("confluence", "doc_attachment", oid)
    return True


def _parse_xml(stream, facts: Facts) -> bool:
    parser = expat.ParserCreate()
    parser.buffer_text = True
    state = {"depth": 0, "root": None, "builder": None, "recognized": False}

    def stop(*_):
        raise _Stop

    def start(tag, attrs):
        state["depth"] += 1
        depth = state["depth"]
        if depth == 1:
            if tag not in ("entity-engine-xml", "hibernate-generic"):
                raise _Stop
            state["root"] = tag
        elif depth == 2 and state["builder"] is None and (
                (state["root"] == "entity-engine-xml" and tag in _JIRA_XML)
                or (state["root"] == "hibernate-generic" and tag == "object"
                    and attrs.get("class", "").rsplit(".", 1)[-1] in _CONFLUENCE_XML)):
            state["builder"] = TreeBuilder()
        if state["builder"] is not None:
            state["builder"].start(tag, attrs)

    def text(data):
        if state["builder"] is not None:
            state["builder"].data(data)

    def end(tag):
        builder = state["builder"]
        if builder is not None:
            builder.end(tag)
            if state["depth"] == 2:
                record = builder.close()
                state["builder"] = None
                handler = _jira_xml if state["root"] == "entity-engine-xml" else _confluence_xml
                if handler(facts, record):
                    state["recognized"] = True
        state["depth"] -= 1

    # Exports have no DTD; a declared one means another kind of XML (and could expand entities).
    parser.StartDoctypeDeclHandler = stop
    parser.EntityDeclHandler = stop
    parser.ExternalEntityRefHandler = stop
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    try:
        while chunk := stream.read(1 << 16):
            parser.Parse(chunk, False)
        parser.Parse(b"", True)
    except _Stop:
        return state["recognized"]
    return state["recognized"]


def handle_xml(src: Source, rel: str, facts: Facts) -> bool:
    if src.ext != ".xml":
        return False
    # Jira backups start with a long comment (environment, plugins); the root element follows it.
    head = src.head(4 << 20)
    if not any(root in head for root in _XML_ROOTS):
        return False
    local = Facts()
    try:
        with src.open() as stream:
            recognized = _parse_xml(stream, local)
    except expat.ExpatError:
        if local.platforms:
            raise ValueError("invalid XML after recognized records") from None
        return False
    if recognized:
        facts.merge(local)
    return recognized


# --- e-mail --------------------------------------------------------------------------------

def _email_date(value) -> str | None:
    if not isinstance(value, str) or len(value) > 1024:
        return None
    try:
        when = parsedate_to_datetime(value)
    except (ValueError, TypeError, IndexError, OverflowError):
        return None
    return when.isoformat() if when.tzinfo else None


def _mail_attachments(part) -> int:
    """Non-inline MIME leaves marked attachment or carrying a file name.

    An attached message (message/rfc822) is one leaf: its own attachments are not added.
    """
    if part.get_content_type() == "message/rfc822" or not part.is_multipart():
        disposition = (part.get_content_disposition() or "").lower()
        if disposition == "inline":
            return 0
        return int(disposition == "attachment" or part.get_filename() is not None)
    payload = part.get_payload()
    return sum(_mail_attachments(p) for p in payload) if isinstance(payload, list) else 0


def _record_email(facts: Facts, message_ids: str, date: str | None, attachments: int) -> None:
    """One message: distinct by a single Message-ID, its attachments keyed by that ID."""
    ids = _MESSAGE_ID.findall(message_ids)
    key = ids[0] if len(ids) == 1 else None
    facts.count("email", "email", 0)
    facts.count("email", "email_attachment", 0)
    facts.record("email", "email", key)
    facts.created(date)
    if key is None:
        facts.count("email", "email_attachment", attachments)
    for index in range(attachments if key is not None else 0):
        facts.unique("email", "email_attachment", f"{key}#{index}")


def handle_email(src: Source, rel: str, facts: Facts) -> bool:
    if src.ext not in (".eml", ".emlx"):
        return False
    data = src.read()
    if src.ext == ".emlx":  # Apple Mail: a byte-count line precedes the message
        first, _, rest = data.partition(b"\n")
        if first.strip().isdigit():
            data = rest
    message = BytesParser(policy=policy.compat32).parsebytes(data)
    if not len(message):  # no header block: not a message
        return False
    ids = " ".join(str(v) for v in message.get_all("Message-ID", []))
    _record_email(facts, ids, _email_date(message.get("Date")), _mail_attachments(message))
    return True


def handle_msg(src: Source, rel: str, facts: Facts) -> bool:
    if src.ext != ".msg" or not src.head(8).startswith(_OLE_MAGIC):
        return False
    import extract_msg

    msg = extract_msg.openMsg(src.read())
    try:
        if not hasattr(msg, "attachments"):
            return False
        date = getattr(msg, "date", None)
        if hasattr(date, "tzinfo"):
            date = date.isoformat() if date.tzinfo else None
        else:
            date = _email_date(date)
        attachments = sum(1 for a in msg.attachments if not getattr(a, "hidden", False))
        _record_email(facts, str(getattr(msg, "messageId", None) or ""), date, attachments)
    finally:
        msg.close()
    return True



# --- Telegram Desktop HTML export ---------------------------------------------------------

_TG_PAGE = re.compile(r"(?:^|/)messages\d*\.html?$", re.I)
_TG_DATE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2}):(\d{2})(?: UTC([+-]\d{2}):?(\d{2}))?")
_TG_REPLY = re.compile(r"go_to_message(-?\d+)")


class _TelegramHTML(HTMLParser):
    """Streams one messages*.html page; only message structure is kept, never text."""

    def __init__(self, ctx: _Ctx, channel: str):
        super().__init__(convert_charrefs=True)
        self.ctx, self.channel = ctx, channel
        self.stack: list[set[str]] = []  # classes of open divs
        self.message = None  # current message: dict
        self.depth = 0  # stack depth of the current message div
        self.author = None  # last author, inherited by "joined" messages
        self.name: list[str] | None = None
        self.seen = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and self.message is not None:
            match = _TG_REPLY.search(a.get("href") or "")
            if match and self._inside("reply_to"):
                self.message["parent"] = match.group(1)
            return
        if tag != "div":
            return
        classes = set((a.get("class") or "").split())
        self.stack.append(classes)
        if "message" in classes and "default" in classes:
            self._finish()
            self.seen = True
            ident = (a.get("id") or "").removeprefix("message")
            self.message = {"id": ident or None, "parent": None, "files": 0, "date": None,
                            "author": self.author if "joined" in classes else None}
            self.depth = len(self.stack)
        elif "message" in classes:  # service events are not messages
            self._finish()
        elif self.message is not None:
            if "date" in classes and "details" in classes and self.message["date"] is None:
                self.message["date"] = a.get("title")
            elif "from_name" in classes and not self._inside("forwarded"):
                self.name = []
            elif "media_wrap" in classes:
                self.message["files"] += 1

    def handle_endtag(self, tag):
        if tag != "div" or not self.stack:
            return
        if self.name is not None:
            self.author = " ".join("".join(self.name).split()) or None
            if self.message is not None:
                self.message["author"] = self.author
            self.name = None
        self.stack.pop()
        if self.message is not None and len(self.stack) < self.depth:
            self._finish()

    def handle_data(self, data):
        if self.name is not None and len(self.name) < 64:
            self.name.append(data)

    def _inside(self, name: str) -> bool:
        return any(name in classes for classes in self.stack[self.depth:])

    def _finish(self):
        m, self.message = self.message, None
        if m is None:
            return
        date = None
        match = _TG_DATE.search(m["date"] or "")
        if match:
            d, mo, y, h, mi, se, zh, zm = match.groups()
            date = f"{y}-{mo}-{d}T{h}:{mi}:{se}" + (f"{zh}:{zm}" if zh else "")
        _chat(self.ctx, "telegram", m["id"], self.channel, m["author"], date, m["files"], m["parent"])


def handle_telegram_html(src: Source, rel: str, facts: Facts) -> bool:
    if not _TG_PAGE.search(rel):
        return False
    head = src.head(8192)
    if b"page_wrap" not in head or b"Telegram" not in head and b"history" not in head:
        return False
    path = src.path.replace("\\", "/")
    channel = path.rsplit("/", 1)[0] if "/" in path else ""  # the chat folder of this page
    ctx = _Ctx(facts)
    parser = _TelegramHTML(ctx, channel)
    with src.open() as raw:
        stream = io.TextIOWrapper(raw, encoding="utf-8", errors="replace")
        while chunk := stream.read(1 << 20):
            parser.feed(chunk)
    parser.close()
    parser._finish()
    return parser.seen


# --- LinkedIn data export: messages.csv -------------------------------------------------------

_LINKEDIN = {"CONVERSATION ID", "FROM", "DATE", "CONTENT"}


def handle_linkedin_csv(src: Source, rel: str, facts: Facts) -> bool:
    """LinkedIn "Get a copy of your data": one row per message, conversations by ID, no message IDs."""
    import csv

    if src.ext != ".csv":
        return False
    with src.open() as raw:
        stream = io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="")
        reader = csv.DictReader(stream)
        if not reader.fieldnames or not _LINKEDIN <= {name.strip() for name in reader.fieldnames}:
            return False
        # LinkedIn messages have no replies, threads or file references: those stay "not measured".
        _measure(facts, "linkedin", ("message", "message_author", "channel"))
        for row in reader:
            conversation = (row.get("CONVERSATION ID") or "").strip()
            date = (row.get("DATE") or "").strip()
            author = (row.get("SENDER PROFILE URL") or row.get("FROM") or "").strip()
            if not conversation:
                facts.count("linkedin", "message")
            else:
                facts.unique("linkedin", "channel", conversation)
                facts.unique("linkedin", "message", f"{conversation}/{date}/{author}")
            facts.unique("linkedin", "message_author", author or None)
            facts.created(date.replace(" UTC", "+00:00") if date.endswith(" UTC") else date)
    return True


# --- Notion Markdown export -----------------------------------------------------------------

_NOTION_PAGE = re.compile(r"(?:^|[ _-])([0-9a-f]{32})\.md$")


def handle_notion(src: Source, rel: str, facts: Facts) -> bool:
    """A Notion export page: <title> <32 hex page ID>.md. Pages only; no dates or authors in the files."""
    match = _NOTION_PAGE.search(src.name)
    if not match:
        return False
    _measure(facts, "notion", ("document",))
    facts.unique("notion", "document", match.group(1))
    return True


HANDLERS = [handle_email, handle_msg, handle_json, handle_jsonl, handle_xml, handle_telegram_html, handle_notion,
            handle_linkedin_csv]
