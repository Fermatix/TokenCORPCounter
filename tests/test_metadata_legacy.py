"""Metadata of non-DataExporter exports, end to end through the CLI. All data is synthetic."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from token_counter.cli import main
from token_counter.core import Source
from token_counter.metadata import legacy
from token_counter.metadata.facts import Facts

T1 = 1704110400  # 2024-01-01T12:00:00Z
T2 = 1704196800  # 2024-01-02T12:00:00Z
T3 = 1704283200  # 2024-01-03T12:00:00Z
T4 = 1706788800  # 2024-02-01T12:00:00Z
MM1, MM2, MM3 = ("a" * 25 + "1", "a" * 25 + "2", "a" * 25 + "3")  # Mattermost IDs: 26 characters


def run(files: dict[str, object]) -> dict[str, dict]:
    """Write files below a temporary --path, run the CLI, return metadata rows by source."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "in"
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            elif isinstance(content, str):
                path.write_text(content, encoding="utf-8")
            else:
                path.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
        out = Path(tmp) / "r.json"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            main(["--path", str(root), "--out", str(out), "--no-languages"])
        payload = json.loads(out.read_text(encoding="utf-8"))
    rows = {row["source"].rstrip("/"): row for row in payload["metadata"]["rows"]}
    errors = {source: row["metadata_errors"] for source, row in rows.items() if row["metadata_errors"] != 0}
    if errors:
        raise AssertionError(f"metadata errors: {errors}")
    return rows


def jsonl(*rows) -> str:
    return "\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows) + "\n"


def pick(row: dict, *keys: str) -> dict:
    return {k: row[k] for k in keys}


CHAT = ("platforms", "data_type", "chats", "messages", "threads", "replies", "message_participants",
        "message_attachments")
TASK = ("platforms", "projects", "tasks", "task_comments", "task_assignees", "task_participants",
        "task_attachments")
DOCS = ("platforms", "documents", "doc_comments", "doc_participants", "doc_attachments")
PERIOD = ("start_date", "end_date", "dated_records", "undated_records")


SLACK_ROOT = {"type": "message", "ts": f"{T1}.000100", "user": "U1", "text": "root", "thread_ts": f"{T1}.000100"}
SLACK_REPLY = {"type": "message", "ts": f"{T1 + 60}.000200", "user": "U2", "text": "reply",
               "thread_ts": f"{T1}.000100", "files": [{"id": "F1"}, {"id": "F2"}]}
SLACK = {
    "slack/general/2024-01-01.json": [
        SLACK_ROOT, SLACK_REPLY,
        {"type": "message", "subtype": "channel_join", "ts": f"{T1 + 90}.000000", "user": "U3", "text": "joined"},
    ],
    # The root repeats in the next day file: counted once.
    "slack/general/2024-01-02.json": [{"type": "message", "ts": f"{T2}.000300", "user": "U1", "text": "x"},
                                      SLACK_ROOT],
    # The same timestamp in another channel is another message.
    "slack/random/2024-01-01.json": [dict(SLACK_ROOT, user="U3", thread_ts=None)],
    "slack/channels.json": [{"id": "C1", "name": "general", "created": T1, "members": ["U1"]}],
    "slack/users.json": [{"id": "U1", "name": "user-1"}],
}


def tg_message(mid, ts, user, **extra):
    return {"id": mid, "type": "message", "date": "2024-01-01T15:00:00", "date_unixtime": str(ts),
            "from": "User", "from_id": user, "text": "x", **extra}


TELEGRAM = {
    "about": "Synthetic export",
    "personal_information": {"user_id": 1, "first_name": "user-1"},
    "contacts": {"about": "", "list": [{"first_name": "user-2", "date": "2024-01-01T00:00:00"}]},
    "chats": {"about": "", "list": [
        {"name": "Group", "type": "private_group", "id": 100, "messages": [
            tg_message(1, T1, "user1", text=["Hi ", {"type": "bold", "text": "there"}]),
            tg_message(2, T1 + 60, "user2", reply_to_message_id=1, photo="photos/p.jpg"),
            {"id": 3, "type": "service", "date": "2024-01-01T15:01:00", "date_unixtime": str(T1 + 70),
             "actor": "User", "actor_id": "user3", "action": "invite_members", "text": ""},
        ]},
        {"name": "Other", "type": "personal_chat", "id": 200, "messages": [
            tg_message(1, T4, "user1", file="(File not included. Change data exporting settings to download.)"),
        ]},
        {"name": "Service only", "type": "personal_chat", "id": 300, "messages": [
            {"id": 1, "type": "service", "date": "2024-01-01T15:00:00", "date_unixtime": str(T1),
             "actor_id": "user4", "action": "phone_call", "text": ""},
        ]},
    ]},
    "left_chats": {"about": "", "list": []},
}


class LegacyChats(unittest.TestCase):
    def test_slack_daily_files(self):
        row = run(SLACK)["slack"]
        self.assertEqual(pick(row, *CHAT), {
            "platforms": "slack", "data_type": "Messenger", "chats": 2, "messages": 4, "threads": 1,
            "replies": 1, "message_participants": 3, "message_attachments": 2})
        # Every recognized message (the repeated root too) carries a creation date; the join does not.
        self.assertEqual(pick(row, *PERIOD), {"start_date": "2024-01-01", "end_date": "2024-01-02",
                                              "dated_records": 5, "undated_records": 0})

    def test_telegram_result_json(self):
        row = run({"telegram/result.json": TELEGRAM})["telegram"]
        self.assertEqual(pick(row, *CHAT), {
            "platforms": "telegram", "data_type": "Messenger", "chats": 2, "messages": 3, "threads": 1,
            "replies": 1, "message_participants": 2, "message_attachments": 2})
        self.assertEqual(pick(row, *PERIOD), {"start_date": "2024-01-01", "end_date": "2024-02-01",
                                              "dated_records": 3, "undated_records": 0})

    def test_slack_channel_folders_with_jsonl(self):
        def msg(ts, user, thread=None):
            return {"type": "message", "ts": ts, "user": user, "text": "x", **({"thread_ts": thread} if thread else {})}

        rows = run({
            "slack/ws/C1/messages.jsonl": jsonl(msg("1704164645.000100", "U1"), msg("1704164700.000100", "U2")),
            "slack/ws/C1/replies.jsonl": jsonl(msg("1704164800.000100", "U2", "1704164645.000100"),
                                              msg("1704164801.000100", "U3", "1704164645.000100")),
            "slack/ws/C2/messages.jsonl": jsonl(msg("1704164645.000100", "U1")),
        })
        self.assertEqual(pick(rows["slack"], *CHAT), {
            "platforms": "slack", "data_type": "Messenger", "chats": 2, "messages": 5, "threads": 1, "replies": 2,
            "message_participants": 3, "message_attachments": 0})

    def test_linkedin_messages_csv(self):
        header = "CONVERSATION ID,CONVERSATION TITLE,FROM,SENDER PROFILE URL,TO,RECIPIENT PROFILE URLS,DATE,SUBJECT,CONTENT,FOLDER\n"
        rows = [
            "c1,,Ann,https://example.com/in/ann,Bob,https://example.com/in/bob,2024-01-02 10:00:00 UTC,,hi,INBOX",
            "c1,,Bob,https://example.com/in/bob,Ann,https://example.com/in/ann,2024-01-03 10:00:00 UTC,,re,INBOX",
            "c2,,Ann,https://example.com/in/ann,Eve,https://example.com/in/eve,2024-02-01 10:00:00 UTC,,x,INBOX",
        ]
        got = run({"li/messages.csv": header + "\n".join(rows) + "\n",
                   "li/guide_messages.csv": header + rows[0] + "\n",
                   "li/Skills.csv": "Name\nPython\n"})["li"]
        self.assertEqual((got["threads"], got["replies"]), (None, None))
        self.assertEqual(pick(got, "platforms", "data_type", "chats", "messages", "message_participants",
                              "start_date", "end_date"),
                         {"platforms": "linkedin", "data_type": "Messenger", "chats": 2, "messages": 3,
                          "message_participants": 2, "start_date": "2024-01-02", "end_date": "2024-02-01"})

    def test_discord_jsonl_per_channel_files(self):
        def msg(mid, reply=None):
            return {"id": mid, "created_at": "2024-01-02T10:00:00+00:00",
                    "author": {"id": "100000000000000001", "username": "user"}, "content": "x",
                    "attachments": [], "embeds": [], "reply_to": reply}

        rows = run({"dc/srv/channels/0001_general.jsonl": jsonl(msg("200000000000000001"), msg("200000000000000002")),
                    "dc/srv/channels/0002_random.jsonl": jsonl(msg("200000000000000003")),
                    "dc/srv/threads/0001__general__2024.jsonl": jsonl(msg("200000000000000004", "200000000000000001"))})
        self.assertEqual(pick(rows["dc"], "chats", "messages", "replies", "threads"),
                         {"chats": 2, "messages": 4, "replies": 1, "threads": 1})

    def test_telegram_single_chat_with_late_id_and_repeats(self):
        messages = [tg_message(10, T1, "user1", text="  "),
                    tg_message(11, T1 + 5, "user2", reply_to_message_id=10, text=[{"type": "plain", "text": "ok"}]),
                    tg_message(11, T1 + 5, "user2", reply_to_message_id=10)]
        rows = run({
            "late.json": {"name": "Chat", "type": "personal_chat", "messages": messages, "id": 7},
            "early.json": {"name": "Chat", "type": "personal_chat", "id": 7, "messages": messages},
            # Without a chat ID the file is the chat: a chat export holds one chat.
            "unscoped.json": {"messages": messages[:2]},
            "bare.json": messages[:2],
        })
        expected = {"platforms": "telegram", "data_type": "Messenger", "chats": 1, "messages": 2, "threads": 1,
                    "replies": 1, "message_participants": 2, "message_attachments": 0}
        self.assertEqual(pick(rows["late.json"], *CHAT), expected)
        self.assertEqual(pick(rows["early.json"], *CHAT), expected)
        self.assertEqual(pick(rows["unscoped.json"], *CHAT), expected)
        self.assertEqual(pick(rows["bare.json"], *CHAT), expected)

    def test_discord_chat_exporter(self):
        def message(mid, ts, author, kind="Default", **extra):
            return {"id": mid, "type": kind, "timestamp": ts, "content": "text",
                    "author": {"id": author, "name": "user", "isBot": False},
                    "attachments": [], "embeds": [], "reactions": [], **extra}

        messages = [
            message("900000000000000001", "2024-01-01T12:00:00+00:00", "700000000000000001",
                    attachments=[{"id": "f1", "url": "https://cdn.example.com/f1"}]),
            message("900000000000000002", "2024-01-02T12:00:00+00:00", "700000000000000002", "Reply",
                    reference={"messageId": "900000000000000001", "channelId": "c1"}),
            message("900000000000000003", "2024-01-02T12:30:00+00:00", "700000000000000003", "GuildMemberJoin"),
        ]
        late = [dict(m, id=m["id"].replace("9000", "8000")) for m in messages]
        late[1]["reference"] = {"messageId": "800000000000000001"}
        rows = run({
            "discord/general.json": {"guild": {"id": "g1", "name": "Guild"},
                                     "channel": {"id": "c1", "name": "general"},
                                     "messages": messages, "messageCount": 3},
            "discord-late/general.json": {"guild": {"id": "g1"}, "messages": late, "channel": {"id": "c2"}},
        })
        expected = {"platforms": "discord", "data_type": "Messenger", "chats": 1, "messages": 2, "threads": 1,
                    "replies": 1, "message_participants": 2, "message_attachments": 1}
        self.assertEqual(pick(rows["discord"], *CHAT), expected)
        self.assertEqual(pick(rows["discord-late"], *CHAT), expected)
        self.assertEqual(rows["discord"]["end_date"], "2024-01-02")

    def test_mattermost_bulk_and_posts(self):
        post = {"type": "post", "post": {
            "team": "team-1", "channel": "town-square", "user": "user-1", "message": "root",
            "create_at": T1 * 1000, "attachments": [],
            "replies": [
                {"user": "user-2", "message": "r1", "create_at": (T1 + 60) * 1000,
                 "attachments": [{"path": "data/a.txt"}]},
                {"user": "user-3", "message": "r2", "create_at": (T1 + 70) * 1000},
            ]}}
        direct = {"type": "direct_post", "direct_post": {
            "channel_members": ["user-1", "user-2"], "user": "user-2", "message": "dm", "create_at": T4 * 1000}}
        rows = run({
            "mattermost/export.jsonl": jsonl(
                {"type": "version", "version": 1}, {"type": "team", "team": {"name": "team-1"}},
                {"type": "user", "user": {"username": "user-1"}}, post, direct, post, "{not json"),
            "mm-posts.jsonl": jsonl(
                {"id": MM1, "user_id": "u1", "channel_id": "ch1", "create_at": T1 * 1000, "message": "root",
                 "root_id": "", "file_ids": ["f1"]},
                {"id": MM2, "user_id": "u2", "channel_id": "ch1", "create_at": T2 * 1000, "message": "reply",
                 "root_id": MM1},
                {"id": MM3, "user_id": "u3", "channel_id": "ch1", "create_at": T2 * 1000, "message": "joined",
                 "type": "system_join_channel"}),
        })
        self.assertEqual(pick(rows["mattermost"], *CHAT), {
            "platforms": "mattermost", "data_type": "Messenger", "chats": 2, "messages": 4, "threads": 1,
            "replies": 2, "message_participants": 3, "message_attachments": 1})
        self.assertEqual((rows["mattermost"]["start_date"], rows["mattermost"]["end_date"]),
                         ("2024-01-01", "2024-02-01"))
        self.assertEqual(pick(rows["mm-posts.jsonl"], *CHAT), {
            "platforms": "mattermost", "data_type": "Messenger", "chats": 1, "messages": 2, "threads": 1,
            "replies": 1, "message_participants": 2, "message_attachments": 1})

    def test_slack_path_on_export_root(self):
        # --path on the export root: every channel folder is a source, rel has no folder.
        files = {name.split("/", 1)[1]: data for name, data in SLACK.items()}
        files["2024-01-05.json"] = [{"type": "message", "ts": f"{T1}.000100", "user": "U1"},
                                    {"type": "message", "ts": f"{T1 + 1}.000100", "user": "U2",
                                     "thread_ts": f"{T1}.000100"}]
        rows = run(files)
        self.assertEqual(pick(rows["general"], *CHAT), {
            "platforms": "slack", "data_type": "Messenger", "chats": 1, "messages": 3, "threads": 1,
            "replies": 1, "message_participants": 2, "message_attachments": 2})
        self.assertEqual((rows["random"]["chats"], rows["random"]["messages"]), (1, 1))
        # A day file outside any channel folder: messages are counted, channel and thread are unknown.
        self.assertEqual(pick(rows["2024-01-05.json"], "chats", "messages", "threads", "replies"),
                         {"chats": None, "messages": 2, "threads": None, "replies": 1})

    def test_people_are_not_added_across_platforms(self):
        files = {"mixed/" + name.split("/", 1)[1]: data for name, data in SLACK.items()}
        files["mixed/telegram/result.json"] = TELEGRAM
        row = run(files)["mixed"]
        self.assertEqual(row["platforms"], "slack, telegram")
        self.assertEqual(row["data_type"], "Messenger")
        self.assertIsNone(row["message_participants"])
        self.assertEqual((row["messages"], row["chats"], row["replies"]), (4 + 3, 2 + 2, 1 + 1))

    def test_no_replies_is_a_measured_zero(self):
        row = run({"quiet/general/2024-01-01.json": [{"type": "message", "ts": f"{T1}.100000", "user": "U1"}]})["quiet"]
        self.assertEqual((row["messages"], row["replies"], row["threads"], row["message_attachments"]), (1, 0, 0, 0))
        self.assertIsNone(row["tasks"])

    def test_telegram_desktop_html(self):
        def page(body):
            return ('<!DOCTYPE html><html><head><meta charset="utf-8"/><title>Exported Data</title></head><body>'
                    '<div class="page_wrap"><div class="page_header"><div class="text bold">Chat</div></div>'
                    '<div class="history">' + body + '</div></div></body></html>')

        def msg(i, author=None, date="02.01.2024 10:00:00 UTC+03:00", reply=None, media=False, joined=False):
            name = f'<div class="from_name">{author}</div>' if author else ""
            to = f'<div class="reply_to details">In reply to <a href="#go_to_message{reply}">this</a></div>' if reply else ""
            files = '<div class="media_wrap clearfix"><a class="photo_wrap" href="photos/p.jpg"></a></div>' if media else ""
            cls = "message default clearfix" + (" joined" if joined else "")
            return (f'<div class="{cls}" id="message{i}"><div class="pull_left userpic_wrap"></div><div class="body">'
                    f'<div class="pull_right date details" title="{date}">10:00</div>{name}{to}{files}'
                    f'<div class="text">hello</div></div></div>')

        service = '<div class="message service" id="message-1"><div class="body details">joined</div></div>'
        forwarded = ('<div class="message default clearfix" id="message5"><div class="body">'
                     '<div class="pull_right date details" title="03.01.2024 09:00:00 UTC+03:00">9:00</div>'
                     '<div class="from_name">Carol</div><div class="pull_left forwarded userpic_wrap"></div>'
                     '<div class="forwarded body"><div class="from_name">Somebody else</div>'
                     '<div class="text">fwd</div></div></div></div>')
        first = page(service + msg(1, "Alice") + msg(2, joined=True, media=True) + msg(3, "Bob", reply=1))
        second = page(msg(4, joined=True, reply=1, date="01.01.2024 23:30:00 UTC+03:00") + forwarded)
        rows = run({"tg/chat_a/messages.html": first, "tg/chat_a/messages2.html": second,
                    "tg/chat_b/messages.html": page(msg(1, "Alice"))})
        row = rows["tg"]
        self.assertEqual(pick(row, *CHAT), {
            "platforms": "telegram", "data_type": "Messenger", "chats": 2, "messages": 6, "threads": 1,
            "replies": 2, "message_participants": 3, "message_attachments": 1})
        self.assertEqual((row["start_date"], row["end_date"]), ("2024-01-01", "2024-01-03"))
        # Ordinary HTML is not a chat.
        self.assertIsNone(run({"site/messages.html": "<html><body><div class='page_wrap'>x</div></body></html>"})
                          ["site"]["platforms"])


class LegacyTrackers(unittest.TestCase):
    def test_jira_json(self):
        first = {"id": "10001", "key": "PRJ-1", "fields": {
            "project": {"id": "100", "key": "PRJ"}, "issuetype": {"name": "Task"}, "summary": "a",
            "reporter": {"accountId": "acc-1"}, "assignee": {"accountId": "acc-2"},
            "created": "2024-01-01T12:00:00.000+0000",
            "attachment": [{"id": "att-1"}, {"id": "att-2"}],
            "comment": {"total": 2, "comments": [
                {"id": "c1", "author": {"accountId": "acc-3"}, "created": "2024-01-02T12:00:00.000+0000",
                 "body": {"type": "doc", "content": [{"type": "text", "text": "x"}]}},
                {"id": "c2", "author": {"accountId": "acc-1"}, "created": "2024-01-03T12:00:00.000+0000",
                 "body": "y"},
            ]}}}
        second = {"id": "10002", "key": "PRJ-2", "fields": {
            "project": {"id": "100"}, "summary": "b", "reporter": {"accountId": "acc-1"}, "assignee": None,
            "created": "2024-01-04T12:00:00.000+0000", "attachment": []}}
        row = run({"jira.json": {"startAt": 0, "total": 3, "issues": [first, second, first]}})["jira.json"]
        self.assertEqual(pick(row, *TASK), {
            "platforms": "jira", "projects": 1, "tasks": 2, "task_comments": 2, "task_assignees": 1,
            "task_participants": 3, "task_attachments": 2})
        self.assertEqual((row["data_type"], row["start_date"], row["end_date"]),
                         ("Task tracker", "2024-01-01", "2024-01-04"))

    def test_jira_xml(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<entity-engine-xml>
  <Project id="10000" name="Demo" key="DEMO"/>
  <Project id="10001" name="Empty" key="EMPTY"/>
  <Issue id="1" key="DEMO-1" project="10000" reporter="user-1" creator="user-1" assignee="user-2"
         created="2024-01-01 12:00:00.0" summary="a"><description>text</description></Issue>
  <Issue id="2" key="DEMO-2" project="10000" reporter="user-3" created="2024-01-02 12:00:00.0"/>
  <Action id="5" issue="1" author="user-4" type="comment" created="2024-01-03 12:00:00.0"><body>abc</body></Action>
  <Action id="6" issue="1" author="user-5" type="worklog"/>
  <FileAttachment id="7" issue="1" filename="a.txt"/>
  <ChangeItem id="8" group="1" field="status"/>
</entity-engine-xml>
"""
        row = run({"jira-backup/entities.xml": xml})["jira-backup"]
        self.assertEqual(pick(row, *TASK), {
            "platforms": "jira", "projects": 1, "tasks": 2, "task_comments": 1, "task_assignees": 1,
            "task_participants": 4, "task_attachments": 1})
        # Entity-engine times have no zone: taken as written.
        self.assertEqual(pick(row, *PERIOD), {"start_date": "2024-01-01", "end_date": "2024-01-03",
                                              "dated_records": 3, "undated_records": 0})
        # A backup starts with a long environment comment before the root element.
        long_header = xml.replace("<entity-engine-xml>", "<!-- " + "plugin " * 20000 + " -->\n<entity-engine-xml>")
        self.assertEqual(run({"jira-backup/entities.xml": long_header})["jira-backup"]["tasks"], 2)

    def test_youtrack_json_and_wrapped_jsonl(self):
        issues = [
            {"id": "2-1", "idReadable": "YT-1", "summary": "a", "project": {"id": "0-1", "shortName": "YT"},
             "reporter": {"login": "r1"}, "created": T1 * 1000,
             "customFields": [{"name": "Assignee", "value": {"login": "a1"}},
                              {"name": "State", "value": {"name": "Open"}}],
             "comments": [{"id": "4-1", "text": "t", "author": {"login": "c1"}, "created": T2 * 1000}],
             "attachments": [{"id": "8-1", "name": "a.png"}]},
            {"id": "2-2", "idReadable": "YT-2", "summary": "b", "project": {"id": "0-1"},
             "reporter": {"login": "r1"}, "created": T2 * 1000, "comments": []},
        ]
        wrapped = {"entity": "issue", "payload": {
            "issue": {"id": "2-3", "idReadable": "YT-3", "summary": "c", "project": {"id": "0-1"},
                      "created": T3 * 1000},
            "comments": [{"id": "4-2", "author": {"login": "c2"}, "created": T3 * 1000}],
            "attachments": [{"name": "x.png"}]}}
        row = run({"youtrack/issues.json": issues,
                   "youtrack/events.jsonl": jsonl(wrapped, wrapped)})["youtrack"]
        self.assertEqual(pick(row, *TASK), {
            "platforms": "youtrack", "projects": 1, "tasks": 3, "task_comments": 2, "task_assignees": 1,
            "task_participants": 4, "task_attachments": 2})
        self.assertEqual(row["end_date"], "2024-01-03")

    def test_redmine_journals(self):
        def issue(iid, project, **extra):
            return {"id": iid, "project": {"id": project, "name": "P"}, "tracker": {"id": 1},
                    "status": {"id": 1}, "subject": "s", "author": {"id": 3, "name": "user-3"},
                    "created_on": "2024-01-01T12:00:00Z", "updated_on": "2024-01-05T12:00:00Z",
                    "journals": [], **extra}

        first = issue(1, 1, assigned_to={"id": 4}, attachments=[{"id": 11}], journals=[
            {"id": 21, "user": {"id": 5}, "notes": "comment", "created_on": "2024-01-02T12:00:00Z"},
            {"id": 22, "user": {"id": 6}, "notes": "", "details": [{"property": "attr"}],
             "created_on": "2024-01-03T12:00:00Z"}])
        row = run({"redmine.json": {"issues": [first, issue(2, 2)], "total_count": 2}})["redmine.json"]
        self.assertEqual(pick(row, *TASK), {
            "platforms": "redmine", "projects": 2, "tasks": 2, "task_comments": 1, "task_assignees": 1,
            "task_participants": 3, "task_attachments": 1})
        self.assertEqual(pick(row, *PERIOD), {"start_date": "2024-01-01", "end_date": "2024-01-02",
                                              "dated_records": 3, "undated_records": 0})

    def test_trello_board(self):
        card1, card2 = "6592a940" + "0" * 15 + "1", "6592a940" + "0" * 15 + "2"
        board = {
            "id": "board-1", "name": "Board",
            # Trello writes actions before cards and lists.
            "actions": [
                {"id": "act-1", "type": "commentCard", "date": "2024-01-03T12:00:00.000Z",
                 "idMemberCreator": "m3", "data": {"card": {"id": card1}, "text": "comment"}},
                {"id": "act-2", "type": "createCard", "date": "2024-01-01T12:00:00.000Z",
                 "idMemberCreator": "m4", "data": {"card": {"id": card2}}},
                {"id": "act-3", "type": "updateCard", "date": "2024-01-02T12:00:00.000Z",
                 "idMemberCreator": "m9", "data": {}},
            ],
            "cards": [
                {"id": card1, "idList": "l1", "idBoard": "board-1", "name": "a", "idMembers": ["m1", "m2"],
                 "attachments": [{"id": "at-1"}]},
                {"id": card2, "idList": "l1", "idBoard": "board-1", "name": "b", "idMembers": [],
                 "attachments": []},
            ],
            "lists": [{"id": "l1", "name": "To do"}],
            "members": [{"id": "m1"}],
        }
        row = run({"trello/board.json": board})["trello"]
        self.assertEqual(pick(row, *TASK), {
            "platforms": "trello", "projects": 1, "tasks": 2, "task_comments": 1, "task_assignees": 2,
            "task_participants": 4, "task_attachments": 1})
        # Card creation comes from the Trello object ID, comments from the action date.
        self.assertEqual(pick(row, *PERIOD), {"start_date": "2024-01-01", "end_date": "2024-01-03",
                                              "dated_records": 3, "undated_records": 0})
        # A board export without its own ID or idBoard on cards: the file is the board.
        bare = {k: v for k, v in board.items() if k != "id"}
        bare["cards"] = [{k: v for k, v in c.items() if k != "idBoard"} for c in board["cards"]]
        rows = run({"trello/a.json": bare, "trello/b.json": dict(bare, cards=[dict(bare["cards"][0], id="x" * 24)])})
        self.assertEqual((rows["trello"]["projects"], rows["trello"]["tasks"]), (2, 3))


class LegacyDocuments(unittest.TestCase):
    def test_confluence_xml(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<hibernate-generic datetime="2024-01-10 12:00:00">
<object class="Space" package="com.atlassian.confluence.spaces"><id name="id">1</id></object>
<object class="Page" package="com.atlassian.confluence.pages"><id name="id">10</id>
  <property name="title"><![CDATA[Home]]></property>
  <property name="space" class="Space" package="com.atlassian.confluence.spaces"><id name="id">1</id></property>
  <property name="creator" class="ConfluenceUserImpl" package="com.atlassian.confluence.user"><id name="key"><![CDATA[user-key-1]]></id></property>
  <property name="lastModifier" class="ConfluenceUserImpl" package="com.atlassian.confluence.user"><id name="key">user-key-2</id></property>
  <property name="creationDate">2024-01-01 12:00:00.000</property>
</object>
<object class="Page" package="com.atlassian.confluence.pages"><id name="id">11</id>
  <property name="originalVersion" class="Page" package="com.atlassian.confluence.pages"><id name="id">10</id></property>
  <property name="creator" class="ConfluenceUserImpl" package="com.atlassian.confluence.user"><id name="key">user-key-3</id></property>
</object>
<object class="BlogPost" package="com.atlassian.confluence.pages"><id name="id">12</id>
  <property name="creator" class="ConfluenceUserImpl" package="com.atlassian.confluence.user"><id name="key">user-key-1</id></property>
</object>
<object class="Comment" package="com.atlassian.confluence.pages"><id name="id">13</id>
  <property name="containerContent" class="Page" package="com.atlassian.confluence.pages"><id name="id">10</id></property>
  <property name="creator" class="ConfluenceUserImpl" package="com.atlassian.confluence.user"><id name="key">user-key-4</id></property>
</object>
<object class="Attachment" package="com.atlassian.confluence.pages"><id name="id">14</id>
  <property name="containerContent" class="Page" package="com.atlassian.confluence.pages"><id name="id">10</id></property>
  <property name="creator" class="ConfluenceUserImpl" package="com.atlassian.confluence.user"><id name="key">user-key-9</id></property>
</object>
<object class="BodyContent" package="com.atlassian.confluence.core"><id name="id">15</id>
  <property name="body"><![CDATA[<p>text</p>]]></property>
</object>
</hibernate-generic>
"""
        row = run({"wiki/entities.xml": xml})["wiki"]
        self.assertEqual(pick(row, *DOCS), {
            "platforms": "confluence", "documents": 2, "doc_comments": 1, "doc_participants": 4,
            "doc_attachments": 1})
        # A time without a zone is taken as written; records without a time stay undated.
        self.assertEqual((row["data_type"], row["dated_records"], row["undated_records"]), ("Wiki", 1, 2))
        self.assertEqual((row["start_date"], row["end_date"]), ("2024-01-01", "2024-01-01"))

    def test_confluence_json(self):
        page = {"id": "101", "status": "current", "title": "T", "spaceId": "5", "parentId": "100",
                "authorId": "acc-a", "createdAt": "2024-01-01T12:00:00.000Z",
                "version": {"number": 2, "authorId": "acc-b", "createdAt": "2024-01-03T12:00:00.000Z"},
                "body": {"storage": {"value": "<p>x</p>"}}, "_links": {"webui": "/x"}}
        post = {k: v for k, v in page.items() if k != "parentId"} | {"id": "102", "version": {"number": 1}}
        comment = {"id": "201", "status": "current", "pageId": "101", "body": {},
                   "version": {"number": 1, "authorId": "acc-c", "createdAt": "2024-01-05T12:00:00.000Z"},
                   "_links": {}}
        row = run({"confluence-cloud/pages.json": {"results": [page, post, page], "_links": {}},
                   "confluence-cloud/comments.json": {"results": [comment]}})["confluence-cloud"]
        self.assertEqual(pick(row, *DOCS), {
            "platforms": "confluence", "documents": 2, "doc_comments": 1, "doc_participants": 3,
            "doc_attachments": None})
        self.assertEqual((row["start_date"], row["end_date"]), ("2024-01-01", "2024-01-05"))

    def test_figma_comments(self):
        def comment(cid, user, **extra):
            return {"id": cid, "file_key": "FILEKEY", "parent_id": "", "user": {"id": user, "handle": "user"},
                    "created_at": "2024-01-01T12:00:00Z", "resolved_at": None, "message": "m",
                    "client_meta": {"x": 1, "y": 2}, "order_id": cid, **extra}

        rows = run({
            "figma/comments.json": {"comments": [comment("1", "fu1"),
                                                 comment("2", "fu2", parent_id="1",
                                                         created_at="2024-01-02T12:00:00Z")]},
            "figma/file.json": {"schema": "1", "file_key": "FILEKEY",
                                "node": {"id": "0:0", "name": "Doc", "type": "DOCUMENT", "children": []},
                                "comments": [comment("1", "fu1")]},
        })
        self.assertEqual(pick(rows["figma"], *DOCS), {
            "platforms": "figma", "documents": 1, "doc_comments": 2, "doc_participants": 2,
            "doc_attachments": None})
        self.assertEqual(rows["figma"]["data_type"], "Design")

    def test_notion_markdown_pages(self):
        page_id, other = "0123456789abcdef0123456789abcdef", "fedcba9876543210fedcba9876543210"
        rows = run({f"notion/Home {page_id}.md": "# Home\n", f"notion/Home/Child {other}.md": "# Child\n",
                    f"notion/copy/Home {page_id}.md": "# Home\n", "notion/readme.md": "# Not a page\n"})
        self.assertEqual(pick(rows["notion"], "platforms", "data_type", "documents", "start_date"),
                         {"platforms": "notion", "data_type": "Wiki", "documents": 2, "start_date": None})


class LegacyCrmSupport(unittest.TestCase):
    def test_close(self):
        lead = {"id": "lead_1", "display_name": "Example Co", "date_created": "2024-01-01T12:00:00+00:00",
                "contacts": [{"id": "cont_1"}, {"id": "cont_2"}]}
        rows = run({"close.jsonl": jsonl(
            lead,
            {"id": "acti_1", "_type": "Note", "lead_id": "lead_1", "date_created": "2024-01-02T12:00:00+00:00",
             "note": "n"},
            {"id": "cont_3", "lead_id": "lead_1", "date_created": "2024-01-02T12:00:00+00:00"},
            lead, "", "{broken")})
        row = rows["close.jsonl"]
        self.assertEqual(pick(row, "platforms", "data_type", "crm_leads", "crm_contacts", "crm_activities"), {
            "platforms": "close", "data_type": "CRM", "crm_leads": 1, "crm_contacts": 3, "crm_activities": 1})

    def test_intercom(self):
        def conversation(cid, created):
            return {"type": "conversation", "id": cid, "created_at": created, "updated_at": created + 60,
                    "source": {"author": {"type": "user", "id": "u1"}, "body": "hi"},
                    "conversation_parts": {"type": "conversation_part.list", "total_count": 1,
                                           "conversation_parts": [{"id": "p1", "body": "a", "created_at": created,
                                                                   "author": {"type": "admin", "id": "a1"}}]}}

        rows = run({"intercom.json": {"type": "conversation.list",
                                      "conversations": [conversation("c1", T1), conversation("c2", T2),
                                                        conversation("c1", T1)]}})
        row = rows["intercom.json"]
        self.assertEqual((row["platforms"], row["data_type"], row["conversations"]), ("intercom", "Support", 2))
        self.assertEqual((row["start_date"], row["end_date"]), ("2024-01-01", "2024-01-02"))


MAIL_A = b"""Message-ID: <a@example.com>
From: User One <user-1@example.com>
To: user-2@example.com
Date: Mon, 1 Jan 2024 12:00:00 +0000
Subject: first
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="XX"

--XX
Content-Type: text/plain

body
--XX
Content-Type: image/png; name="logo.png"
Content-Disposition: inline; filename="logo.png"
Content-Transfer-Encoding: base64

iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==
--XX
Content-Type: text/plain; name="notes.txt"
Content-Disposition: attachment; filename="notes.txt"

notes
--XX--
"""
MAIL_B = b"""Message-ID: <b@example.com>
In-Reply-To: <a@example.com>
From: user-2@example.com
To: user-1@example.com
Date: Tue, 2 Jan 2024 12:00:00 +0300
Subject: re

reply
"""


class LegacyEmail(unittest.TestCase):
    def test_mbox_eml_and_duplicates(self):
        envelope = b"From user-1@example.com Mon Jan  1 12:00:00 2024\n"
        mbox = envelope + MAIL_A + b"\n" + envelope + MAIL_B + b"\n" + envelope + MAIL_A
        single = (b"From: user-3@example.com\nDate: Wed, 3 Jan 2024 12:00:00 -0000\nSubject: no id\n"
                  b"Content-Type: multipart/mixed; boundary=B\n\n--B\nContent-Type: text/plain\n\nx\n"
                  b"--B\nContent-Type: application/pdf; name=\"a.pdf\"\n\n%PDF-1.4\n--B--\n")
        row = run({"mail/box.mbox": mbox, "mail/single.eml": single})["mail"]
        self.assertEqual(pick(row, "platforms", "data_type", "emails", "email_attachments"), {
            "platforms": "email", "data_type": "Email", "emails": 3, "email_attachments": 2})
        # -0000 means "zone unknown": that message is undated.
        self.assertEqual(pick(row, *PERIOD), {"start_date": "2024-01-01", "end_date": "2024-01-02",
                                              "dated_records": 3, "undated_records": 1})

    def test_mailbox_json(self):
        mail = {"mailbox": "inbox", "email_datetime": "2024-01-01T12:00:00Z", "direction": "incoming",
                "sender": "user-1@example.com", "recipient": "user-2@example.com", "cc": [], "subject": "s",
                "body_main": "m", "body_quoted": "", "has_attachments": True, "attachments": [{"name": "a.pdf"}]}
        row = run({"mail.json": [mail, dict(mail, has_attachments=False, attachments=[],
                                            email_datetime="2024-01-02T12:00:00Z")]})["mail.json"]
        self.assertEqual(pick(row, "platforms", "emails", "email_attachments", "end_date"), {
            "platforms": "email", "emails": 2, "email_attachments": 1, "end_date": "2024-01-02"})

    def test_attached_message_is_one_attachment(self):
        forwarded = (b"Message-ID: <outer@example.com>\nDate: Mon, 1 Jan 2024 12:00:00 +0000\n"
                     b"Content-Type: multipart/mixed; boundary=O\n\n--O\nContent-Type: text/plain\n\nsee\n"
                     b"--O\nContent-Type: message/rfc822\nContent-Disposition: attachment\n\n" + MAIL_A + b"\n--O--\n")
        facts = Facts()
        self.assertTrue(legacy.handle_email(Source("x/fwd.eml", "fwd.eml", len(forwarded), data=forwarded),
                                            "fwd.eml", facts))
        self.assertEqual((facts.value("email"), facts.value("email_attachment")), (1, 1))

    def test_outlook_msg(self):
        class Attachment:
            def __init__(self, hidden):
                self.hidden = hidden

        class Message:
            messageId = "<m@example.com>"
            date = dt.datetime(2024, 1, 1, 12, tzinfo=dt.timezone.utc)
            attachments = [Attachment(False), Attachment(True), Attachment(False)]

            def close(self):
                pass

        data = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64
        facts = Facts()
        with patch("extract_msg.openMsg", return_value=Message()):
            self.assertTrue(legacy.handle_msg(Source("x/a.msg", "a.msg", len(data), data=data), "a.msg", facts))
            legacy.handle_msg(Source("x/b.msg", "b.msg", len(data), data=data), "b.msg", facts)
        self.assertEqual((facts.value("email"), facts.value("email_attachment"), facts.first), (1, 2, "2024-01-01"))


class LegacyRecognition(unittest.TestCase):
    def test_unrecognized_files_have_no_metadata_and_no_errors(self):
        rows = run({
            "misc/package.json": {"name": "example", "dependencies": {}},
            "misc/broken.json": "{not json",
            "misc/list.jsonl": jsonl({"a": 1}, [1, 2], "null"),
            "misc/plist.xml": '<?xml version="1.0"?>\n<!DOCTYPE plist SYSTEM "x.dtd">\n<plist><dict/></plist>\n',
            "misc/other.xml": "<entity-engine-xml-like/>",
            "misc/notes.txt": "From: not an email file\n",
            "misc/lists.json": {"lists": [{"id": "a"}], "actions": [{"type": "x"}]},
        })
        row = rows["misc"]
        self.assertIsNone(row["platforms"])
        self.assertIsNone(row["messages"])
        self.assertIsNone(row["dated_records"])

    def test_similar_logs_and_json_are_not_platforms(self):
        rows = run({
            "logs/app.jsonl": jsonl(
                # Looks like a Mattermost post, but IDs are not Mattermost IDs and post-only fields are absent.
                {"id": "1", "message": "started", "user_id": "u1", "channel_id": "c1", "create_at": T1 * 1000},
                {"id": "2", "message": "stopped", "user_id": "u1", "channel_id": "c1", "create_at": T2 * 1000,
                 "level": "info"},
                # Close-like without Close ID prefixes.
                {"id": "42", "date_created": "2024-01-01T12:00:00+00:00", "contacts": []},
                {"id": "43", "date_created": "2024-01-01T12:00:00+00:00", "lead_id": "42"},
                {"id": "lead_9", "date_created": "2024-01-01T12:00:00+00:00", "lead_id": "lead_1"},
                # Slack-like without a Slack timestamp.
                {"type": "message", "ts": "5", "user": "u1"},
            ),
            "logs/chat.json": {"messages": [
                {"id": 1, "author": "user-1", "timestamp": "2024-01-01T12:00:00Z", "content": "x"},
                {"id": "2", "author": {"id": "u2"}, "timestamp": "2024-01-01T12:00:00Z", "content": "y",
                 "channel_id": "c1"},
            ]},
        })
        self.assertIsNone(rows["logs"]["platforms"])
        self.assertIsNone(rows["logs"]["messages"])

    def test_id_keyed_dump_is_not_built_in_memory(self):
        import tracemalloc

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dump.json"
            with path.open("w", encoding="utf-8") as fh:  # about 30 MB: {"<id>": {...}, ...}
                fh.write("{")
                for i in range(160000):
                    record = {"name": f"n{i}", "tags": ["a", "b"], "value": i, "text": "x" * 100}
                    fh.write(("," if i else "") + json.dumps(str(i)) + ":" + json.dumps(record))
                fh.write("}")
            self.assertGreater(path.stat().st_size, 25 << 20)
            tracemalloc.start()
            try:
                found = legacy.handle_json(Source.from_file(path, "dump/dump.json"), "dump.json", Facts())
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
        self.assertFalse(found)
        # Building the whole object takes several times the file size.
        self.assertLess(peak, 40 << 20)

    def test_broken_json_after_records_is_a_metadata_error(self):
        text = json.dumps({"name": "Chat", "type": "personal_chat", "id": 7,
                           "messages": [tg_message(1, T1, "user1")] * 2})[:-40]
        with self.assertRaises(AssertionError) as caught:
            run({"cut.json": text})
        self.assertIn("'cut.json': 1", str(caught.exception))

    def test_concatenated_json_objects_are_json_lines(self):
        text = jsonl({"id": "lead_1", "date_created": "2024-01-01T12:00:00+00:00", "contacts": []},
                     {"id": "lead_2", "date_created": "2024-01-02T12:00:00+00:00", "contacts": []})
        row = run({"leads.json": text})["leads.json"]
        self.assertEqual((row["crm_leads"], row["crm_contacts"]), (2, 0))

    def test_archive_members_are_scanned(self):
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, data in SLACK.items():
                zf.writestr("export/" + name.split("/", 1)[1], json.dumps(data))
        row = run({"slack.zip": buf.getvalue()})["slack.zip"]
        self.assertEqual((row["chats"], row["messages"], row["replies"]), (2, 4, 1))

    def test_large_telegram_chat_is_streamed(self):
        messages = [tg_message(i, T1 + i, f"user{i % 3}") for i in range(5000)]
        row = run({"big.json": {"chats": {"list": [{"id": 1, "messages": messages}]}}})["big.json"]
        self.assertEqual((row["messages"], row["message_participants"], row["chats"]), (5000, 3, 1))


if __name__ == "__main__":
    unittest.main()
