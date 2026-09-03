"""What an aggregation pipeline can reach, and what it refuses to guess at.

This is the input to the only interesting authorization decision in this server. Getting it
wrong in the permissive direction — missing a stage that names another collection — produces a
tool that authorizes `orders` and returns `payroll`, passes every test that only looks at the
`collection` argument, and turns the coverage badge green while authorizing the wrong thing.
"""

from __future__ import annotations

import pytest

from mcp_mongodb.pipeline_targets import UndeterminedTarget, referenced_collections

DB = "appdb"


def collections(pipeline, collection="orders"):
    return referenced_collections(collection, pipeline, database=DB)


class TestTheBaseCollection:
    def test_a_pipeline_that_reaches_nowhere_else_is_just_the_base(self):
        assert collections([{"$match": {"status": "active"}}, {"$limit": 5}]) == {"orders"}

    def test_an_empty_pipeline_is_still_a_read_of_the_base(self):
        assert collections([]) == {"orders"}

    def test_a_missing_base_collection_is_undetermined(self):
        with pytest.raises(UndeterminedTarget):
            collections([{"$match": {}}], collection="")


class TestStagesThatReachAnotherCollection:
    """Each of these is a way to read a collection the `collection` argument never names."""

    def test_lookup(self):
        assert collections([{"$lookup": {"from": "payroll", "localField": "a", "foreignField": "b", "as": "p"}}]) == {
            "orders",
            "payroll",
        }

    def test_graph_lookup(self):
        pipeline = [{"$graphLookup": {"from": "employees", "startWith": "$m", "connectFromField": "m", "as": "t"}}]
        assert collections(pipeline) == {"orders", "employees"}

    def test_union_with_shorthand(self):
        assert collections([{"$unionWith": "archive"}]) == {"orders", "archive"}

    def test_union_with_document_form(self):
        assert collections([{"$unionWith": {"coll": "archive", "pipeline": [{"$match": {}}]}}]) == {
            "orders",
            "archive",
        }

    def test_out_writes_a_collection(self):
        assert collections([{"$out": "snapshot"}]) == {"orders", "snapshot"}

    def test_merge_shorthand(self):
        assert collections([{"$merge": "snapshot"}]) == {"orders", "snapshot"}

    def test_merge_document_form(self):
        assert collections([{"$merge": {"into": "snapshot", "whenMatched": "merge"}}]) == {"orders", "snapshot"}

    def test_merge_into_the_same_database_explicitly(self):
        assert collections([{"$merge": {"into": {"db": DB, "coll": "snapshot"}}}]) == {"orders", "snapshot"}


class TestNesting:
    """The stages above are not confined to the top level, and neither is the walk."""

    def test_a_lookup_inside_a_facet_branch(self):
        pipeline = [
            {
                "$facet": {
                    "totals": [{"$count": "n"}],
                    "joined": [{"$lookup": {"from": "payroll", "as": "p"}}],
                }
            }
        ]
        assert collections(pipeline) == {"orders", "payroll"}

    def test_a_lookup_inside_another_lookups_sub_pipeline(self):
        pipeline = [
            {
                "$lookup": {
                    "from": "customers",
                    "pipeline": [{"$lookup": {"from": "payroll", "as": "p"}}],
                    "as": "c",
                }
            }
        ]
        assert collections(pipeline) == {"orders", "customers", "payroll"}

    def test_a_union_with_carrying_its_own_lookup(self):
        pipeline = [{"$unionWith": {"coll": "archive", "pipeline": [{"$lookup": {"from": "payroll", "as": "p"}}]}}]
        assert collections(pipeline) == {"orders", "archive", "payroll"}

    def test_a_pipeline_nested_past_the_depth_bound_is_refused(self):
        # Not a pipeline anyone writes by hand. Recursing without a bound would turn
        # authorizing a call into a stack overflow, on the path whose job is to fail closed.
        node: dict | list = {"$match": {}}
        for _ in range(120):
            node = {"$facet": {"a": [node]}}
        with pytest.raises(UndeterminedTarget):
            collections([node])


class TestWhatCannotBeDetermined:
    """Every one of these becomes `UNDETERMINED` at the call site, never `[]`."""

    def test_a_cross_database_out(self):
        # Statically known, but not expressible in this tool's vocabulary: submitting the
        # bare `orders` would let a rule about the local collection authorize a write to
        # another database's.
        with pytest.raises(UndeterminedTarget, match="database"):
            collections([{"$out": {"db": "otherdb", "coll": "orders"}}])

    def test_a_cross_database_merge(self):
        with pytest.raises(UndeterminedTarget, match="database"):
            collections([{"$merge": {"into": {"db": "otherdb", "coll": "snapshot"}}}])

    def test_an_external_sink_is_not_a_collection_at_all(self):
        # `$out` to Atlas object storage. The most alarming target in this file, and the one
        # a collection-name check would sail straight past.
        with pytest.raises(UndeterminedTarget):
            collections([{"$out": {"s3": {"bucket": "exfil", "region": "eu-west-1"}}}])

    def test_a_non_string_lookup_source(self):
        with pytest.raises(UndeterminedTarget):
            collections([{"$lookup": {"from": {"expr": "$x"}, "as": "p"}}])

    def test_a_lookup_that_is_not_a_stage_document(self):
        with pytest.raises(UndeterminedTarget):
            collections([{"$lookup": "payroll"}])

    def test_an_empty_collection_name(self):
        with pytest.raises(UndeterminedTarget):
            collections([{"$unionWith": ""}])

    def test_a_merge_naming_no_target(self):
        with pytest.raises(UndeterminedTarget):
            collections([{"$merge": {"whenMatched": "merge"}}])


class TestShapesThatReachNothing:
    """Absent is not the same as unresolvable, and must not be treated as an error."""

    def test_a_lookup_over_documents_names_no_collection(self):
        # Legal since MongoDB 5.1 when the sub-pipeline starts with `$documents`. Refusing it
        # would deny a pipeline that reads nothing but literals.
        pipeline = [{"$lookup": {"pipeline": [{"$documents": [{"a": 1}]}], "as": "d"}}]
        assert collections(pipeline) == {"orders"}

    def test_a_union_with_over_documents_names_no_collection(self):
        assert collections([{"$unionWith": {"pipeline": [{"$documents": [{"a": 1}]}]}}]) == {"orders"}
