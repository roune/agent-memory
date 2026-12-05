"""The read-only MCP tools at /mcp: search, get and list. Reshaped from the stdio branch (16a1f2c).

search embeds the question with the server's embedder and queries the active
collection, then reads each hit back from memories.sqlite. get and list read
memories.sqlite only. None of them writes, and there is no write tool: writes
go through the /v1 API, which only the review flow calls.

Superseded memories are returned like any other, with superseded_by naming
the newer one. Nothing is hidden: a supersede may come from another org, so
the reader sees both notes and decides. When search finds both sides of a
supersede, the old one moves down to just after the newer one, so the newer
note is read first (supersedes_first).

Everything above build_server() is standard library, so the plain python3
suite tests it. build_server() needs the server extra.
"""

import logging

from embedder import EmbedderError
from store_core import StoreError, supersedes_first

from agent_memory_server import rules
from agent_memory_server.qdrant import QdrantError, QdrantUnavailable

log = logging.getLogger("agent_memory_server")

FILTER_KEYS = ("repo", "domain", "kind", "org", "team", "person")
SEARCH_LIMIT = (10, 50)
LIST_LIMIT = (20, 100)
MAX_OFFSET = 2**62
MAX_QUERY = 2000
RRF_K = 60

INSTRUCTIONS = """\
Approved memories from past coding sessions and git history: what changed and why
(kind change), what was learned (learning), and what was decided (decision), in the
domains code, architecture, and operations. Each memory names its repo as a remote id
such as github.com/owner/name, and the person, org, and team that approved it.

Use search for a question in words. Pass repo to stay inside one repository.
Use get to read one memory by document_id. Use list to browse by repo and time.

A memory with superseded_by has a newer one that replaces it; get that id too and
read both. The newer one may come from another org or team. A memory with supersedes
names the one it replaces.

A change memory points at its commits and pull request; read the diff with
`git show --stat <sha>` or `gh pr view <number>` in that repository. A commit can be
missing after a squash merge, so check with `git cat-file -e <sha>` first."""


class QueryError(Exception):
    """A tool call that can't be answered. Its text goes back to the caller."""


class QueryRefused(QueryError):
    """The caller asked for something that can't be answered: a 400 on /v1/search."""


class QueryUnavailable(QueryError):
    """The server can't answer right now (Qdrant, the embedder, the store): a 503 on /v1/search."""


def _optional(value):
    """None for a missing or blank argument, else the stripped text."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def clamp_limit(limit, bounds):
    default, maximum = bounds
    if limit is None or limit == "":
        return default
    if isinstance(limit, bool):
        raise QueryRefused(f"limit must be a whole number, not {limit!r}")
    try:
        number = int(limit)
    except (TypeError, ValueError, OverflowError):
        raise QueryRefused(f"limit must be a whole number, not {limit!r}") from None
    return min(max(number, 1), maximum)


def filters_from(**given):
    """The non-blank filters, in FILTER_KEYS order."""
    unknown = sorted(set(given) - set(FILTER_KEYS))
    if unknown:
        raise QueryRefused(f"unknown filter: {', '.join(unknown)}")
    return {key: text for key in FILTER_KEYS if (text := _optional(given.get(key))) is not None}


def qdrant_filter(filters):
    """A Qdrant filter on the keyword payload indexes, or None when unfiltered."""
    if not filters:
        return None
    return {"must": [{"key": key, "match": {"value": value}} for key, value in filters.items()]}


def search_body(vector, filters, limit):
    body = {
        "query": list(vector),
        "limit": limit,
        "with_payload": ["document_id"],
        "with_vector": False,
    }
    flt = qdrant_filter(filters)
    if flt:
        body["filter"] = flt
    return body


def clamp_offset(offset):
    """A whole number of rows to skip, 0 when missing. Out of range is refused, not clamped.

    MAX_OFFSET keeps offset + limit inside SQLite's 64-bit integer, which
    would otherwise raise OverflowError past the tool's error handling.
    """
    if offset is None or offset == "":
        return 0
    if isinstance(offset, bool) or (isinstance(offset, float) and not offset.is_integer()):
        raise QueryRefused(f"offset must be a whole number, not {offset!r}")
    try:
        number = int(offset)
    except (TypeError, ValueError, OverflowError):
        raise QueryRefused(f"offset must be a whole number, not {offset!r}") from None
    if not 0 <= number <= MAX_OFFSET:
        raise QueryRefused(f"offset must be from 0 to {MAX_OFFSET}, not {number}")
    return number


def _dense_document_ids(points):
    """Deduplicate chunk points by document_id, keeping each document's highest cosine score."""
    best = {}
    for point in points:
        document_id = (point.get("payload") or {}).get("document_id")
        if not document_id:
            continue
        score = float(point.get("score") or 0.0)
        if document_id not in best or score > best[document_id]:
            best[document_id] = score
    return [doc_id for doc_id, _score in sorted(best.items(), key=lambda item: item[1], reverse=True)]


def _rrf_fuse(dense_ids, fts_ids, k=RRF_K):
    """Fuse dense and FTS5 ranked document_id lists with Reciprocal Rank Fusion."""
    dense_rank = {doc_id: rank for rank, doc_id in enumerate(dense_ids, start=1)}
    fts_rank = {doc_id: rank for rank, doc_id in enumerate(fts_ids, start=1)}
    scores = {}
    for doc_id in dict.fromkeys([*dense_ids, *fts_ids]):
        score = 0.0
        if doc_id in dense_rank:
            score += 1.0 / (k + dense_rank[doc_id])
        if doc_id in fts_rank:
            score += 1.0 / (k + fts_rank[doc_id])
        scores[doc_id] = round(score, 6)
    ordered = sorted(
        scores,
        key=lambda doc_id: (
            -scores[doc_id],
            dense_rank.get(doc_id, len(dense_ids) + 1),
            fts_rank.get(doc_id, len(fts_ids) + 1),
        ),
    )
    return [(doc_id, scores[doc_id]) for doc_id in ordered]


def search(store, embedding, query, limit=None, fts_fallback=True, **given):
    """Hybrid semantic + FTS5 search fused with RRF. Hits come back in get's shape, plus score.

    When Qdrant or the embedder is unavailable and fts_fallback is True (the default),
    returns SQLite FTS5 lexical hits with search_mode='fts_fallback' and a notice.
    When fts_fallback is False, raises QueryUnavailable instead.
    """
    text = _optional(query)
    if text is None:
        raise QueryRefused("query is blank")
    if len(text) > MAX_QUERY:
        raise QueryRefused(f"query is longer than {MAX_QUERY} characters")
    size = clamp_limit(limit, SEARCH_LIMIT)
    filters = filters_from(**given)
    candidate_limit = min(max(size * 4, 40), 200)

    try:
        fts_ids = store.search_fts(text, limit=candidate_limit, **filters)
    except StoreError as error:
        raise QueryUnavailable(str(error)) from None

    dense_ids = None
    fallback_reason = None
    if embedding.state == "mismatch":
        fallback_reason = f"search is off until the embedder is fixed: {embedding.error}"
    else:
        try:
            vector = embedding.embed_query(text)
        except EmbedderError as error:
            fallback_reason = f"the query could not be embedded: {error}"
        else:
            try:
                points = embedding.qdrant.query(embedding.collection, search_body(vector, filters, candidate_limit))
            except QdrantUnavailable as error:
                fallback_reason = f"{error}. get and list still work."
            except QdrantError as error:
                log.warning("search failed: %s", error)
                fallback_reason = f"search failed: {error}"
            else:
                if points is None:
                    fallback_reason = (
                        f"collection {embedding.collection} is not in Qdrant yet; the server creates it when "
                        "Qdrant answers. get and list still work."
                    )
                else:
                    dense_ids = _dense_document_ids(points)

    if fallback_reason is not None:
        if not fts_fallback:
            raise QueryUnavailable(fallback_reason)
        ranked = [(doc_id, round(1.0 / (RRF_K + rank), 6)) for rank, doc_id in enumerate(fts_ids, start=1)]
        search_mode = "fts_fallback"
        notice = f"Semantic search is unavailable ({fallback_reason}); showing keyword (FTS5) results only."
    else:
        ranked = _rrf_fuse(dense_ids, fts_ids)
        search_mode = "hybrid"
        notice = None

    try:
        rows = store.memories_by_ids([doc_id for doc_id, _score in ranked])
        waiting = store.count_pending(embedding.collection)
    except StoreError as error:
        raise QueryUnavailable(str(error)) from None

    results = [{**rows[doc_id], "score": score} for doc_id, score in ranked if doc_id in rows][:size]
    answer = {
        "query": text,
        "filter": filters,
        "results": supersedes_first(results),
        "not_yet_searchable": waiting,
        "search_mode": search_mode,
    }
    if notice:
        answer["notice"] = notice
    return answer


def get(store, document_id):
    wanted = _optional(document_id)
    if wanted is None:
        raise QueryError("document_id is blank")
    try:
        found = store.get_memory(wanted)
    except (StoreError, ValueError) as error:
        raise QueryError(str(error)) from None
    if found is None:
        raise QueryError(f"no approved memory {wanted}")
    return found


def list_memories(store, since=None, until=None, limit=None, offset=None, **given):
    """Metadata query, newest occurred_at first. No ranking.

    filter echoes every filter that applied, since and until as the UTC bounds
    compared. limit is the page size used, after clamping. next_offset is the
    offset of the next page, or None when this page is the last one.
    """
    filters = filters_from(**given)
    try:
        bounds = {"since": rules.time_filter(since, "since"), "until": rules.time_filter(until, "until")}
    except ValueError as error:
        raise QueryError(str(error)) from None
    size = clamp_limit(limit, LIST_LIMIT)
    skip = clamp_offset(offset)
    try:
        hits = store.query_memories(**filters, **bounds, limit=size, offset=skip)
        # A full page may be the last one: look one row further.
        more = len(hits) == size and bool(store.query_memories(**filters, **bounds, limit=1, offset=skip + size))
    except (StoreError, ValueError) as error:
        raise QueryError(str(error)) from None
    echoed = {**filters, **{name: bound for name, bound in bounds.items() if bound is not None}}
    return {
        "filter": echoed,
        "limit": size,
        "offset": skip,
        "memories": hits,
        "next_offset": skip + size if more else None,
    }


FILTER_HELP = (
    "repo is a remote id such as github.com/owner/name. kind is change, learning or decision. "
    "domain is code, architecture or operations. org, team and person match who approved it."
)


def build_server(store, embedding, fts_fallback=True):
    """The MCP server with the three tools. Needs the server extra."""
    from typing import Any

    import anyio
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    # subscriptions=False: the tools are read-only and fixed, so there is nothing
    # to notify. The SDK's default subscriptions/listen stream stays open until
    # the client leaves, and on SIGTERM uvicorn waits for it before anything else.
    server = MCPServer("agent-memory", instructions=INSTRUCTIONS, subscriptions=False)
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

    async def answer(work, *args, **kwargs):
        # SQLite, the model and Qdrant all block, so they run off the event loop.
        try:
            return await anyio.to_thread.run_sync(lambda: work(*args, **kwargs))
        except QueryError as error:
            raise ToolError(str(error)) from None

    @server.tool(
        name="search",
        description=(
            "Hybrid semantic and keyword (FTS5) search over approved memories, fused with Reciprocal "
            "Rank Fusion, best match first. Each hit has document_id, score, text, kind, domain, repo, "
            "commits, pull_request, occurred_at, person, org and team, and superseded_by or supersedes "
            "when set. When a hit and the memory that supersedes it are both found, the superseded one "
            "never comes first: if it scored higher, it moves down to just after the newer one. Both "
            "are returned. " + FILTER_HELP
        ),
        annotations=read_only,
    )
    async def search_tool(
        query: str,
        repo: str | None = None,
        domain: str | None = None,
        kind: str | None = None,
        org: str | None = None,
        team: str | None = None,
        person: str | None = None,
        limit: int = SEARCH_LIMIT[0],
    ) -> dict[str, Any]:
        return await answer(
            search, store, embedding, query, limit=limit, fts_fallback=fts_fallback,
            repo=repo, domain=domain, kind=kind, org=org, team=team, person=person,
        )

    @server.tool(
        name="get",
        description="Read one approved memory by document_id, with its commits.",
        annotations=read_only,
    )
    async def get_tool(document_id: str) -> dict[str, Any]:
        return await answer(get, store, document_id)

    @server.tool(
        name="list",
        description=(
            "List approved memories by metadata, newest first. No semantic ranking. since and "
            "until are ISO-8601 times with a zone, such as 2026-08-01T00:00:00+00:00, or a date "
            "such as 2026-08-01 (midnight UTC). limit is the page size (at most 100; the result "
            "says the one used) and offset "
            "skips that many rows; pass next_offset back as offset for the next page, and stop "
            "when it is null. A memory approved while you page shifts later rows down, so a page "
            "can repeat a row from the one before. filter echoes the filters that applied, since "
            "and until in UTC. "
            + FILTER_HELP
        ),
        annotations=read_only,
    )
    async def list_tool(
        repo: str | None = None,
        domain: str | None = None,
        kind: str | None = None,
        org: str | None = None,
        team: str | None = None,
        person: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = LIST_LIMIT[0],
        offset: int = 0,
    ) -> dict[str, Any]:
        return await answer(
            list_memories, store, since=since, until=until, limit=limit, offset=offset,
            repo=repo, domain=domain, kind=kind, org=org, team=team, person=person,
        )

    return server
