"""MongoDB database tools for MCP."""

import asyncio
import json
from typing import Any

import pymongo
from mcp.server.mcpserver import MCPServer
from mcp_policy_guard import UNDETERMINED, Guard, PolicyDenied, Resource, audit_call, guarded

from ..config import get_config
from ..pipeline_targets import UndeterminedTarget, referenced_collections
from ..query_validation import (
    ReadOnlyViolationError,
    parse_json_filter,
    parse_json_pipeline,
    validate_filter,
    validate_pipeline,
)

# Timeout configuration (milliseconds)
CONNECT_TIMEOUT_MS = 10_000
SERVER_SELECTION_TIMEOUT_MS = 10_000
MAX_QUERY_TIME_MS = 30_000

#: Selector kind the platform's policy store uses for MongoDB collections.
#:
#: One of the fixed vocabulary (`sql_table`, `sql_schema`, `sql_column`, `mongo_collection`,
#: `http_host`, `path_prefix`). Inventing a kind would mean no rule could ever match it —
#: which, on an allow-list, denies nothing.
MONGO_COLLECTION = "mongo_collection"

# Constructed once at module scope and shared: `Guard` is thread-safe, holds the snapshot
# cache every tool call reads, and owns an `httpx.Client` whose connection pool is worth
# reusing. `server.py` imports it for `guard.config` when it builds the route table.
guard = Guard()


def register_mongo_tools(mcp: MCPServer) -> None:
    """Register MongoDB tools with the MCP server."""

    def _get_client() -> pymongo.MongoClient:
        """Create MongoDB client with timeout and readonly settings."""
        config = get_config()
        kwargs: dict[str, Any] = {
            "connectTimeoutMS": CONNECT_TIMEOUT_MS,
            "serverSelectionTimeoutMS": SERVER_SELECTION_TIMEOUT_MS,
        }
        if config.tls:
            kwargs["tls"] = True
        if config.readonly:
            kwargs["readPreference"] = "secondaryPreferred"
        return pymongo.MongoClient(config.connection_string, **kwargs)

    def _get_database():
        """Get the configured database."""
        config = get_config()
        client = _get_client()
        return client[config.database]

    def _format_document(doc: dict) -> str:
        """Format a MongoDB document for display, handling BSON types."""

        def convert(obj):
            if hasattr(obj, "__str__") and type(obj).__name__ in ("ObjectId", "Decimal128"):
                return str(obj)
            if isinstance(obj, bytes):
                return f"<binary {len(obj)} bytes>"
            if isinstance(obj, dict):
                return {k: convert(v) for k, v in obj.items()}
            if isinstance(obj, list):
                return [convert(i) for i in obj]
            return obj

        return json.dumps(convert(doc), indent=2, default=str)

    # --- Sync implementations ---

    def _sync_mongo_find(collection: str, filter: str, projection: str, sort: str, limit: int) -> str:
        """Synchronous MongoDB find, authorized against the collection it names.

        The read set here is the easy case the resource framework calls "given to you": a
        find reads exactly one collection, and its name is an explicit tool argument, so it
        is knowable before anything reaches the database. No parsing, nothing that can fail.

        A filter cannot widen it — MongoDB's query language has no join, and `$where` (which
        runs server-side JavaScript, and which the read-only validator rejects anyway) has
        had no database access since MongoDB 4.4. `mongo_aggregate` is the tool where the
        named collection is *not* the whole read set; see there.
        """
        config = get_config()

        with audit_call("mongo_find", {"collection": collection, "filter": filter, "limit": limit}) as record:
            # Parse and validate filter
            try:
                filter_dict = parse_json_filter(filter)
                if config.readonly:
                    validate_filter(filter_dict)
            except ReadOnlyViolationError as e:
                # A deny-list over operators, not policy — it runs first because it is about
                # what the *tool* will do at all, before who is asking enters into it.
                record["decision"] = "deny"
                record["reason"] = "read-only violation"
                return f"Error: {e}"

            # Parse optional projection
            projection_dict = None
            if projection:
                try:
                    projection_dict = json.loads(projection)
                except json.JSONDecodeError as e:
                    return f"Error: Invalid JSON projection - {e}"

            # Parse optional sort
            sort_list = None
            if sort:
                try:
                    sort_parsed = json.loads(sort)
                    if isinstance(sort_parsed, dict):
                        sort_list = list(sort_parsed.items())
                    elif isinstance(sort_parsed, list):
                        sort_list = sort_parsed
                except json.JSONDecodeError as e:
                    return f"Error: Invalid JSON sort - {e}"

            limit = min(max(1, limit), 100)

            resources = [Resource(MONGO_COLLECTION, collection)]
            record["resources"] = [str(resource) for resource in resources]

            # Before the query, not after: a check that ran afterwards has already read the
            # documents it exists to keep from being read.
            try:
                decision = guard.require("mongo_find", resources)
            except PolicyDenied as denied:
                record["decision"] = "deny"
                record["reason"] = denied.reason
                # Naming the collection back reveals nothing — the model named it. Being
                # explicit stops it retrying the same query in a loop.
                return _denial_message(denied)

            record["decision"] = decision.decision

            db = _get_database()
            cursor = db[collection].find(filter_dict, projection_dict)
            if sort_list:
                cursor = cursor.sort(sort_list)
            cursor = cursor.limit(limit).max_time_ms(MAX_QUERY_TIME_MS)
            documents = list(cursor)

            if not documents:
                return f"No documents found in '{collection}' matching filter: {filter}"

            result_lines = [f"Found {len(documents)} document(s) in '{collection}':", ""]
            for i, doc in enumerate(documents, 1):
                result_lines.append(f"--- Document {i} ---")
                result_lines.append(_format_document(doc))
                result_lines.append("")

            return "\n".join(result_lines)

    def _sync_mongo_aggregate(collection: str, pipeline: str) -> str:
        """Synchronous MongoDB aggregation, authorized against every collection it can reach.

        **The `collection` argument is not the read set here.** It names where the pipeline
        starts; `$lookup`, `$graphLookup`, `$unionWith`, `$out`, `$merge` and anything nested
        inside `$facet` name their own collections inside the pipeline document. Submitting
        the base alone would let a caller allowed to read `orders` `$lookup` from `payroll`
        and receive payroll documents, while the PDP was asked only about `orders` — and
        answered that question correctly. The PDP decides each resource independently and
        denies the whole call if any is denied, which is precisely what stops a pipeline
        laundering access, but only if every collection reaches it. So the full set is
        extracted from the pipeline; see `..pipeline_targets`.

        Order matters and mirrors `mcp-mssql`:

          1. `validate_pipeline` — a deny-list over stages and operators, when read-only.
             First, because it is about what this tool will do at all, not about who asks.
          2. `referenced_collections` — the allow-list's input, from the pipeline text the
             model actually emitted, so any prompt injection has already had its say and is
             visible in what gets authorized.
          3. `guard.require` — the decision.
          4. Execute.

        **The pipeline never runs until step 3 has passed.**
        """
        config = get_config()

        with audit_call("mongo_aggregate", {"collection": collection, "pipeline": pipeline}) as record:
            try:
                pipeline_list = parse_json_pipeline(pipeline)
                if config.readonly:
                    validate_pipeline(pipeline_list)
            except ReadOnlyViolationError as e:
                record["decision"] = "deny"
                record["reason"] = "read-only violation"
                return f"Error: {e}"

            try:
                touched = referenced_collections(collection, pipeline_list, database=config.database)
                resources = [Resource(MONGO_COLLECTION, name) for name in sorted(touched)]
                record["resources"] = [str(resource) for resource in resources]
            except UndeterminedTarget as e:
                # `UNDETERMINED`, not `[]` and not an early return.
                #
                # `[]` would say "this call touches nothing in particular" and be decided on
                # the function-level match alone — the extractor's failure converted into an
                # allow for a pipeline whose targets we could not read. That is the exact
                # laundering this module exists to prevent.
                #
                # An early `return`, which is what `mcp-mssql` does, would refuse the call
                # here without consulting anything. Under enforcement the two agree; with the
                # guard *unconfigured* they diverge completely, because `evaluate()` checks
                # `policy_enabled` before it inspects the sentinel. The single deployment of
                # this image receives no `MCP_*` variables at all, so an early return would
                # start rejecting legal pipelines this extractor happens not to understand on
                # a worker where no policy exists to justify it — a self-inflicted outage on
                # merge day. `UNDETERMINED` denies where policy is enforcing and stays a
                # genuine no-op everywhere else. Both halves are pinned by tests.
                resources = UNDETERMINED
                record["resources"] = ["UNDETERMINED"]
                record["reason"] = f"read set could not be established: {e}"

            try:
                decision = guard.require("mongo_aggregate", resources)
            except PolicyDenied as denied:
                record["decision"] = "deny"
                # Keep the extractor's reason when there is one: "read set could not be
                # established: $out targets database 'other'" says more to whoever reads the
                # audit trail than the guard's generic refusal.
                record["reason"] = record.get("reason") or denied.reason
                return _denial_message(denied)

            record["decision"] = decision.decision

            db = _get_database()
            cursor = db[collection].aggregate(pipeline_list, maxTimeMS=MAX_QUERY_TIME_MS)
            documents = list(cursor)

            if not documents:
                return f"No results from aggregation on '{collection}'"

            result_lines = [f"Aggregation returned {len(documents)} result(s) from '{collection}':", ""]
            for i, doc in enumerate(documents, 1):
                result_lines.append(f"--- Result {i} ---")
                result_lines.append(_format_document(doc))
                result_lines.append("")

            return "\n".join(result_lines)

    def _sync_mongo_list_collections() -> str:
        """Synchronous MongoDB list collections, scoped to what the caller may see.

        **Discovery hides; it does not refuse.** A listing that said "3 collections hidden"
        would be an enumeration oracle: the caller learns the exact names of what it cannot
        reach, which is usually the interesting half. Filtering silently means a scoped
        caller simply sees a smaller database.

        `filter_resources` still raises when the caller may not invoke the function at all —
        answering a forbidden call with an empty list would read as "you may list, there is
        simply nothing here", which is a different and false statement. Refusing the function
        names no collection, so it is not an oracle.

        The collection set here is closed and enumerable, which is the condition under which
        filtering is safe: it decides each name against the caller's snapshot, and a snapshot
        falls back to the policy set's default effect for anything no rule matches.
        """
        with audit_call("mongo_list_collections", {}) as record:
            config = get_config()
            db = _get_database()
            collections = db.list_collection_names()

            try:
                visible = guard.filter_resources(
                    MONGO_COLLECTION,
                    collections,
                    function_name="mongo_list_collections",
                )
            except PolicyDenied as denied:
                record["decision"] = "deny"
                record["reason"] = denied.reason
                return _denial_message(denied)

            record["decision"] = "allow" if len(visible) == len(collections) else "partial"
            record["resources"] = sorted(visible)

            if not visible:
                # Byte-identical to a genuinely empty database, for the same reason.
                return f"No collections found in database '{config.database}'"

            return f"Collections in database '{config.database}':\n" + "\n".join(f"  - {c}" for c in sorted(visible))

    def _sync_mongo_describe_collection(collection: str, sample_size: int) -> str:
        """Synchronous MongoDB describe collection, authorized before it samples.

        The collection is an explicit argument, so the read set is given rather than parsed —
        the same easy case as `mongo_find`.

        On denial this returns the **same string** the tool already returns for a collection
        with nothing in it, which in MongoDB is also what a collection that does not exist
        looks like: an unknown name yields no documents. Distinguishing "denied" from "empty"
        would rebuild, one name at a time, the enumeration oracle that filtering
        `mongo_list_collections` exists to avoid. This tool samples *documents*, so a denial
        that leaked existence would leak the more interesting fact anyway.
        """
        sample_size = min(max(1, sample_size), 20)
        looks_empty = f"Collection '{collection}' is empty"

        with audit_call("mongo_describe_collection", {"collection": collection, "sample_size": sample_size}) as record:
            record["resources"] = [f"{MONGO_COLLECTION}:{collection}"]
            try:
                decision = guard.require("mongo_describe_collection", [Resource(MONGO_COLLECTION, collection)])
            except PolicyDenied as denied:
                # The real reason goes to the audit trail; the model is told nothing.
                record["decision"] = "deny"
                record["reason"] = denied.reason
                return looks_empty

            record["decision"] = decision.decision

            db = _get_database()
            coll = db[collection]

            # Get document count (estimated for performance)
            count = coll.estimated_document_count()

            # Sample documents to infer fields
            samples = list(coll.find().limit(sample_size))

            if not samples:
                # Same string as the denial above, and it has to stay that way.
                return looks_empty

            # Infer field types from samples
            field_types: dict[str, set[str]] = {}
            for doc in samples:
                for key, value in doc.items():
                    type_name = type(value).__name__
                    if key not in field_types:
                        field_types[key] = set()
                    field_types[key].add(type_name)

            result_lines = [
                f"Collection: {collection}",
                f"Estimated document count: {count}",
                f"Sampled: {len(samples)} document(s)",
                "",
                "Field | Type(s)",
                "-" * 50,
            ]

            for field, types in sorted(field_types.items()):
                types_str = ", ".join(sorted(types))
                result_lines.append(f"{field} | {types_str}")

            return "\n".join(result_lines)

    # --- Async tool registrations ---

    # `@guarded` sits under `@mcp.tool()` on every handler, so the SDK registers the wrapper.
    #
    # **It is not decoration.** An MCP session is opened by whoever sent `initialize`, and
    # every later message is dispatched inside the task that spawned with it — so a principal
    # bound only by the ASGI middleware stays the session opener's for the life of the
    # session. Without this, two users sharing a session means the second one's query is
    # authorized against the first one's grants, and the audit record names the wrong person.
    # It reviews cleanly and passes every single-user test, which is why a test pins it.
    #
    # `guard.require` is called from inside the `asyncio.to_thread` worker each of these
    # already offloads to. `Guard` is synchronous by design (`httpx.Client`), and `to_thread`
    # copies the context, so the bound principal travels into the thread with it.
    @mcp.tool()
    @guarded
    async def mongo_find(
        collection: str,
        filter: str = "{}",
        projection: str = "",
        sort: str = "",
        limit: int = 10,
    ) -> str:
        """Execute a read-only find query on a MongoDB collection.

        Args:
            collection: Name of the collection to query.
            filter: JSON filter document (e.g., '{"status": "active"}'). Defaults to '{}' (all documents).
            projection: JSON projection document to include/exclude fields (e.g., '{"name": 1, "_id": 0}').
            sort: JSON sort specification (e.g., '{"created_at": -1}' for descending).
            limit: Maximum number of documents to return (1-100). Defaults to 10.

        Returns:
            Matching documents as formatted JSON.
        """
        return await asyncio.to_thread(_sync_mongo_find, collection, filter, projection, sort, limit)

    @mcp.tool()
    @guarded
    async def mongo_aggregate(collection: str, pipeline: str) -> str:
        """Execute a read-only aggregation pipeline on a MongoDB collection.

        Args:
            collection: Name of the collection to aggregate.
            pipeline: JSON array of aggregation stages (e.g., '[{"$match": {"status": "active"}}, {"$group": {"_id": "$category", "count": {"$sum": 1}}}]').

        Returns:
            Aggregation results as formatted JSON.
        """
        return await asyncio.to_thread(_sync_mongo_aggregate, collection, pipeline)

    @mcp.tool()
    @guarded
    async def mongo_list_collections() -> str:
        """List all collections in the MongoDB database.

        Returns:
            List of collection names in the configured database.
        """
        return await asyncio.to_thread(_sync_mongo_list_collections)

    @mcp.tool()
    @guarded
    async def mongo_describe_collection(collection: str, sample_size: int = 5) -> str:
        """Describe a MongoDB collection by sampling documents to infer field structure.

        Args:
            collection: Name of the collection to describe.
            sample_size: Number of documents to sample for field inference (1-20). Defaults to 5.

        Returns:
            Collection info including estimated document count and inferred field types.
        """
        return await asyncio.to_thread(_sync_mongo_describe_collection, collection, sample_size)


def _denial_message(denied: PolicyDenied) -> str:
    """What to tell the model when a call is refused.

    An outage is not a denial. `PolicyUnavailable` subclasses `PolicyDenied` so the
    fail-closed path cannot be forgotten by accident, but saying "you do not have access to
    payroll" while the decision point is down sends the user to raise an access request for a
    permission they already hold — and tells the model to stop trying something that will work
    again in a minute.
    """
    if denied.is_outage:
        return "Error: authorization is temporarily unavailable. Retry shortly; this is not a permissions problem."
    if denied.resources:
        names = ", ".join(sorted(r.split(":", 1)[-1] for r in denied.resources))
        return f"Error: You do not have access to {names}."
    return f"Error: {denied.reason}"
