"""Which collections an aggregation pipeline can actually reach.

`mongo_aggregate` takes a `collection` argument, and it is tempting to treat it as the read
set. It is not. That argument only names where the pipeline **starts**; several stages read
from, or write to, a *different* collection, and they take that collection's name from inside
the pipeline document:

    $lookup      {"from": "<coll>"}          reads another collection
    $graphLookup {"from": "<coll>"}          reads another collection, recursively
    $unionWith   "<coll>" | {"coll": ...}    appends another collection's documents
    $facet       {"name": [<stages>], ...}   any of the above, one level down
    $out         "<coll>" | {db, coll}       writes a collection
    $merge       "<coll>" | {"into": ...}    writes a collection

Submitting the base collection alone would let a pipeline launder access: a caller allowed to
read `orders` could `$lookup` from `payroll` and receive payroll documents, with the PDP told
only that `orders` was touched — and it would have said yes, correctly, to the question it was
asked. The PDP decides each resource independently and denies the whole call if any one is
denied, which is exactly the property that stops the laundering, but only if every collection
is in the list.

Two design choices worth stating, because both are the conservative direction:

**The walk is structural, not stage-positional.** Every dict in the parsed pipeline is
inspected for these keys, at any depth, rather than only the top-level stage objects. That
finds a `$lookup` inside a `$facet` branch, inside another `$lookup`'s sub-pipeline, or inside
whatever stage MongoDB adds next that nests a pipeline (`$rankFusion` and friends). The cost of
over-reach is a resource nobody wrote a rule about — a denial. The cost of under-reach is an
unauthorized read. Those are not symmetric.

**A target that cannot be reduced to a collection name in the configured database raises
`UndeterminedTarget`.** Not a guess, and not a silent omission. Callers turn that into
`mcp_policy_guard.UNDETERMINED`, which denies while policy is enforcing. The cases:

  * a non-string, missing or empty target (`{"$lookup": 5}`, `{"$out": {"s3": {...}}}` — an
    Atlas external sink is not a collection at all, and is the most alarming target here);
  * a `{db, coll}` naming a **different database**. The target is statically known, but this
    tool's resource vocabulary is collection names within `MONGODB_DB`; submitting the bare
    `coll` would let a rule about the local `orders` authorize a write to `otherdb.orders`,
    and inventing a `db.coll` value shape is ambiguous because MongoDB permits dots in
    collection names. "I cannot express this" is the honest answer.

`from`/`coll` being *absent* is not an error: since MongoDB 5.1 both `$lookup` and `$unionWith`
may omit it when their sub-pipeline begins with `$documents`, which reaches no collection at
all. A shape MongoDB itself would reject cannot launder anything either — the server errors
before it reads.

Names are returned verbatim. MongoDB collection names are case-sensitive, and the policy
matcher is case-insensitive glob, so the exact name matches a rule however the rule was
written while keeping the audit record truthful about what was asked for.
"""

from __future__ import annotations

from typing import Any


class UndeterminedTarget(Exception):
    """A stage names a target that cannot be resolved to a collection before the call runs."""


#: How deep the walk descends before refusing. A pipeline nested past this is not a pipeline
#: anyone wrote by hand, and recursing without a bound would turn authorizing a call into a
#: stack overflow — a crash, on the path whose whole job is to fail closed.
MAX_DEPTH = 50

#: Stages whose target collection lives inside the stage document. `$facet` is absent on
#: purpose: it names no collection itself, and the recursive walk reaches its branches.
COLLECTION_STAGES = frozenset({"$lookup", "$graphLookup", "$unionWith", "$out", "$merge"})


def _collection_of(target: Any, *, database: str, stage: str) -> str:
    """One stage target as a collection name in the configured database."""
    if isinstance(target, str):
        if not target:
            raise UndeterminedTarget(f"{stage} names an empty collection")
        return target

    if isinstance(target, dict):
        coll = target.get("coll")
        if not isinstance(coll, str) or not coll:
            # Includes `$out: {"s3": {...}}`, whose target is not a collection at all.
            raise UndeterminedTarget(f"{stage} does not name a collection this tool can authorize")
        db = target.get("db")
        if db is not None and db != database:
            raise UndeterminedTarget(
                f"{stage} targets database {db!r} rather than {database!r}, "
                "which this tool cannot express as a policy resource"
            )
        return coll

    raise UndeterminedTarget(f"{stage} target could not be resolved to a collection name")


def _targets_of_stage(key: str, value: Any, *, database: str) -> list[str]:
    """The collections one `stage: value` pair reaches directly, ignoring nested pipelines."""
    if key in ("$lookup", "$graphLookup"):
        if not isinstance(value, dict):
            raise UndeterminedTarget(f"{key} is not a stage document")
        if "from" not in value:
            # Legal since 5.1 when the sub-pipeline starts with `$documents`; illegal for
            # `$graphLookup`, in which case the server refuses the pipeline before it reads.
            return []
        return [_collection_of(value["from"], database=database, stage=key)]

    if key == "$unionWith":
        if isinstance(value, str):
            return [_collection_of(value, database=database, stage=key)]
        if isinstance(value, dict):
            if "coll" not in value:
                return []
            return [_collection_of(value["coll"], database=database, stage=key)]
        raise UndeterminedTarget("$unionWith is neither a collection name nor a stage document")

    if key == "$out":
        return [_collection_of(value, database=database, stage=key)]

    if key == "$merge":
        if isinstance(value, dict):
            if "into" not in value:
                raise UndeterminedTarget("$merge names no target collection")
            return [_collection_of(value["into"], database=database, stage=key)]
        return [_collection_of(value, database=database, stage=key)]

    return []


def _walk(node: Any, *, database: str, found: set[str], depth: int) -> None:
    if depth > MAX_DEPTH:
        raise UndeterminedTarget(f"pipeline nests deeper than {MAX_DEPTH} levels")

    if isinstance(node, dict):
        for key, value in node.items():
            if key in COLLECTION_STAGES:
                found.update(_targets_of_stage(key, value, database=database))
            _walk(value, database=database, found=found, depth=depth + 1)
    elif isinstance(node, list):
        for item in node:
            _walk(item, database=database, found=found, depth=depth + 1)


def referenced_collections(collection: str, pipeline: list, *, database: str) -> set[str]:
    """Every collection this pipeline can touch, including the one it starts from.

    Raises `UndeterminedTarget` when any stage's target cannot be established, because a
    partial read set answered "allow" is worse than no answer: it is the same request the
    laundering pipeline would have made.
    """
    if not collection:
        raise UndeterminedTarget("no base collection was named")
    found: set[str] = {collection}
    _walk(pipeline, database=database, found=found, depth=0)
    return found
