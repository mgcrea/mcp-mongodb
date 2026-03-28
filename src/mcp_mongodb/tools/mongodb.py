"""MongoDB database tools for MCP."""

import asyncio
import json
from typing import Any

import pymongo
from mcp.server.fastmcp import FastMCP

from ..audit import audit_log
from ..config import get_config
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


def register_mongo_tools(mcp: FastMCP) -> None:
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
        """Synchronous MongoDB find."""
        config = get_config()

        # Parse and validate filter
        try:
            filter_dict = parse_json_filter(filter)
            if config.readonly:
                validate_filter(filter_dict)
        except ReadOnlyViolationError as e:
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

        with audit_log("mongo_find", {"collection": collection, "filter": filter, "limit": limit}):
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
        """Synchronous MongoDB aggregation."""
        config = get_config()

        try:
            pipeline_list = parse_json_pipeline(pipeline)
            if config.readonly:
                validate_pipeline(pipeline_list)
        except ReadOnlyViolationError as e:
            return f"Error: {e}"

        with audit_log("mongo_aggregate", {"collection": collection, "pipeline": pipeline}):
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
        """Synchronous MongoDB list collections."""
        with audit_log("mongo_list_collections", {}):
            db = _get_database()
            collections = db.list_collection_names()

            if not collections:
                config = get_config()
                return f"No collections found in database '{config.database}'"

            config = get_config()
            return f"Collections in database '{config.database}':\n" + "\n".join(
                f"  - {c}" for c in sorted(collections)
            )

    def _sync_mongo_describe_collection(collection: str, sample_size: int) -> str:
        """Synchronous MongoDB describe collection."""
        sample_size = min(max(1, sample_size), 20)

        with audit_log("mongo_describe_collection", {"collection": collection, "sample_size": sample_size}):
            db = _get_database()
            coll = db[collection]

            # Get document count (estimated for performance)
            count = coll.estimated_document_count()

            # Sample documents to infer fields
            samples = list(coll.find().limit(sample_size))

            if not samples:
                return f"Collection '{collection}' is empty"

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

    config = get_config()
    if config.readonly:
        find_desc = "Execute a read-only find query on a MongoDB collection.\n\nArgs:\n    collection: Name of the collection to query.\n    filter: JSON filter document (e.g., '{\"status\": \"active\"}'). Defaults to '{}' (all documents).\n    projection: JSON projection document to include/exclude fields (e.g., '{\"name\": 1, \"_id\": 0}').\n    sort: JSON sort specification (e.g., '{\"created_at\": -1}' for descending).\n    limit: Maximum number of documents to return (1-100). Defaults to 10.\n\nReturns:\n    Matching documents as formatted JSON."
        aggregate_desc = "Execute a read-only aggregation pipeline on a MongoDB collection.\n\nArgs:\n    collection: Name of the collection to aggregate.\n    pipeline: JSON array of aggregation stages (e.g., '[{\"$match\": {\"status\": \"active\"}}, {\"$group\": {\"_id\": \"$category\", \"count\": {\"$sum\": 1}}}]').\n\nReturns:\n    Aggregation results as formatted JSON."
    else:
        find_desc = "Execute a find query on a MongoDB collection. Supports read and write operators.\n\nArgs:\n    collection: Name of the collection to query.\n    filter: JSON filter document (e.g., '{\"status\": \"active\"}'). Defaults to '{}' (all documents).\n    projection: JSON projection document to include/exclude fields (e.g., '{\"name\": 1, \"_id\": 0}').\n    sort: JSON sort specification (e.g., '{\"created_at\": -1}' for descending).\n    limit: Maximum number of documents to return (1-100). Defaults to 10.\n\nReturns:\n    Matching documents as formatted JSON."
        aggregate_desc = "Execute an aggregation pipeline on a MongoDB collection. Supports all pipeline stages including $out and $merge.\n\nArgs:\n    collection: Name of the collection to aggregate.\n    pipeline: JSON array of aggregation stages (e.g., '[{\"$match\": {\"status\": \"active\"}}, {\"$group\": {\"_id\": \"$category\", \"count\": {\"$sum\": 1}}}]').\n\nReturns:\n    Aggregation results as formatted JSON."

    @mcp.tool(description=find_desc)
    async def mongo_find(
        collection: str,
        filter: str = "{}",
        projection: str = "",
        sort: str = "",
        limit: int = 10,
    ) -> str:
        """Execute a find query on a MongoDB collection."""
        return await asyncio.to_thread(_sync_mongo_find, collection, filter, projection, sort, limit)

    @mcp.tool(description=aggregate_desc)
    async def mongo_aggregate(collection: str, pipeline: str) -> str:
        """Execute an aggregation pipeline on a MongoDB collection."""
        return await asyncio.to_thread(_sync_mongo_aggregate, collection, pipeline)

    @mcp.tool()
    async def mongo_list_collections() -> str:
        """List all collections in the MongoDB database.

        Returns:
            List of collection names in the configured database.
        """
        return await asyncio.to_thread(_sync_mongo_list_collections)

    @mcp.tool()
    async def mongo_describe_collection(collection: str, sample_size: int = 5) -> str:
        """Describe a MongoDB collection by sampling documents to infer field structure.

        Args:
            collection: Name of the collection to describe.
            sample_size: Number of documents to sample for field inference (1-20). Defaults to 5.

        Returns:
            Collection info including estimated document count and inferred field types.
        """
        return await asyncio.to_thread(_sync_mongo_describe_collection, collection, sample_size)
