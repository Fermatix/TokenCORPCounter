"""Contract of the metadata table: corp-metadata-report/1.

One row per source (a folder or file directly inside --path; an archive is one source).
An empty cell means "not measured"; 0 is a measured zero.
"""

from __future__ import annotations

SCHEMA = "corp-metadata-report/1"

# Platform -> data type shown in the table.
DATA_TYPES = {
    "slack": "Messenger", "telegram": "Messenger", "discord": "Messenger", "mattermost": "Messenger",
    "jira": "Task tracker", "youtrack": "Task tracker", "trello": "Task tracker", "redmine": "Task tracker",
    "confluence": "Wiki", "notion": "Wiki", "figma": "Design",
    "email": "Email", "close": "CRM", "intercom": "Support", "linkedin": "Messenger",
}

# (key, label, unit, group, definition). Order is the column order of the table.
COLUMNS: list[tuple[str, str, str, str, str]] = [
    ("source", "Source", "text", "identity",
     "A folder or file directly inside --path; an archive in the root is one source. "
     "With --metadata-depth N, folders and archives N levels deep."),
    ("platforms", "Platforms", "text", "identity",
     "Recognized export formats, comma separated. Empty: only files, no recognized records."),
    ("data_type", "Data type", "text", "identity",
     "Messenger, Task tracker, Wiki, Design, Email, CRM, Support from the recognized platforms; without "
     "recognized records, from file types: Documents, Calls & meetings or Files."),
    ("detected_by", "Detected by", "text", "identity",
     "records: export format recognized from its records; file types: from the kinds of files; source name: "
     "a folder named like calls, meetings or transcripts without recognized records."),
    ("stage", "Stage", "text", "identity",
     "--stage given at run time: original or anonymized. Empty when not given."),
    ("export_status", "Export status", "text", "identity",
     "partial: an exporter reported gaps; complete: every recognized export reported none; "
     "empty: no exporter report, or a report that does not state completeness (for example a quick export)."),
    ("export_mode", "Export mode", "text", "identity", "Exporter mode such as quick or full, when reported."),
    ("export_notes", "Export gaps", "text", "identity",
     "Unique gaps reported by the exporter, kept in full. XLSX cells exceeding the format's length limit "
     "refer to the full metadata JSON beside the report."),
    ("clean_tokens_with_attachments", "Clean tokens incl. attachments", "tokens", "volume",
     "Same as clean_with_attachments on the sources sheet."),
    ("raw_tokens_with_attachments", "Raw tokens incl. attachments", "tokens", "volume",
     "Same as dirty_with_attachments on the sources sheet."),
    ("clean_base_tokens", "Clean base tokens", "tokens", "volume",
     "Clean text tokens of main-content files, attachments by the metadata rule and byte-identical "
     "copies within the source excluded."),
    ("raw_base_tokens", "Raw base tokens", "tokens", "volume",
     "Full text tokens of main-content files, attachments by the metadata rule excluded."),
    ("base_characters", "Base characters", "chars", "volume",
     "Characters of the full extracted text of main-content files."),
    ("tokenizer", "Tokenizer", "text", "volume", "Tokenizer of all token columns."),
    ("total_bytes", "Total bytes", "bytes", "volume", "Bytes of all file rows; GiB = bytes / 2^30."),
    ("base_files", "Files excl. attachments", "count", "volume", "File rows classified as main content."),
    ("attachment_files", "Attachment files", "count", "volume",
     "File rows classified as attachments: attachment folders and exporter attachment paths, "
     "e-mail attachments, standalone images, media and opaque binaries."),
    ("base_bytes", "Base bytes", "bytes", "volume", "Bytes of main-content files."),
    ("attachment_bytes", "Attachment bytes", "bytes", "volume", "Bytes of attachment files."),
    ("read_errors", "Read errors", "count", "volume", "Files whose contents could not be read."),
    ("metadata_errors", "Metadata errors", "count", "volume",
     "Files of a recognized format whose records could not be parsed; their records are missing."),
    ("languages", "Languages", "text", "volume",
     "Language shares of clean letters, at least 1%, for example 'RU 61%, EN 38%'."),
    ("start_date", "Start date", "date", "period",
     "Earliest creation date of recognized records (messages, issues, comments, pages, e-mails); "
     "UTC when the time zone is known, otherwise as written."),
    ("end_date", "End date", "date", "period", "Latest creation date of recognized records."),
    ("dated_records", "Dated records", "count", "period", "Recognized records with a valid creation date; a record repeated in several files counts each time."),
    ("undated_records", "Undated records", "count", "period",
     "Recognized records without a valid creation date."),
    ("chats", "Chats or channels", "count", "messengers",
     "Distinct channels or chats with at least one recognized message."),
    ("messages", "Messages", "count", "messengers", "Distinct messages, replies included."),
    ("threads", "Threads", "count", "messengers",
     "Distinct messages that received a reply: thread roots in Slack and Mattermost, "
     "replied-to messages in Telegram and Discord (a reply chain is not followed to its root)."),
    ("replies", "Replies", "count", "messengers", "Messages that answer a thread root or another message."),
    ("message_participants", "Messenger participants", "count", "messengers",
     "Distinct message author IDs; empty when more than one chat platform is present."),
    ("message_attachments", "Message attachments", "count", "messengers",
     "File references in messages, not the number of downloaded files."),
    ("projects", "Projects", "count", "task_trackers", "Distinct projects or boards with at least one task."),
    ("tasks", "Tasks", "count", "task_trackers", "Distinct issues or cards."),
    ("task_comments", "Task comments", "count", "task_trackers", "Distinct comments on issues or cards."),
    ("task_assignees", "Task assignees", "count", "task_trackers",
     "Distinct assignee IDs; empty when more than one tracker is present."),
    ("task_participants", "Task participants", "count", "task_trackers",
     "Distinct reporter, assignee and comment author IDs; empty when more than one tracker is present."),
    ("task_attachments", "Task attachments", "count", "task_trackers",
     "Attachment records of issues or cards."),
    ("documents", "Documents", "count", "documents",
     "Distinct wiki pages, blog posts and design files; plain document files are not records."),
    ("document_files", "Document files", "count", "documents",
     "Files of document types: Word, PDF, presentations, spreadsheets, Markdown; measured for every source."),
    ("doc_comments", "Document comments", "count", "documents", "Distinct comments on pages or design files."),
    ("doc_participants", "Document participants", "count", "documents",
     "Distinct page, comment and version author IDs; empty when more than one platform is present."),
    ("doc_attachments", "Document attachments", "count", "documents", "Attachment records of pages."),
    ("emails", "E-mails", "count", "email", "Distinct e-mail messages (by Message-ID when present)."),
    ("email_attachments", "E-mail attachments", "count", "email", "Non-inline attachments of e-mail messages."),
    ("conversations", "Conversations or tickets", "count", "crm_support",
     "Distinct support conversations or tickets."),
    ("crm_leads", "CRM leads", "count", "crm_support", "Distinct CRM leads."),
    ("crm_contacts", "CRM contacts", "count", "crm_support", "Distinct CRM contacts."),
    ("crm_activities", "CRM activities", "count", "crm_support", "Distinct CRM activities linked to leads."),
    ("media_files", "Audio and video files", "count", "calls", "Audio and video file rows, not calls."),
    ("media_seconds", "Audio and video seconds", "seconds", "calls",
     "Duration of audio and video from container headers, estimated from size when missing."),
    ("media_speech_tokens", "Speech tokens", "tokens", "calls",
     "Estimated speech tokens of audio and video (media_speech_tokens of the sources sheet); "
     "not included in the other token columns."),
]
KEYS = [c[0] for c in COLUMNS]

# Report categories that count as document files.
DOCUMENT_CATEGORIES = {"document", "pdf", "presentation", "table", "markdown"}

# Readable views of the table, one sheet each: data types shown there and their columns.
# A source appears in every view of its data types, or where it has a nonzero value of the view's own
# metrics (identity, period and volume columns do not count).
_PERIOD = ["start_date", "end_date"]
VIEWS: dict[str, tuple[set[str] | None, list[str]]] = {
    "Datasets": (None, ["source", "data_type", "detected_by", "platforms", "export_status",
                        "clean_tokens_with_attachments", "raw_tokens_with_attachments", "clean_base_tokens",
                        "raw_base_tokens", "total_bytes", "base_files", "attachment_files", "base_bytes",
                        "attachment_bytes", *_PERIOD, "languages", "read_errors", "metadata_errors"]),
    "Messengers": ({"Messenger"}, ["source", "platforms", "chats", "messages", "threads", "replies",
                                   "message_participants", "message_attachments", *_PERIOD]),
    "Task trackers": ({"Task tracker"}, ["source", "platforms", "projects", "tasks", "task_comments",
                                         "task_assignees", "task_participants", "task_attachments", *_PERIOD]),
    "Documents & Wikis": ({"Wiki", "Design", "Documents"}, ["source", "platforms", "documents", "document_files",
                                                             "doc_comments", "doc_participants", "doc_attachments",
                                                             *_PERIOD]),
    "Email": ({"Email"}, ["source", "emails", "email_attachments", *_PERIOD]),
    "CRM & Support": ({"CRM", "Support"}, ["source", "platforms", "conversations", "crm_leads", "crm_contacts",
                                            "crm_activities", *_PERIOD]),
    "Calls & meetings": ({"Calls & meetings"}, ["source", "detected_by", "base_files", "attachment_files", "media_files",
                                                "media_seconds", "media_speech_tokens", "clean_tokens_with_attachments",
                                                "raw_tokens_with_attachments", "total_bytes"]),
}
_GENERAL = {"source", "platforms", "data_type", "detected_by", "export_status", *_PERIOD, "document_files",
            "base_files", "attachment_files", "clean_tokens_with_attachments", "raw_tokens_with_attachments",
            "total_bytes"}


def print_views(rows: list[dict], columns: list[dict], top: int = 25) -> None:
    """Console summary: the metrics of each data type for its sources."""
    labels = {c["key"]: c["label"] for c in columns}
    for name in VIEWS:
        if name == "Datasets":
            continue
        picked = view_rows(name, rows)
        if not picked:
            continue
        print(f"\n{name}:")
        for r in picked[:top]:
            values = ", ".join(f"{labels[k]} {r[k]:,}" if isinstance(r[k], int) else f"{labels[k]} {r[k]}"
                               for k in VIEWS[name][1][1:] if r[k] not in (None, ""))
            print(f"  {r['source'][-60:]}: {values or 'no measured values'}")


def view_rows(name: str, rows: list[dict]) -> list[dict]:
    types, columns = VIEWS[name]
    if types is None:
        return [{k: r[k] for k in columns} for r in rows]
    own = [k for k in columns if k not in _GENERAL]
    picked = []
    for r in rows:
        kinds = {t.strip() for t in (r.get("data_type") or "").split(",")}
        if kinds & types or any(r.get(k) for k in own):
            picked.append({k: r[k] for k in columns})
    return picked
DEFINITIONS = {c[0]: c[4] for c in COLUMNS}

# Table column -> (entity, people). People are distinct IDs and are never added across platforms.
ENTITY_COLUMNS: dict[str, tuple[str, bool]] = {
    "chats": ("channel", False),
    "messages": ("message", False),
    "threads": ("thread", False),
    "replies": ("reply", False),
    "message_participants": ("message_author", True),
    "message_attachments": ("message_file", False),
    "projects": ("project", False),
    "tasks": ("task", False),
    "task_comments": ("task_comment", False),
    "task_assignees": ("task_assignee", True),
    "task_participants": ("task_author", True),
    "task_attachments": ("task_attachment", False),
    "documents": ("document", False),
    "doc_comments": ("doc_comment", False),
    "doc_participants": ("doc_author", True),
    "doc_attachments": ("doc_attachment", False),
    "emails": ("email", False),
    "email_attachments": ("email_attachment", False),
    "conversations": ("conversation", False),
    "crm_leads": ("lead", False),
    "crm_contacts": ("contact", False),
    "crm_activities": ("crm_activity", False),
}
