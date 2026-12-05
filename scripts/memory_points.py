"""What a memory looks like in Qdrant: its point id, payload, and payload indexes.

scripts/embed.py and the server both build points with these, so a point means
the same thing whichever of them wrote it. Standard library only.
"""

import uuid

KEYWORD_FIELDS = (
    "document_id",
    "repo",
    "tool",
    "session_id",
    "kind",
    "domain",
    "commit",
    "commits",
    "org",
    "team",
    "person",
    "record",
    "subject",
    "alarm",
    "look_at",
    "supersedes",
    "superseded_by",
    "updates",
)

# Conservative character window to stay safely inside bge-small-en-v1.5's 512-token
# limit even for dense code, identifiers, and paths.
CHUNK_MAX_CHARS = 1500
CHUNK_OVERLAP_CHARS = 200

# Every payload index a collection gets: field name -> Qdrant field schema.
PAYLOAD_INDEXES = {
    **{name: "keyword" for name in KEYWORD_FIELDS},
    "pull_request": "integer",
    "occurred_at": "datetime",
}

OPTIONAL_FIELDS = (
    "record",
    "subject",
    "alarm",
    "look_at",
    "supersedes",
    "superseded_by",
    "updates",
)


def chunk_text(text, max_chars=CHUNK_MAX_CHARS, overlap=CHUNK_OVERLAP_CHARS):
    """Split long notes into overlapping passages for embedding.

    Short notes (<= max_chars) stay one chunk unchanged. Longer notes break on
    paragraph boundaries, then newlines, then whitespace, keeping `overlap`
    trailing characters so phrases across chunk edges remain searchable.
    """
    value = text or ""
    if len(value) <= max_chars or max_chars <= 0:
        return [value]
    step_overlap = max(0, min(overlap, max_chars // 2))
    chunks = []
    start = 0
    length = len(value)
    while start < length:
        if length - start <= max_chars:
            tail = value[start:].strip()
            if tail or not chunks:
                chunks.append(tail or value[start:])
            break
        window_end = start + max_chars
        min_break = start + max_chars // 2
        cut = -1
        for sep in ("\n\n", "\n", " "):
            pos = value.rfind(sep, min_break, window_end)
            if pos != -1:
                cut = pos + len(sep)
                break
        if cut == -1:
            cut = window_end
        piece = value[start:cut].strip()
        if piece:
            chunks.append(piece)
        next_start = max(cut - step_overlap, start + 1)
        if next_start > start and next_start < cut and step_overlap > 0:
            # Prefer starting the overlapping chunk on a word boundary.
            ws = value.find(" ", next_start, cut)
            if ws != -1 and ws + 1 < cut:
                next_start = ws + 1
        start = next_start
    return chunks or [value]


def point_id(document_id, chunk_index=0):
    suffix = "" if chunk_index == 0 else f"#chunk:{chunk_index}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"agent-memory:{document_id}{suffix}"))


def payload_for(document, model_name, revision, provider=None, chunk_index=0, chunk_count=1, chunk_text_value=None):
    """The payload of one memory's point. provider is added when given."""
    payload = {
        "document_id": document["id"],
        "kind": document["kind"],
        "domain": document["domain"],
        "repo": document["repo"],
        "tool": document["tool"],
        "session_id": document["session_id"],
        "commit": document.get("commit") or "",
        "commits": list(document.get("commits") or []),
        "text": document["text"] if chunk_text_value is None else chunk_text_value,
        "chunk_index": chunk_index,
        "chunk_count": chunk_count,
        "org": document.get("org") or "",
        "team": document.get("team") or "",
        "person": document.get("person") or "",
        "embedding_model": model_name,
        "embedding_revision": revision,
    }
    if provider:
        payload["embedding_provider"] = provider
    pull_request = document.get("pull_request")
    if isinstance(pull_request, int):
        payload["pull_request"] = pull_request
    occurred = document.get("occurred_at")
    if isinstance(occurred, str) and occurred.strip():
        payload["occurred_at"] = occurred.strip()
    for optional in OPTIONAL_FIELDS:
        val = document.get(optional)
        if val:
            payload[optional] = val
    return payload
