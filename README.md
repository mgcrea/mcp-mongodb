# mcp-mongodb

MCP tool server providing read-only MongoDB database access for AI agents.

## Tools

| Tool                        | Description                                                  |
| --------------------------- | ------------------------------------------------------------ |
| `mongo_find`                | Execute read-only find queries with filter, projection, sort |
| `mongo_aggregate`           | Execute read-only aggregation pipelines                      |
| `mongo_list_collections`    | List all collections in the database                         |
| `mongo_describe_collection` | Describe collection structure by sampling documents          |

## Quick Start

```bash
cp .env.example .env
# Edit .env with your MongoDB connection details
make install
make server
```

## Environment Variables

| Variable           | Default     | Description                                                |
| ------------------ | ----------- | ---------------------------------------------------------- |
| `MONGODB_URI`      |             | Full connection string (overrides host/port/user/password) |
| `MONGODB_HOST`     | `localhost` | MongoDB host                                               |
| `MONGODB_PORT`     | `27017`     | MongoDB port                                               |
| `MONGODB_USER`     |             | Database user                                              |
| `MONGODB_PASSWORD` |             | Database password                                          |
| `MONGODB_DB`       | `admin`     | Database name                                              |
| `MONGODB_AUTH_DB`  | `admin`     | Authentication database                                    |
| `MONGODB_TLS`      | `false`     | Enable TLS                                                 |
| `MONGODB_READONLY` | `true`      | Enforce read-only query validation                         |
| `MCP_PORT`         | `8080`      | Server port                                                |
| `MCP_HOST`         | `0.0.0.0`   | Bind address                                               |
| `MCP_RESOURCES`    |             | JSON blob of resources injected by the platform            |

## Read-Only Safety

When `MONGODB_READONLY=true` (default), two layers of protection are active:

1. **Application-level validation** — filter documents and aggregation pipelines are recursively inspected to block:
   - Write stages: `$out`, `$merge`
   - JavaScript execution: `$where`, `$accumulator`, `$function`

2. **Connection-level enforcement** — the MongoDB client connects with `readPreference=secondaryPreferred`, routing reads away from the primary node.

For additional security, provision the MongoDB user with only the built-in `read` role.

## Access control

This server embeds [`mcp-policy-guard`](https://pypi.org/project/mcp-policy-guard/). The
platform injects the variables below when the tool has identity flags set; with none of them
set the guard is **inert** — it logs `guard_unconfigured` once at startup and serves every
request unauthenticated, exactly as this server behaved before the dependency existed.

| Variable                 | Default                | Description                                               |
| ------------------------ | ---------------------- | --------------------------------------------------------- |
| `MCP_REQUIRE_AUTH`       | `false`                | Verify a caller bearer token; also disables the SSE mount |
| `MCP_AUTH_ISSUER`        |                        | OIDC issuer; required when `MCP_REQUIRE_AUTH` is on        |
| `MCP_TOOL_ID`            |                        | This tool's platform id, sent to the PDP                   |
| `MCP_POLICY_URL`         |                        | Policy decision point base URL                             |
| `MCP_POLICY_FAIL_MODE`   | `closed`               | `closed` or `open` when the PDP is unreachable             |
| `MCP_CORRELATION_HEADER` | `x-mcp-correlation-id` | Correlation id header                                      |
| `MCP_CALLER_ID_HEADER`   | `x-mcp-caller-id`      | Caller id header                                           |

### What is authorized

Rules are written about **collections**, with the selector kind `mongo_collection` and the
collection name as the value.

| Tool                        | Resources submitted                                                    |
| --------------------------- | ---------------------------------------------------------------------- |
| `mongo_find`                | The `collection` argument                                              |
| `mongo_aggregate`           | The `collection` argument **and every collection the pipeline reaches** |
| `mongo_describe_collection` | The `collection` argument                                              |
| `mongo_list_collections`    | Filters the listing; hides what the caller may not read                 |

`mongo_aggregate` is the one that is not obvious. Its `collection` argument names only where
the pipeline *starts*: `$lookup`, `$graphLookup`, `$unionWith`, `$out`, `$merge` and anything
nested inside `$facet` name their own collections, so submitting the base alone would let a
pipeline launder access — read `orders`, `$lookup` from `payroll`, receive payroll documents,
with the PDP asked only about `orders`. Every reachable collection is extracted from the
pipeline and submitted; the PDP decides each independently and denies the whole call if any
one is denied. When a stage's target cannot be resolved statically — a cross-database `$out`,
an Atlas external sink, a non-literal name — the call submits `UNDETERMINED`, which denies
while policy is enforcing and stays a no-op where no PDP is configured. The reasoning, and
what was rejected, is written out in `src/mcp_mongodb/pipeline_targets.py` and
`src/mcp_mongodb/tools/mongodb.py`.

`mongo_list_collections` and `mongo_describe_collection` **hide rather than refuse**: a denied
collection is omitted from the listing with no count or placeholder, and describing one
returns the same string as describing an empty collection. Saying "3 collections hidden" would
be an enumeration oracle — the names are often the interesting half.

> **A deny-by-default project blocks these tools until someone writes an explicit allow rule.**
> Projects already enforcing lose MongoDB access the moment a guarded image reaches them. That
> is correct behaviour, and it will look like a regression — write the allow rule before
> rolling out, not after the reports.

## Endpoints

| Path       | Method | Description                                        |
| ---------- | ------ | -------------------------------------------------- |
| `/healthz` | GET    | Health check for K8s probes (never guarded)        |
| `/`        | GET    | Server info (name, version, transports)            |
| `/mcp`     | POST   | MCP Streamable-HTTP transport (guarded)            |
| `/sse`     | GET    | MCP SSE transport (legacy; absent when auth is on) |

## Docker

```bash
make docker-build
make docker-run
```
