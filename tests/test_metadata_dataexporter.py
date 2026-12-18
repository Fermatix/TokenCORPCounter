"""Metadata table rows for DataExporter archives. All data is synthetic."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from token_counter.cli import main
from token_counter.core import Source
from token_counter.metadata.dataexporter import _template, handle
from token_counter.metadata.facts import Facts

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def jsonl(*records) -> str:
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def ms(day: str) -> int:
    return int(dt.datetime.fromisoformat(day + "T00:00:00+00:00").timestamp() * 1000)


def trello_id(day: str, n: int) -> str:
    seconds = int(dt.datetime.fromisoformat(day + "T00:00:00+00:00").timestamp())
    return f"{seconds:08x}{n:016x}"


def service_report(source: str, resources: dict, notes: list[str]) -> str:
    outcomes: dict = {}
    for entry in resources.values():
        outcomes[entry["status"]] = outcomes.get(entry["status"], 0) + 1
    return json.dumps({"counts": {"records": 1, "files": 0, "file_bytes": 0}, "finished_utc": "x", "groups": {},
                       "notes": notes, "resource_outcomes": outcomes, "resources": resources,
                       "source": source, "started_utc": "x", "workers": 2}, indent=2, sort_keys=True)


def jm_report(source: str, mode: str, outcome: str, findings: dict | None = None, interrupted=None) -> str:
    data = {"schema_version": 1, "source": source, "mode": mode, "workers": 1, "scope": "all",
            "counts": {}, "groups": {}, "checks": {}, "not_verified": ["Live API pagination is not a snapshot."],
            "findings": findings or {}, "outcome": outcome}
    if interrupted:
        data["interrupted"] = interrupted
    return json.dumps(data, indent=2)


def write_zip(path: Path, members: dict) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)


# --------------------------------------------------------------------------- Jira

JIRA_ISSUES = [
    {"id": "10001", "key": "ABC-1", "fields": {
        "project": {"id": "100", "key": "ABC"}, "summary": "First",
        "reporter": {"accountId": "user-1"}, "creator": {"accountId": "user-1"},
        "assignee": {"accountId": "user-2"}, "created": "2023-01-05T10:00:00.000+0000",
        "comment": {"startAt": 0, "total": 2, "comments": [
            {"id": "2001", "author": {"accountId": "user-3"}, "body": "a", "created": "2023-01-06T10:00:00.000+0000"},
            {"id": "2002", "author": {"accountId": "user-1"}, "body": "b", "created": "2023-01-07T10:00:00.000+0000"},
        ]},
        "attachment": [{"id": "3001", "filename": "a.png", "archivePath": "attachments/3001-a.png"}]}},
    {"id": "10002", "key": "ABC-2", "fields": {
        "project": {"id": "100", "key": "ABC"}, "summary": "Second",
        "reporter": {"accountId": "user-2"}, "assignee": None,
        # 23:30 at UTC-3 is the next day in UTC.
        "created": "2023-02-01T23:30:00.000-0300",
        "comment": {"comments": []}, "attachment": []}},
    {"id": "10003", "key": "XYZ-1", "fields": {
        "project": {"id": "200", "key": "XYZ"}, "summary": "Third",
        "reporter": {"accountId": "user-4"}, "assignee": {"accountId": "user-5"},
        "created": "2023-03-10T00:00:00.000+0000",
        "comment": {"comments": [
            {"id": "2003", "author": {"accountId": "user-5"}, "created": "2023-03-11T08:00:00.000+0000"}]},
        "attachment": [{"id": "3002"}, {"id": "3003"}]}},
]


def jira_members(prefix: str = "") -> dict:
    return {
        prefix + "issues.jsonl": jsonl(*JIRA_ISSUES),
        prefix + "issues.csv": "\ufeffkey,url,summary,assignee_id\nABC-1,https://jira.example.com/browse/ABC-1,x,user-2\n",
        prefix + "projects/ABC.jsonl": jsonl(*JIRA_ISSUES[:2]),
        prefix + "projects/ABC.csv": "\ufeffkey,url,summary,assignee_id\n",
        prefix + "projects/XYZ.jsonl": jsonl(JIRA_ISSUES[2]),
        prefix + "attachments/3001-a.png": PNG,
        prefix + "inventory/site/projects.jsonl": jsonl({"id": "100", "key": "ABC"}, {"id": "200", "key": "XYZ"}),
        prefix + "inventory/issues/ABC-1/remote-links.jsonl": jsonl({"id": 1}),
        prefix + "report.txt": "Jira export (full)\n",
    }


# --------------------------------------------------------------------------- Mattermost

MM_POSTS = {
    "ch-1": [
        {"id": "p1", "channel_id": "ch-1", "user_id": "user-1", "root_id": "", "type": "",
         "create_at": ms("2023-01-01"), "message": "hello", "file_ids": ["f1"]},
        {"id": "p2", "channel_id": "ch-1", "user_id": "user-2", "root_id": "p1", "type": "",
         "create_at": ms("2023-01-02"), "message": "reply", "file_ids": ["f2"],
         "metadata": {"files": [{"id": "f2", "name": "b.txt"}]}},
        {"id": "p3", "channel_id": "ch-1", "user_id": "user-1", "root_id": "p1", "type": "",
         "create_at": ms("2023-01-03"), "message": "reply 2"},
    ],
    "ch-2": [
        {"id": "p4", "channel_id": "ch-2", "user_id": "user-3", "root_id": "", "type": "",
         "create_at": ms("2023-02-01"), "message": "root"},
        {"id": "p5", "channel_id": "ch-2", "user_id": "user-9", "root_id": "", "type": "system_join_channel",
         "create_at": ms("2022-01-01"), "message": "user-9 joined"},
        {"id": "p6", "channel_id": "ch-2", "user_id": "user-3", "root_id": "p4", "type": "",
         "create_at": ms("2023-02-02"), "message": "answer"},
    ],
    "ch-3": [],
}


def mm_members(report: str) -> dict:
    every = [post for posts in MM_POSTS.values() for post in posts]
    members = {
        "report.json": report,
        "channels.jsonl": jsonl(*({"id": c, "type": "O", "name": c} for c in MM_POSTS)),
        "posts.jsonl": jsonl(*every),
        "messages.csv": "\ufeffid,channel_id,user_id,root_id,type,create_at\np1,ch-1,user-1,,,1\n",
        "files.jsonl": jsonl({"file_id": "f1", "post_id": "p1", "channel_id": "ch-1", "origin": "post",
                              "metadata": {"id": "f1"}, "status": "saved", "archive_path": "files/f1/a.txt"}),
        "files/f1/a.txt": "attachment text",
        "inventory/post/id-p2/edit_history.jsonl": jsonl(
            {"id": "old-1", "channel_id": "ch-1", "user_id": "user-7", "create_at": ms("2020-01-01"), "message": "x"}),
    }
    for channel, posts in MM_POSTS.items():
        members[f"channels/{channel}/posts.jsonl"] = jsonl(*posts)
        members[f"channels/{channel}/messages.csv"] = "\ufeffid,channel_id,user_id,root_id,type,create_at\n"
    return members


# --------------------------------------------------------------------------- Confluence

PAGE_1 = {"id": "1001", "status": "current", "title": "Page one", "spaceId": "1", "authorId": "u-a",
          "createdAt": "2022-05-01T10:00:00.000Z", "version": {"number": 2, "authorId": "u-b",
                                                             "createdAt": "2022-06-01T00:00:00.000Z"}}
PAGE_2 = {"id": "1002", "status": "current", "title": "Page two", "spaceId": "1", "authorId": "u-a",
          "createdAt": "2022-07-01T00:00:00Z", "version": {"number": 1, "authorId": "u-a"}}
BLOG = {"id": "2001", "status": "current", "title": "Blog", "spaceId": "1", "authorId": "u-c",
        "createdAt": "2022-08-15T12:00:00+00:00", "version": {"number": 1, "authorId": "u-c"}}
COMMENT_1 = {"id": "5001", "pageId": "1001", "version": {"number": 1, "authorId": "u-b",
                                                         "createdAt": "2022-05-02T00:00:00Z"}}
COMMENT_2 = {"id": "5002", "pageId": "1002", "version": {"number": 1, "authorId": "u-f",
                                                         "createdAt": "2022-09-01T00:00:00Z"}}
COMMENT_3 = {"id": "5003", "parentCommentId": "5001", "version": {"number": 1, "authorId": "u-a",
                                                                  "createdAt": "2022-05-03T00:00:00Z"}}
ATTACH_1 = {"id": "7001", "pageId": "1001", "title": "photo.png", "mediaType": "image/png", "fileSize": 40}
ATTACH_2 = {"id": "7002", "blogPostId": "2001", "title": "doc.txt", "mediaType": "text/plain", "fileSize": 3}


def confluence_members(report: str) -> dict:
    return {
        "report.json": report,
        "inventory/pages.jsonl": jsonl(PAGE_1, PAGE_2),
        "inventory/blogposts.jsonl": jsonl(BLOG),
        "inventory/footer-comments.jsonl": jsonl(COMMENT_1),
        "inventory/inline-comments.jsonl": jsonl(COMMENT_2),
        "inventory/attachments.jsonl": jsonl(ATTACH_1, ATTACH_2),
        "spaces/1/detail.jsonl": jsonl({"id": "1", "key": "SPACE", "name": "Space"}),
        "spaces/1/pages.jsonl": jsonl(PAGE_1, PAGE_2),
        "spaces/1/blogposts.jsonl": jsonl(BLOG),
        "pages/1001/detail.jsonl": jsonl(PAGE_1),
        "pages/1002/detail.jsonl": jsonl(PAGE_2),
        "blogposts/2001/detail.jsonl": jsonl(BLOG),
        "pages/1001/versions.jsonl": jsonl({"number": 1, "authorId": "u-a", "createdAt": "2022-05-01T10:00:00Z"},
                                           {"number": 2, "authorId": "u-d", "createdAt": "2022-06-01T00:00:00Z"}),
        "pages/1001/versions/1/content.jsonl": jsonl({**PAGE_1, "version": {"number": 1, "authorId": "u-a"}}),
        "pages/1001/footer-comments.jsonl": jsonl(COMMENT_1),
        "pages/1001/attachments.jsonl": jsonl(ATTACH_1),
        "footer-comments/5001/detail.jsonl": jsonl(COMMENT_1),
        "footer-comments/5001/children.jsonl": jsonl(COMMENT_3),
        "footer-comments/5003/detail.jsonl": jsonl(COMMENT_3),
        "inline-comments/5002/detail.jsonl": jsonl(COMMENT_2),
        "attachments/7001/detail.jsonl": jsonl(ATTACH_1),
        "attachments/7001/files/1/photo.png": PNG,
        "report.txt": "confluence\n",
    }


# --------------------------------------------------------------------------- Trello

C1, C2, C3 = trello_id("2023-04-01", 1), trello_id("2023-04-15", 2), trello_id("2023-05-01", 3)
B1, B2, B3 = "b" * 24, "c" * 24, "d" * 24


def trello_action(action_id: str, kind: str, member: str, day: str, card: str) -> dict:
    return {"id": action_id, "type": kind, "idMemberCreator": member, "date": day,
            "data": {"card": {"id": card}, "text": "comment text"}}


X1 = trello_action("x1", "commentCard", "m3", "2023-04-02T10:00:00.000Z", C1)
X2 = trello_action("x2", "createCard", "m4", "2023-04-01T00:00:00.000Z", C1)
X3 = trello_action("x3", "updateCard", "m5", "2023-04-03T00:00:00.000Z", C1)
X4 = trello_action("x4", "commentCard", "m1", "2023-06-01T00:00:00.000Z", C1)


def trello_members() -> dict:
    card1 = {"id": C1, "name": "Card 1", "idBoard": B1, "idMembers": ["m1", "m2"]}
    card2 = {"id": C2, "name": "Card 2", "idBoard": B1, "idMembers": []}
    card3 = {"id": C3, "name": "Card 3", "idBoard": B2, "idMembers": ["m2"]}
    resources = {
        f"boards/{B1}/cards.jsonl": {"kind": "jsonl", "scope": "boards/x", "status": "read", "count": 2},
        f"boards/{B1}/boardPlugins.jsonl": {"kind": "jsonl", "scope": "boards/x", "status": "unavailable",
                                            "count": 0, "http_status": 403,
                                            "reason": "HTTP 403 on GET https://api.example.com/1/boards/x"},
    }
    notes = ["Trello exports are permission-limited, live reads. Action feeds omit some event types and "
             "cannot recover deleted data. See trello/README.md for scope.",
             f"boards/{B1}/boardPlugins.jsonl: unavailable (HTTP 403)."]
    return {
        "report.json": service_report("trello", resources, notes),
        "member/profile.jsonl": jsonl({"id": "m1", "fullName": "User One"}),
        "member/boards.jsonl": jsonl({"id": B1}, {"id": B2}, {"id": B3}),
        "member/actions.jsonl": jsonl(X4),
        f"boards/{B1}/board.jsonl": jsonl({"id": B1, "name": "Board"}),
        f"boards/{B3}/board.jsonl": jsonl({"id": B3, "name": "Empty board"}),
        f"boards/{B1}/cards.jsonl": jsonl(card1, card2),
        f"boards/{B2}/cards.jsonl": jsonl(card3),
        f"boards/{B1}/actions.jsonl": jsonl(X1, X2, X3),
        f"boards/{B1}/cards/{C1}/card.jsonl": jsonl({**card1, "attachments": [{"id": "a1", "isUpload": True},
                                                                             {"id": "a2", "isUpload": False}]}),
        f"boards/{B1}/cards/{C1}/actions.jsonl": jsonl(X1, X4),
        f"boards/{B1}/cards/{C1}/attachments/a1/notes.txt": "attached text",
        f"boards/{B1}/cards/{C2}/card.jsonl": jsonl({**card2, "attachments": []}),
        f"boards/{B2}/cards/{C3}/card.jsonl": jsonl(card3),
        f"boards/{B2}/cards/{C3}/attachments.jsonl": jsonl({"id": "a3", "name": "c.txt"}),
    }


# --------------------------------------------------------------------------- YouTrack

def youtrack_members() -> dict:
    issues = [
        {"$type": "Issue", "id": "2-1", "idReadable": "ABC-1", "created": ms("2021-03-01"),
         "reporter": {"$type": "User", "id": "1-1", "login": "user-1"}, "project": {"id": "0-1", "shortName": "ABC"}},
        {"$type": "Issue", "id": "2-2", "idReadable": "ABC-2", "created": ms("2021-03-05"),
         "reporter": {"$type": "User", "id": "1-2"}, "project": {"id": "0-1", "shortName": "ABC"}},
        {"$type": "Issue", "id": "2-3", "idReadable": "XYZ-1", "created": ms("2021-04-01"),
         "reporter": {"$type": "User", "id": "1-1"}, "project": {"id": "0-2", "shortName": "XYZ"}},
    ]
    resources = {"issues.jsonl": {"kind": "jsonl", "scope": "issues", "status": "read", "count": 3}}
    notes = ["Endpoints absent from this installation's OpenAPI: issues/{id}/vcsChanges",
             "Visibility is limited to the token; pagination is not a point-in-time snapshot. "
             "See the YouTrack README for omitted resources and embedded collection limits."]
    return {
        "report.json": service_report("youtrack", resources, notes),
        "issues.jsonl": jsonl(*issues),
        "issues/2-1/comments.jsonl": jsonl(
            {"$type": "IssueComment", "id": "4-1", "created": ms("2021-03-02"), "author": {"id": "1-3"}, "text": "a"},
            {"$type": "IssueComment", "id": "4-2", "created": ms("2021-03-03"), "author": {"id": "1-1"}, "text": "b"}),
        "issues/2-1/comments/4-1/reactions.jsonl": jsonl({"$type": "Reaction", "id": "9-1", "author": {"id": "1-8"}}),
        "issues/2-1/attachments.jsonl": jsonl({"$type": "IssueAttachment", "id": "5-1", "name": "a.txt"}),
        "issues/2-1/files/5-1/a.txt": "attached text",
        "issues/2-1/customFields.jsonl": jsonl(
            {"$type": "SingleUserIssueCustomField", "id": "92-1", "name": "Assignee",
             "value": {"$type": "User", "id": "1-4", "login": "user-4"}},
            {"$type": "StateIssueCustomField", "id": "92-2", "name": "State", "value": {"name": "Open"}}),
        "issues/2-2/customFields.jsonl": jsonl(
            {"$type": "SingleUserIssueCustomField", "id": "92-3", "name": "Assignee", "value": None}),
        "issues/2-1/links/77-1/issues.jsonl": jsonl({"$type": "Issue", "id": "2-9"}),
        "articles.jsonl": jsonl({"$type": "Article", "id": "6-1", "idReadable": "KB-A-1", "created": ms("2021-05-01"),
                                 "reporter": {"id": "1-5"}}),
        "articles/6-1/comments.jsonl": jsonl(
            {"$type": "ArticleComment", "id": "7-1", "created": ms("2021-05-02"), "author": {"id": "1-1"}}),
        "articles/6-1/attachments.jsonl": jsonl({"$type": "ArticleAttachment", "id": "8-1"}),
        "users.jsonl": jsonl({"$type": "User", "id": "1-1", "login": "user-1"}),
    }


# --------------------------------------------------------------------------- Figma

def figma_document(name: str) -> dict:
    return {"name": name, "lastModified": "2024-03-01T00:00:00Z", "version": "1",
            "document": {"id": "0:0", "type": "DOCUMENT", "children": [
                {"id": "0:1", "type": "CANVAS", "name": "Page", "children": []}]}}


def figma_members() -> dict:
    resources = {"files/KEYAAA/png/1_2.png": {"kind": "file", "scope": "KEYAAA", "status": "saved", "count": 1}}
    notes = ["PNG: top-level objects, nested frames/components/sections/slides and nodes with export settings, "
             "at 1x. Null renders are counted per file.",
             "Private plugin data and undiscovered teams/drafts are outside scope. "
             "Assets and comments can change during export."]
    return {
        "report.json": service_report("figma", resources, notes),
        "folders/F1/files.jsonl": jsonl({"key": "KEYAAA", "name": "Design A"}, {"key": "KEYBBB", "name": "B"}),
        "files/KEYAAA/document.jsonl": jsonl(figma_document("Design A")),
        "files/KEYAAA/meta.jsonl": jsonl({"file": {"name": "Design A", "creator": {"id": "u-1"}}}),
        "files/KEYAAA/comments.jsonl": jsonl(
            {"id": "c1", "message": "hi", "user": {"id": "u-2"}, "created_at": "2024-01-10T10:00:00Z"},
            {"id": "c2", "parent_id": "c1", "message": "re", "user": {"id": "u-1"},
             "created_at": "2024-01-11T10:00:00Z"}),
        "files/KEYAAA/reactions/c1.jsonl": jsonl({"user": {"id": "u-9"}, "emoji": ":+1:"}),
        "files/KEYAAA/versions.jsonl": jsonl({"id": "v2", "created_at": "2024-01-05T00:00:00Z", "user": {"id": "u-3"}},
                                             {"id": "v1", "created_at": "2023-12-01T00:00:00Z", "user": {"id": "u-1"}}),
        "files/KEYAAA/versions/v1.jsonl": jsonl(figma_document("Design A old")),
        "files/KEYAAA/thumbnail": PNG,
        "files/KEYAAA/png/1_2.png": PNG,
        "files/KEYBBB/document.jsonl": jsonl(figma_document("Design B")),
        "files/KEYBBB/comments.jsonl": jsonl(
            {"id": "c1", "message": "same id, other file", "user": {"id": "u-4"},
             "created_at": "2024-02-01T00:00:00Z"}),
        "files/KEYBBB/versions.jsonl": jsonl({"id": "v9", "created_at": "2024-01-20T00:00:00Z", "user": {"id": "u-1"}}),
    }


# --------------------------------------------------------------------------- tests

class DataExporterMetadataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        data = root / "in"
        data.mkdir()
        write_zip(data / "jira.zip", {"report.json": jm_report("Jira", "full", "no_gaps_detected_in_requested_data"),
                                      **jira_members()})
        write_zip(data / "jira-gaps.zip", {
            "export/report.json": jm_report("Jira", "full", "review_gaps", {"issue_details_unavailable": 2}),
            **jira_members("export/")})
        write_zip(data / "jira-interrupted.zip", {
            "report.json": jm_report("Jira", "full", "interrupted_partial_archive",
                                     interrupted={"complete": ["ABC"], "in_progress": "XYZ", "issues_saved": 3}),
            **jira_members()})
        write_zip(data / "mattermost.zip", mm_members(jm_report("Mattermost", "quick", "quick_export_not_rechecked")))
        write_zip(data / "mattermost-gaps.zip", mm_members(jm_report(
            "Mattermost", "full", "review_gaps", {"channels_with_deleted_post_access_errors": 1})))
        unpacked = data / "mattermost-unpacked"
        for name, content in mm_members(jm_report("Mattermost", "full", "no_gaps_detected_in_requested_data")).items():
            target = unpacked / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        write_zip(data / "confluence.zip", confluence_members(service_report("confluence", {
            "pages/1001/detail.jsonl": {"kind": "jsonl", "scope": "pages/1001", "status": "read", "count": 1},
            "attachments/7001/files/1/photo.png": {"kind": "file", "scope": "attachments/7001", "status": "saved",
                                                   "count": 1, "bytes": 40},
        }, ["Visible live data only. Private drafts, trash, deleted data, hidden content and app internals are "
            "not inventoried. Search indexing and concurrent edits can leave gaps."])))
        write_zip(data / "confluence-gaps.zip", confluence_members(service_report("confluence", {
            "pages/1001/likes/users.jsonl": {"kind": "jsonl", "scope": "pages/1001", "status": "unavailable",
                                             "count": 0, "http_status": 403,
                                             "reason": "HTTP 403 on GET https://wiki.example.com/wiki/api/v2/x"},
            "pages/1002/likes/users.jsonl": {"kind": "jsonl", "scope": "pages/1002", "status": "unavailable",
                                             "count": 0, "http_status": 403, "reason": "HTTP 403"},
            "attachments/7001/files/1/photo.png": {"kind": "file", "scope": "attachments/7001",
                                                   "status": "unavailable", "count": 0, "http_status": 410},
            "inventory/pages.jsonl": {"kind": "jsonl", "scope": None, "status": "partial", "count": 2,
                                      "http_status": 500},
        }, ["Visible live data only. Private drafts, trash, deleted data, hidden content and app internals are "
            "not inventoried. Search indexing and concurrent edits can leave gaps.",
            "Attachment binaries and space icons skipped by request.",
            "Tree child 123: no detail reader for whiteboard.",
            "Tree child 124: no detail reader for whiteboard."])))
        write_zip(data / "trello.zip", trello_members())
        write_zip(data / "youtrack.zip", youtrack_members())
        write_zip(data / "figma.zip", figma_members())
        write_zip(data / "youtrack-empty.zip", {
            "report.json": service_report("youtrack", {
                "issues.jsonl": {"kind": "jsonl", "scope": "issues", "status": "read", "count": 0},
                "articles.jsonl": {"kind": "jsonl", "scope": "articles", "status": "read", "count": 0},
            }, []),
            "issues.jsonl": "", "articles.jsonl": "",
            "users.jsonl": jsonl({"$type": "User", "id": "1-1", "login": "user-1"})})
        # One source holding two exports: the status is complete only if both reported no gaps.
        jira_complete = {"report.json": jm_report("Jira", "full", "no_gaps_detected_in_requested_data"),
                         **jira_members()}
        for folder, mattermost in (
                ("mixed-unchecked", jm_report("Mattermost", "quick", "quick_export_not_rechecked")),
                ("mixed-complete", jm_report("Mattermost", "full", "no_gaps_detected_in_requested_data")),
                ("mixed-partial", jm_report("Mattermost", "full", "review_gaps", {"unique_files_unavailable": 1}))):
            (data / folder).mkdir()
            write_zip(data / folder / "jira.zip", jira_complete)
            write_zip(data / folder / "mattermost.zip", mm_members(mattermost))
        out = root / "r.json"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = main(["--path", str(data), "--out", str(out), "--no-languages"])
        assert code == 0
        payload = json.loads(out.read_text(encoding="utf-8"))
        cls.files = payload["files"]
        cls.rows = {row["source"]: row for row in payload["metadata"]["rows"]}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def check(self, source: str, **expected):
        row = self.rows[source]
        self.assertEqual(row["metadata_errors"], 0)
        self.assertEqual({key: row[key] for key in expected}, expected)
        return row

    def test_no_metadata_errors(self):
        self.assertEqual(len(self.rows), 15)
        self.assertEqual({source: row["metadata_errors"] for source, row in self.rows.items()},
                         dict.fromkeys(self.rows, 0))

    def test_jira(self):
        self.check("jira.zip", platforms="jira", data_type="Task tracker",
                   export_status="complete", export_mode="full", export_notes=None,
                   tasks=3, projects=2, task_comments=3, task_assignees=2, task_participants=5,
                   task_attachments=3, start_date="2023-01-05", end_date="2023-03-11",
                   dated_records=6, undated_records=0,
                   messages=None, chats=None, documents=None)

    def test_jira_gaps_in_wrapper_folder(self):
        self.check("jira-gaps.zip", platforms="jira", export_status="partial", export_mode="full",
                   export_notes="issue details unavailable: 2", tasks=3, task_comments=3, dated_records=6)

    def test_jira_interrupted(self):
        row = self.check("jira-interrupted.zip", export_status="partial", tasks=3)
        self.assertIn("interrupted", row["export_notes"])
        self.assertNotIn("ABC", row["export_notes"])

    def test_jira_utc_date(self):
        # ABC-2 was created at 23:30 UTC-3, which is the next UTC day; it is inside the period either way,
        # so check the conversion directly.
        facts = Facts()
        facts.created(JIRA_ISSUES[1]["fields"]["created"])
        self.assertEqual(facts.first, "2023-02-02")

    def test_mattermost_quick(self):
        self.check("mattermost.zip", platforms="mattermost", data_type="Messenger",
                   export_status=None, export_mode="quick", export_notes=None,
                   messages=5, chats=2, threads=2, replies=3, message_participants=3, message_attachments=2,
                   start_date="2023-01-01", end_date="2023-02-02", dated_records=5, undated_records=0,
                   tasks=None)

    def test_mattermost_gaps(self):
        self.check("mattermost-gaps.zip", export_status="partial", export_mode="full",
                   export_notes="channels with deleted post access errors: 1", messages=5, dated_records=5)

    def test_mattermost_unpacked_folder(self):
        self.check("mattermost-unpacked/", platforms="mattermost", export_status="complete", export_mode="full",
                   messages=5, chats=2, threads=2, replies=3, message_participants=3, message_attachments=2,
                   dated_records=5)

    def test_confluence(self):
        self.check("confluence.zip", platforms="confluence", data_type="Wiki",
                   export_status="complete", export_mode=None, export_notes=None,
                   documents=3, doc_comments=3, doc_participants=5, doc_attachments=2,
                   start_date="2022-05-01", end_date="2022-09-01", dated_records=6, undated_records=0,
                   tasks=None, messages=None)

    def test_confluence_gaps(self):
        row = self.check("confluence-gaps.zip", export_status="partial", documents=3, dated_records=6)
        self.assertEqual(row["export_notes"].split("; "), [
            "unavailable: pages/*/likes/users.jsonl (HTTP 403) x2",
            "unavailable: attachments/*/files/*/* (HTTP 410)",
            "partial: inventory/pages.jsonl (HTTP 500)",
            "content type without a detail reader x2",
            "attachment binaries skipped by request",
        ])
        for leaked in ("photo", "1001", "example.com", "Visible live"):
            self.assertNotIn(leaked, row["export_notes"])

    def test_trello(self):
        row = self.check("trello.zip", platforms="trello", data_type="Task tracker",
                         export_status="partial", export_mode=None,
                         tasks=3, projects=2, task_comments=2, task_assignees=2, task_participants=4,
                         task_attachments=3, start_date="2023-04-01", end_date="2023-06-01",
                         dated_records=5, undated_records=0)
        self.assertEqual(row["export_notes"], "unavailable: boards/*/boardPlugins.jsonl (HTTP 403)")

    def test_youtrack(self):
        self.check("youtrack.zip", platforms="youtrack", data_type="Task tracker",
                   export_status="complete", export_notes=None,
                   tasks=3, projects=2, task_comments=2, task_assignees=1, task_participants=4, task_attachments=1,
                   documents=1, doc_comments=1, doc_participants=2, doc_attachments=1,
                   start_date="2021-03-01", end_date="2021-05-02", dated_records=7, undated_records=0)

    def test_youtrack_empty_collections_are_measured_zeros(self):
        self.check("youtrack-empty.zip", platforms="youtrack", export_status="complete",
                   tasks=0, projects=0, task_comments=0, documents=0, doc_comments=0,
                   dated_records=None, start_date=None, messages=None)

    def test_mixed_source_status(self):
        for folder, status in (("mixed-unchecked/", None), ("mixed-complete/", "complete"),
                               ("mixed-partial/", "partial")):
            with self.subTest(folder=folder):
                self.check(folder, platforms="jira, mattermost", export_status=status,
                           tasks=3, messages=5, dated_records=11)
        self.check("mixed-unchecked/", export_mode="full, quick")
        self.check("mixed-partial/", export_notes="unique files unavailable: 1")

    def test_figma(self):
        self.check("figma.zip", platforms="figma", data_type="Design", export_status="complete",
                   documents=2, doc_comments=3, doc_participants=4, doc_attachments=None,
                   start_date="2023-12-01", end_date="2024-02-01", dated_records=5, undated_records=0)


class HandlerTest(unittest.TestCase):
    def run_handler(self, rel: str, content: str) -> tuple[bool, Facts]:
        facts = Facts()
        src = Source(path="x.zip!/" + rel, name=rel.rsplit("/", 1)[-1], size=len(content.encode()),
                     data=content.encode())
        return handle(src, rel, facts), facts

    def test_foreign_issues_jsonl_is_left_to_other_handlers(self):
        handled, facts = self.run_handler("issues.jsonl", jsonl({"number": 1, "title": "x"}))
        self.assertFalse(handled)
        self.assertTrue(facts.empty())

    def test_posts_below_attachment_folder_are_not_messages(self):
        post = MM_POSTS["ch-1"][0]
        handled, facts = self.run_handler("files/f9/posts.jsonl", jsonl(post))
        self.assertFalse(handled)
        self.assertTrue(facts.empty())

    def test_channel_copy_has_no_dates(self):
        handled, facts = self.run_handler("channels/ch-1/posts.jsonl", jsonl(*MM_POSTS["ch-1"]))
        self.assertTrue(handled)
        self.assertEqual((facts.dated, facts.undated), (0, 0))
        self.assertEqual(facts.value("message"), 3)

    def test_other_report_json_is_ignored(self):
        handled, _ = self.run_handler("report.json", json.dumps({"source": "other", "resources": {}}))
        self.assertFalse(handled)

    def test_dataexporter_members_without_entities_are_claimed(self):
        page = jsonl({"id": "1001", "title": "Old", "spaceId": "1", "createdAt": "2001-01-01T00:00:00Z",
                      "authorId": "u-z", "version": {"number": 1, "authorId": "u-z"}})
        for rel in ("pages/1001/versions/1/detail.jsonl", "pages/1001/versions/1/content.jsonl",
                    "blogposts/2001/versions/1/content.jsonl", "footer-comments/5001/versions/1/content.jsonl",
                    "whiteboards/9/detail.jsonl", "databases/9/entries.jsonl", "custom-content/9/detail.jsonl",
                    "folders/9/direct-children.jsonl", "embeds/9/detail.jsonl", "inventory/tasks.jsonl",
                    "spaces/1/detail.jsonl", "site/audit.jsonl", f"boards/{B1}/lists.jsonl",
                    "workspaces/w1/members.jsonl", "inventory/post/id-p1/edit_history.jsonl"):
            with self.subTest(rel=rel):
                handled, facts = self.run_handler(rel, page)
                self.assertTrue(handled)
                self.assertTrue(facts.empty())

    def test_user_files_inside_layouts_are_left_to_other_handlers(self):
        for rel in ("attachments/7001/files/1/data.jsonl", "issues/2-1/files/5-1/data.jsonl",
                    f"boards/{B1}/cards/{C1}/attachments/a1/data.jsonl"):
            with self.subTest(rel=rel):
                handled, _ = self.run_handler(rel, jsonl({"id": "x", "text": "user data"}))
                self.assertFalse(handled)

    def test_youtrack_children_need_youtrack_records(self):
        foreign = jsonl({"id": "c-1", "body": "comment of another tracker", "created": "2020-01-01T00:00:00Z"})
        for rel in ("issues/abc/comments.jsonl", "issues/abc/attachments.jsonl", "articles/abc/comments.jsonl",
                    "issues/abc/activities.jsonl", "users.jsonl"):
            with self.subTest(rel=rel):
                handled, facts = self.run_handler(rel, foreign)
                self.assertFalse(handled)
                self.assertTrue(facts.empty())
        handled, facts = self.run_handler("issues/2-1/activities.jsonl",
                                          jsonl({"$type": "CommentActivityItem", "id": "2-1.0-1"}))
        self.assertTrue(handled)
        self.assertTrue(facts.empty())

    def test_oversized_line_is_skipped(self):
        from token_counter.metadata import dataexporter

        post = MM_POSTS["ch-1"][0]
        content = jsonl(post) + jsonl({**post, "id": "big", "message": "x" * 200}) + jsonl(MM_POSTS["ch-1"][2])
        old = dataexporter._MAX_LINE
        dataexporter._MAX_LINE = len(jsonl(post)) + 20
        try:
            handled, facts = self.run_handler("posts.jsonl", content)
        finally:
            dataexporter._MAX_LINE = old
        self.assertTrue(handled)
        self.assertEqual(facts.value("message"), 2)

    def test_template_hides_ids_and_names(self):
        self.assertEqual(_template("boards/abc/cards/def/attachments/xyz/Plan.pdf"),
                         "boards/*/cards/*/attachments/*/*")
        self.assertEqual(_template("files/KEY/versions/v1.jsonl"), "files/*/versions/*.jsonl")
        self.assertEqual(_template("issues/2-15/comments/4-1/reactions.jsonl"), "issues/*/comments/*/reactions.jsonl")
        self.assertEqual(_template("spaces/12/icon"), "spaces/*/icon")


if __name__ == "__main__":
    unittest.main()
