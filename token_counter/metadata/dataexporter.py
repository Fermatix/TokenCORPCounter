"""Metadata of DataExporter archives: Jira, Mattermost, Confluence, Trello, YouTrack, Figma.

Every DataExporter run writes one ZIP with raw API objects as JSONL (one object per line)
and a report.json describing coverage and gaps. The same record is often written to several
files of one archive (an issue in issues.jsonl and in projects/<KEY>.jsonl, a post in
posts.jsonl and in channels/<id>/posts.jsonl, a page in three listings). Records with an ID
are therefore recorded with ``unique``; the creation date is taken from exactly one
canonical file per record, so ``dated_records`` is not inflated.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from itertools import chain
from typing import Callable, Iterator

from ..core import Source
from .facts import Facts

# Directories that only occur inside an export. A root file (issues.jsonl, posts.jsonl,
# report.json) may sit below wrapper folders, but never below one of these.
_EXPORT_DIRS = {
    "files", "attachments", "channels", "projects", "issues", "articles", "boards", "cards",
    "pages", "blogposts", "inventory", "spaces", "member", "workspaces", "folders", "teams",
    "admin", "versions", "footer-comments", "inline-comments", "comments", "links", "agiles",
    "users", "custom-content", "groups", "site",
}


def _root(rel: str, name: str) -> bool:
    if rel == name:
        return True
    if not rel.endswith("/" + name):
        return False
    return not any(part in _EXPORT_DIRS for part in rel[: -len(name) - 1].split("/"))


_MAX_LINE = 64 << 20  # one JSON Lines row; longer rows are skipped


def _records(src: Source) -> Iterator[dict]:
    """JSON objects of a JSONL file, read line by line; broken and oversized lines are skipped."""
    with src.open() as stream:
        while True:
            line = stream.readline(_MAX_LINE)
            if not line:
                return
            if len(line) == _MAX_LINE and not line.endswith(b"\n"):
                while (rest := stream.readline(_MAX_LINE)) and not rest.endswith(b"\n"):
                    pass
                continue
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                yield value


def _sniffed(src: Source, test: Callable[[dict], bool]) -> Iterator[dict] | None:
    """All records when the first one passes ``test``, otherwise None (not this format)."""
    records = _records(src)
    first = next(records, None)
    if first is None or not test(first):
        return None
    return chain([first], records)


def _measured(facts: Facts, platform: str, *entities: str) -> None:
    """Mark entities this format measures: the table then shows 0 instead of an empty cell."""
    for entity in entities:
        facts.count(platform, entity, 0)


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _record(facts: Facts, platform: str, entity: str, value, canonical: bool) -> None:
    """An entity with an ID is counted once; without an ID only in the canonical file."""
    if value is None or value == "" or isinstance(value, (dict, list, bool)):
        if canonical:
            facts.count(platform, entity)
    else:
        facts.unique(platform, entity, value)


# --------------------------------------------------------------------------- Jira

_JIRA_TASK = ("project", "task", "task_comment", "task_assignee", "task_author", "task_attachment")


def _jira_user(user) -> str | None:
    user = _dict(user)
    return user.get("accountId") or user.get("key") or user.get("name") or None


def _is_jira(record: dict) -> bool:
    return isinstance(record.get("fields"), dict) and bool(record.get("key") or record.get("id"))


def _jira_issues(records: Iterator[dict], facts: Facts, canonical: bool) -> None:
    p = "jira"
    _measured(facts, p, *_JIRA_TASK)
    for issue in records:
        fields = _dict(issue.get("fields"))
        if not fields:
            continue
        _record(facts, p, "task", issue.get("id") or issue.get("key"), canonical)
        project = _dict(fields.get("project"))
        facts.unique(p, "project", project.get("id") or project.get("key"))
        for role in ("reporter", "creator"):
            facts.unique(p, "task_author", _jira_user(fields.get(role)))
        assignee = _jira_user(fields.get("assignee"))
        facts.unique(p, "task_assignee", assignee)
        facts.unique(p, "task_author", assignee)
        for comment in _list(_dict(fields.get("comment")).get("comments")):
            if not isinstance(comment, dict):
                continue
            _record(facts, p, "task_comment", comment.get("id"), canonical)
            facts.unique(p, "task_author", _jira_user(comment.get("author")))
            if canonical:
                facts.created(comment.get("created"))
        for attachment in _list(fields.get("attachment")):
            if isinstance(attachment, dict):
                _record(facts, p, "task_attachment", attachment.get("id"), canonical)
        if canonical:
            facts.created(fields.get("created"))


# --------------------------------------------------------------------------- Mattermost

_MM_MESSAGES = ("channel", "message", "thread", "reply", "message_author", "message_file")


def _is_mm_post(record: dict) -> bool:
    return bool(record.get("id")) and "channel_id" in record and "create_at" in record


def _mm_posts(records: Iterator[dict], facts: Facts, canonical: bool) -> None:
    p = "mattermost"
    _measured(facts, p, *_MM_MESSAGES)
    for post in records:
        if str(post.get("type") or "").startswith("system_"):
            continue
        post_id = post.get("id")
        _record(facts, p, "message", post_id, canonical)
        facts.unique(p, "channel", post.get("channel_id"))
        facts.unique(p, "message_author", post.get("user_id"))
        root = post.get("root_id")
        if root:
            facts.unique(p, "thread", root)
            _record(facts, p, "reply", post_id, canonical)
        files = [*_list(post.get("file_ids")),
                 *(f.get("id") for f in _list(_dict(post.get("metadata")).get("files")) if isinstance(f, dict))]
        for file_id in dict.fromkeys(f for f in files if isinstance(f, str) and f):
            facts.unique(p, "message_file", file_id)
        if canonical:
            facts.created(post.get("create_at"))


# --------------------------------------------------------------------------- Confluence

_CONFLUENCE_DOCS = ("document", "doc_comment", "doc_author", "doc_attachment")


def _is_confluence_content(record: dict) -> bool:
    return bool(record.get("id")) and ("spaceId" in record or "version" in record or "title" in record)


def _is_confluence_comment(record: dict) -> bool:
    return bool(record.get("id")) and any(
        k in record for k in ("pageId", "blogPostId", "attachmentId", "customContentId", "parentCommentId", "version"))


def _is_confluence_attachment(record: dict) -> bool:
    return bool(record.get("id")) and any(
        k in record for k in ("mediaType", "fileId", "fileSize", "pageId", "blogPostId", "customContentId"))


def _confluence_documents(records, facts: Facts, canonical: bool) -> None:
    p = "confluence"
    _measured(facts, p, *_CONFLUENCE_DOCS)
    for page in records:
        facts.unique(p, "document", page.get("id"))
        facts.unique(p, "doc_author", page.get("authorId"))
        facts.unique(p, "doc_author", _dict(page.get("version")).get("authorId"))
        if canonical:
            facts.created(page.get("createdAt"))


def _confluence_comments(records, facts: Facts, canonical: bool) -> None:
    p = "confluence"
    _measured(facts, p, *_CONFLUENCE_DOCS)
    for comment in records:
        version = _dict(comment.get("version"))
        facts.unique(p, "doc_comment", comment.get("id"))
        facts.unique(p, "doc_author", comment.get("authorId") or version.get("authorId"))
        if canonical:
            # v2 comments have no creation time: the current version time equals it unless edited.
            facts.created(comment.get("createdAt") or version.get("createdAt"))


def _confluence_versions(records, facts: Facts) -> None:
    _measured(facts, "confluence", *_CONFLUENCE_DOCS)
    for version in records:
        facts.unique("confluence", "doc_author", version.get("authorId"))


def _confluence_attachments(records, facts: Facts) -> None:
    _measured(facts, "confluence", *_CONFLUENCE_DOCS)
    for attachment in records:
        facts.unique("confluence", "doc_attachment", attachment.get("id"))


# --------------------------------------------------------------------------- Trello

_TRELLO_TASK = ("project", "task", "task_comment", "task_assignee", "task_author", "task_attachment")
_TRELLO_ID = re.compile(r"[0-9a-fA-F]{24}")


def _trello_time(object_id) -> int | None:
    """Trello IDs are Mongo ObjectIds: the first 8 hex digits are the creation time in seconds."""
    if isinstance(object_id, str) and _TRELLO_ID.fullmatch(object_id):
        return int(object_id[:8], 16)
    return None


def _is_trello_card(record: dict) -> bool:
    return bool(record.get("id")) and "idBoard" in record


def _is_trello_action(record: dict) -> bool:
    return bool(record.get("id")) and "type" in record and "date" in record


def _trello_cards(records, facts: Facts, canonical: bool) -> None:
    p = "trello"
    _measured(facts, p, *_TRELLO_TASK)
    for card in records:
        _record(facts, p, "task", card.get("id"), canonical)
        facts.unique(p, "project", card.get("idBoard"))
        for member in _list(card.get("idMembers")):
            facts.unique(p, "task_assignee", member)
            facts.unique(p, "task_author", member)
        for attachment in _list(card.get("attachments")):
            if isinstance(attachment, dict):
                facts.unique(p, "task_attachment", attachment.get("id"))
        if canonical:
            facts.created(_trello_time(card.get("id")))


def _trello_attachments(records, facts: Facts) -> None:
    _measured(facts, "trello", *_TRELLO_TASK)
    for attachment in records:
        facts.unique("trello", "task_attachment", attachment.get("id"))


def _trello_actions(records, facts: Facts, canonical: bool) -> None:
    p = "trello"
    for action in records:
        kind = action.get("type")
        if kind == "commentCard":
            facts.unique(p, "task_comment", action.get("id"))
            facts.unique(p, "task_author", action.get("idMemberCreator"))
            if canonical:
                facts.created(action.get("date"))
        elif kind == "createCard":
            facts.unique(p, "task_author", action.get("idMemberCreator"))


# --------------------------------------------------------------------------- YouTrack

_YT_TASK = ("project", "task", "task_comment", "task_assignee", "task_author", "task_attachment")
_YT_DOCS = ("document", "doc_comment", "doc_author", "doc_attachment")
_YT_ASSIGNEE = {"assignee", "assignees", "исполнитель", "исполнители"}


def _yt_user(user) -> str | None:
    user = _dict(user)
    return user.get("id") or user.get("login") or None


_YT_ID = re.compile(r"\d+-\d+")  # YouTrack database IDs look like 2-15


def _yt_shape(record: dict) -> bool:
    value = record.get("id")
    return isinstance(value, str) and _YT_ID.fullmatch(value) is not None and "fields" not in record


def _is_youtrack(kind: str) -> Callable[[dict], bool]:
    def test(record: dict) -> bool:
        if not _yt_shape(record):
            return False
        if "$type" in record:
            return record["$type"] == kind
        return "idReadable" in record
    return test


def _is_youtrack_child(record: dict) -> bool:
    # YouTrack always returns $type; together with an N-N ID this rules out other trackers.
    return _yt_shape(record) and isinstance(record.get("$type"), str)


def _yt_issues(records, facts: Facts) -> None:
    p = "youtrack"
    _measured(facts, p, *_YT_TASK)
    for issue in records:
        facts.record(p, "task", issue.get("id") or issue.get("idReadable"))
        project = _dict(issue.get("project"))
        facts.unique(p, "project", project.get("id") or project.get("shortName"))
        facts.unique(p, "task_author", _yt_user(issue.get("reporter")))
        facts.created(issue.get("created"))


def _yt_comments(records, facts: Facts, platform_entities: tuple[str, str]) -> None:
    comment_entity, author_entity = platform_entities
    for comment in records:
        facts.record("youtrack", comment_entity, comment.get("id"))
        facts.unique("youtrack", author_entity, _yt_user(comment.get("author")))
        facts.created(comment.get("created"))


def _yt_attachments(records, facts: Facts, entity: str) -> None:
    for attachment in records:
        facts.record("youtrack", entity, attachment.get("id"))


def _yt_custom_fields(records, facts: Facts) -> None:
    for field in records:
        name = str(field.get("name") or _dict(_dict(field.get("projectCustomField")).get("field")).get("name") or "")
        if name.strip().lower() not in _YT_ASSIGNEE:
            continue
        value = field.get("value")
        for user in (value if isinstance(value, list) else [value]):
            user_id = _yt_user(user)
            facts.unique("youtrack", "task_assignee", user_id)
            facts.unique("youtrack", "task_author", user_id)


def _yt_articles(records, facts: Facts) -> None:
    p = "youtrack"
    _measured(facts, p, *_YT_DOCS)
    for article in records:
        facts.record(p, "document", article.get("id") or article.get("idReadable"))
        facts.unique(p, "doc_author", _yt_user(article.get("reporter")))
        facts.created(article.get("created"))


# --------------------------------------------------------------------------- Figma

_FIGMA_DOCS = ("document", "doc_comment", "doc_author")


def _figma_document(src: Source, key: str, facts: Facts) -> bool:
    # The document is one JSON line that can be hundreds of megabytes; only its head is read.
    head = src.head(1 << 16).lstrip()
    if not head.startswith(b"{") or b'"document"' not in head:
        return False
    _measured(facts, "figma", *_FIGMA_DOCS)
    facts.unique("figma", "document", key)
    return True


def _figma_meta(records, key: str, facts: Facts) -> None:
    _measured(facts, "figma", *_FIGMA_DOCS)
    facts.unique("figma", "document", key)
    for meta in records:
        file = _dict(meta.get("file")) or meta
        facts.unique("figma", "doc_author", _dict(file.get("creator")).get("id"))


def _figma_comments(records, key: str, facts: Facts) -> None:
    _measured(facts, "figma", *_FIGMA_DOCS)
    facts.unique("figma", "document", key)
    for comment in records:
        comment_id = comment.get("id")
        facts.record("figma", "doc_comment", f"{key}/{comment_id}" if comment_id else None)
        facts.unique("figma", "doc_author", _dict(comment.get("user")).get("id"))
        facts.created(comment.get("created_at"))


def _figma_versions(records, key: str, facts: Facts) -> None:
    _measured(facts, "figma", *_FIGMA_DOCS)
    facts.unique("figma", "document", key)
    oldest = None
    for version in records:
        facts.unique("figma", "doc_author", _dict(version.get("user")).get("id"))
        created = version.get("created_at")
        if isinstance(created, str) and (oldest is None or created < oldest):
            oldest = created
    # The file itself has no creation time in the API: its oldest version stands in for it.
    facts.created(oldest)


# --------------------------------------------------------------------------- report.json

_SERVICES = {"trello", "confluence", "youtrack", "figma"}
_REPORT_PLATFORMS = {"jira", "mattermost"}

# Fixed exporter disclaimers and recovered fallbacks: not gaps.
_NOTE_IGNORED = re.compile(
    r"^Trello exports are permission-limited|^Visible live data only|^Visibility is limited to the token|"
    r"^PNG: top-level objects|^Private plugin data and undiscovered|^Endpoints absent from this installation|"
    r"tried legacy (?:projects|project files)|omitted startingNumber")
# Notes repeating a resource that report.json already lists with status partial/unavailable.
_NOTE_RESOURCE = re.compile(
    r"(?:unavailable|partial) \(HTTP \d+\)|binary unavailable|binary transfer failed|transport rejected the binary|"
    r"binary omitted|download unavailable \(HTTP")
_NOTE_GAPS = [(re.compile(pattern, re.I), label) for pattern, label in (
    (r"binaries and space icons skipped|binary downloads disabled", "attachment binaries skipped by request"),
    (r"historical document downloads disabled", "historical versions skipped by request"),
    (r"1000-label limit", "labels capped at the API limit"),
    (r"missing or unsafe download filename", "attachment without a safe file name"),
    (r"no documented download route", "attachment version without a download route"),
    (r"no (?:dedicated )?detail reader", "content type without a detail reader"),
    (r"returned without a \S+ body", "version returned without a body"),
    (r"appeared twice while paging", "records shifted while paging"),
    (r"no download URL", "attachment without a download URL"),
    (r"attachment URL|attachment path|attachment outside|external attachment", "attachment URL rejected"),
    (r"full geometry rejected", "document saved without vector paths"),
    (r"could not render", "failed renders"),
)]
# Path segments that are followed by an ID in exporter layouts.
_ID_PARENTS = {
    "boards", "cards", "workspaces", "attachments", "pages", "blogposts", "footer-comments", "inline-comments",
    "spaces", "versions", "files", "issues", "articles", "comments", "links", "folders", "teams", "reactions",
    "custom-content", "groups", "whiteboards", "databases", "embeds", "png", "fills", "custom", "projects",
}
_ID_FILES = {"versions", "reactions", "custom"}  # parents of <id>.jsonl members


def _template(path: str) -> str:
    """Resource path without IDs and file names, e.g. boards/*/cards/*/actions.jsonl."""
    parts = path.split("/")
    out = []
    for index, part in enumerate(parts):
        parent = parts[index - 1] if index else ""
        if index < len(parts) - 1:
            generic = part.startswith("~") or re.search(r"\d", part) is not None or parent in _ID_PARENTS
            out.append("*" if generic else part)
        elif part.endswith(".jsonl"):
            stem = part[: -len(".jsonl")]
            generic = stem.startswith("~") or re.search(r"\d", stem) is not None or parent in _ID_FILES
            out.append("*.jsonl" if generic else part)
        else:  # a binary: its name is user data
            out.append(part if part in ("icon", "thumbnail") else "*")
    return "/".join(out)[:120]


def _parse_report(src: Source) -> dict | None:
    """Fields of a DataExporter report.json, streamed: the resources map can be very large."""
    import ijson

    info = {"findings": {}, "notes": [], "outcomes": Counter(), "gaps": Counter(), "resources": False,
            "interrupted": False, "collections": {}}
    current: str | None = None  # resource path being read
    status = http = None

    def flush() -> None:
        if current is not None and status in ("partial", "unavailable"):
            info["gaps"][(status, _template(current), http)] += 1

    try:
        with src.open() as stream:
            for prefix, event, value in ijson.parse(stream):
                if prefix == "resources":
                    if event == "start_map":
                        info["resources"] = True
                    elif event in ("map_key", "end_map"):
                        flush()
                        current = value if event == "map_key" else None
                        status = http = None
                elif current is not None and prefix == f"resources.{current}.status" and event == "string":
                    status = value
                    if current in _ROOT_COLLECTIONS:
                        info["collections"][current] = value
                elif current is not None and prefix == f"resources.{current}.http_status" and event == "number":
                    http = int(value)
                elif prefix in ("source", "schema_version", "mode", "outcome") and event in ("string", "number"):
                    info[prefix] = value
                elif prefix == "interrupted" and event == "start_map":
                    info["interrupted"] = True
                elif prefix.startswith("findings.") and event == "number":
                    info["findings"][prefix[len("findings."):]] = int(value)
                elif prefix == "notes.item" and event == "string":
                    info["notes"].append(value)
                elif prefix.startswith("resource_outcomes.") and event == "number":
                    info["outcomes"][prefix[len("resource_outcomes."):]] += int(value)
    except (ijson.JSONError, ValueError):
        return None
    return info


# Entities each platform measures. A report of a successful run marks them as measured, so an
# empty but read collection (a 0-byte issues.jsonl is never handed to a handler) shows 0, not empty.
_MEASURED = {
    "jira": _JIRA_TASK, "mattermost": _MM_MESSAGES, "confluence": _CONFLUENCE_DOCS, "trello": _TRELLO_TASK,
    "figma": _FIGMA_DOCS,
}
# YouTrack: root collections whose read status decides which entity group was measured.
_ROOT_COLLECTIONS = {"issues.jsonl": _YT_TASK, "articles.jsonl": _YT_DOCS}


def _report(src: Source, facts: Facts) -> bool:
    info = _parse_report(src)
    if info is None:
        return False
    source = str(info.get("source") or "").strip().lower()
    if source in _REPORT_PLATFORMS and "schema_version" in info:
        _measured(facts, source, *_MEASURED[source])
        _jm_report(source, info, facts)
        return True
    if source in _SERVICES and (info["resources"] or info["outcomes"]):
        if source == "youtrack":
            for path, status in info["collections"].items():
                if status in ("read", "partial"):
                    _measured(facts, source, *_ROOT_COLLECTIONS[path])
        else:
            _measured(facts, source, *_MEASURED[source])
        _service_report(source, info, facts)
        return True
    return False


def _jm_report(platform: str, info: dict, facts: Facts) -> None:
    mode = str(info.get("mode") or "").lower()
    if mode in ("quick", "full"):
        facts.modes.add(mode)
    outcome = info.get("outcome")
    if info["interrupted"] or outcome == "interrupted_partial_archive":
        facts.gap("export interrupted: partial archive")
    for key, number in info["findings"].items():
        facts.gap(f"{key.replace('_', ' ')}: {number}")
    if outcome == "review_gaps" and not info["findings"]:
        facts.gap("exporter reported gaps to review")
    if facts.partial:
        facts.reported(platform, "partial")
    elif outcome == "no_gaps_detected_in_requested_data":
        facts.reported(platform, "complete")
    else:
        # quick_export_not_rechecked (or an unknown outcome): nothing was verified.
        facts.reported(platform, "unchecked")


def _service_report(platform: str, info: dict, facts: Facts) -> None:
    gaps: Counter = info["gaps"]
    for (status, template, http), number in sorted(gaps.items(), key=lambda item: (-item[1], item[0][1])):
        text = f"{status}: {template}" + (f" (HTTP {http})" if http else "")
        facts.gap(text + (f" x{number}" if number > 1 else ""))
    if not info["resources"]:
        for status in ("partial", "unavailable"):
            if info["outcomes"].get(status):
                facts.gap(f"{status} resources: {info['outcomes'][status]}")
    labels: Counter = Counter()
    for note in info["notes"]:
        if _NOTE_IGNORED.search(note) or _NOTE_RESOURCE.search(note):
            continue
        label = next((label for pattern, label in _NOTE_GAPS if pattern.search(note)), "other exporter note")
        labels[label] += 1
    for label, number in labels.most_common():
        facts.gap(label + (f" x{number}" if number > 1 else ""))
    facts.reported(platform, "partial" if facts.partial else "complete")


# --------------------------------------------------------------------------- dispatch

_A = r"(?:^|/)"


def _re(pattern: str) -> re.Pattern:
    return re.compile(_A + pattern + "$")


_ISSUES_LINK = _re(r"links/[^/]+/issues\.jsonl")
_JIRA_PROJECT = _re(r"projects/[^/]+\.jsonl")
_MM_CHANNEL_POSTS = _re(r"channels/[^/]+/posts\.jsonl")
_CONF_LISTING = _re(r"(?:inventory|spaces/[^/]+)/(?:pages|blogposts)\.jsonl")
_CONF_DETAIL = _re(r"(?:pages|blogposts)/[^/]+/detail\.jsonl")
_CONF_VERSIONS = _re(r"(?:pages|blogposts|footer-comments|inline-comments)/[^/]+/versions\.jsonl")
_CONF_COMMENT_LIST = _re(r"(?:inventory|(?:pages|blogposts|attachments|custom-content)/[^/]+)/"
                         r"(?:footer|inline)-comments\.jsonl")
_CONF_COMMENT_CHILDREN = _re(r"(?:footer|inline)-comments/[^/]+/children\.jsonl")
_CONF_COMMENT_DETAIL = _re(r"(?:footer|inline)-comments/[^/]+/detail\.jsonl")
_CONF_ATTACH_LIST = _re(r"(?:inventory|(?:pages|blogposts|custom-content)/[^/]+)/attachments\.jsonl")
_CONF_ATTACH_DETAIL = _re(r"attachments/[^/]+/detail\.jsonl")
_TRELLO_CARDS = _re(r"boards/[^/]+/cards\.jsonl")
_TRELLO_CARD = _re(r"boards/[^/]+/cards/[^/]+/card\.jsonl")
_TRELLO_CARD_ATTACH = _re(r"boards/[^/]+/cards/[^/]+/attachments\.jsonl")
_TRELLO_CARD_ACTIONS = _re(r"boards/[^/]+/cards/[^/]+/actions\.jsonl")
_TRELLO_ACTIONS = _re(r"(?:boards/[^/]+|workspaces/[^/]+|member)/actions\.jsonl")
_YT_CHILD = _re(r"(issues|articles)/[^/]+/(comments|attachments|customFields)\.jsonl")
_FIGMA_FILE = _re(r"files/([^/]+)/(document|meta|comments|versions)\.jsonl")
_FIGMA_OTHER = _re(r"files/[^/]+/(?:renders|fills|components|component_sets|styles|dev_resources|"
                   r"variables/[^/]+|reactions/[^/]+|versions/[^/]+)\.jsonl")
# Other JSONL members of DataExporter layouts carry no table entities, or repeat recorded ones
# (old page versions, whiteboards, Mattermost edit history). They are claimed, so that no generic
# handler counts them as documents, messages or issues.
_CLAIMED = re.compile("|".join(_A + pattern for pattern in (
    r"inventory/", r"site/", r"member/", r"(?:files|channels)\.jsonl$", r"channels/[^/]+/",
    r"(?:pages|blogposts|footer-comments|inline-comments|attachments|custom-content|whiteboards|databases|"
    r"folders|embeds|spaces|groups|teams|workspaces|boards)/[^/]+/",
)))
# YouTrack layouts use generic names; they are claimed only when the content has a YouTrack $type.
_YT_CLAIMED = re.compile("|".join(_A + pattern for pattern in (
    r"(?:issues|articles|agiles|users|groups)/[^/]+/", r"admin/", r"articles/activities\.jsonl$", r"users/me\.jsonl$",
    r"(?:users|groups|roles|assignedRoles|permissions|issueLinkTypes|savedQueries|tags|agiles)\.jsonl$",
)))
# Attachments and other user files inside those layouts: their contents belong to other handlers.
_USER_FILES = re.compile(_A + r"(?:(?:attachments|issues|articles)/[^/]+/files/|cards/[^/]+/attachments/[^/]+/|"
                         r"member/assets/)")
_DUPLICATE_CSV = re.compile(_A + r"(?:issues|messages|projects/[^/]+)\.csv$")


def _with(records, function, *args) -> bool:
    if records is None:
        return False
    function(records, *args)
    return True


def handle(src: Source, rel: str, facts: Facts) -> bool:
    if src.ext not in (".jsonl", ".json", ".csv"):
        return False

    # --- report.json
    if _root(rel, "report.json"):
        return _report(src, facts)

    if src.ext == ".csv":
        # CSV twins of issues.jsonl / posts.jsonl: recognized, never parsed.
        if _DUPLICATE_CSV.search(rel):
            head = src.head(4096)
            return (b"key" in head and b"assignee_id" in head) or (b"channel_id" in head and b"root_id" in head)
        return False
    if src.ext != ".jsonl":
        return False

    # --- root collections shared by Jira and YouTrack: decided by content
    if _root(rel, "issues.jsonl") and not _ISSUES_LINK.search(rel):
        records = _records(src)
        first = next(records, None)
        if first is None:
            return False
        records = chain([first], records)
        if _is_jira(first):
            _jira_issues(records, facts, canonical=True)
            return True
        if _is_youtrack("Issue")(first):
            _yt_issues(records, facts)
            return True
        return False
    if _JIRA_PROJECT.search(rel) and "admin/projects" not in rel:
        return _with(_sniffed(src, _is_jira), _jira_issues, facts, False)

    # --- Mattermost
    if _root(rel, "posts.jsonl"):
        return _with(_sniffed(src, _is_mm_post), _mm_posts, facts, True)
    if _MM_CHANNEL_POSTS.search(rel):
        return _with(_sniffed(src, _is_mm_post), _mm_posts, facts, False)

    # --- YouTrack
    if _root(rel, "articles.jsonl"):
        return _with(_sniffed(src, _is_youtrack("Article")), _yt_articles, facts)
    match = _YT_CHILD.search(rel)
    if match:
        records = _sniffed(src, _is_youtrack_child)
        if records is None:
            return False
        root, child = match.groups()
        tracker = root == "issues"
        if child == "comments":
            _measured(facts, "youtrack", *(_YT_TASK if tracker else _YT_DOCS))
            _yt_comments(records, facts, ("task_comment", "task_author") if tracker else ("doc_comment", "doc_author"))
        elif child == "attachments":
            _measured(facts, "youtrack", *(_YT_TASK if tracker else _YT_DOCS))
            _yt_attachments(records, facts, "task_attachment" if tracker else "doc_attachment")
        elif tracker:
            _yt_custom_fields(records, facts)
        else:
            return False
        return True

    # --- Confluence
    if _CONF_LISTING.search(rel):
        return _with(_sniffed(src, _is_confluence_content), _confluence_documents, facts, False)
    if _CONF_DETAIL.search(rel):
        return _with(_sniffed(src, _is_confluence_content), _confluence_documents, facts, True)
    if _CONF_VERSIONS.search(rel):
        return _with(_sniffed(src, lambda r: "number" in r), _confluence_versions, facts)
    if _CONF_COMMENT_LIST.search(rel) or _CONF_COMMENT_CHILDREN.search(rel):
        return _with(_sniffed(src, _is_confluence_comment), _confluence_comments, facts, False)
    if _CONF_COMMENT_DETAIL.search(rel):
        return _with(_sniffed(src, _is_confluence_comment), _confluence_comments, facts, True)
    if _CONF_ATTACH_LIST.search(rel) or _CONF_ATTACH_DETAIL.search(rel):
        return _with(_sniffed(src, _is_confluence_attachment), _confluence_attachments, facts)

    # --- Trello
    if _TRELLO_CARDS.search(rel):
        return _with(_sniffed(src, _is_trello_card), _trello_cards, facts, True)
    if _TRELLO_CARD.search(rel):
        return _with(_sniffed(src, _is_trello_card), _trello_cards, facts, False)
    if _TRELLO_CARD_ATTACH.search(rel):
        return _with(_sniffed(src, lambda r: bool(r.get("id"))), _trello_attachments, facts)
    if _TRELLO_CARD_ACTIONS.search(rel):
        return _with(_sniffed(src, _is_trello_action), _trello_actions, facts, True)
    if _TRELLO_ACTIONS.search(rel):
        return _with(_sniffed(src, _is_trello_action), _trello_actions, facts, False)

    # --- Figma
    match = _FIGMA_FILE.search(rel)
    if match:
        key, name = match.groups()
        if name == "document":
            return _figma_document(src, key, facts)
        test = {"meta": lambda r: "file" in r or "name" in r,
                "comments": lambda r: bool(r.get("id")) and ("message" in r or "created_at" in r),
                "versions": lambda r: bool(r.get("id")) and "created_at" in r}[name]
        function = {"meta": _figma_meta, "comments": _figma_comments, "versions": _figma_versions}[name]
        return _with(_sniffed(src, test), function, key, facts)
    if _FIGMA_OTHER.search(rel):
        return True

    # --- claimed members without entities
    if _USER_FILES.search(rel):
        return False
    if _CLAIMED.search(rel):
        return True
    if _YT_CLAIMED.search(rel):
        first = next(_records(src), None)
        return first is not None and isinstance(first.get("$type"), str)
    return False


HANDLERS: list = [handle]
