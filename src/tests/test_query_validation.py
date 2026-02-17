"""Tests for MongoDB read-only query validation."""

import pytest

from mcp_mongodb.query_validation import (
    ReadOnlyViolationError,
    parse_json_filter,
    parse_json_pipeline,
    validate_filter,
    validate_pipeline,
)


class TestAllowedFilters:
    """Filter documents that SHOULD be allowed through validation."""

    def test_empty_filter(self):
        validate_filter({})

    def test_simple_equality(self):
        validate_filter({"status": "active"})

    def test_multiple_fields(self):
        validate_filter({"status": "active", "age": 25, "name": "John"})

    def test_gt_operator(self):
        validate_filter({"age": {"$gt": 18}})

    def test_gte_operator(self):
        validate_filter({"age": {"$gte": 18}})

    def test_lt_operator(self):
        validate_filter({"age": {"$lt": 65}})

    def test_lte_operator(self):
        validate_filter({"age": {"$lte": 65}})

    def test_ne_operator(self):
        validate_filter({"age": {"$ne": 0}})

    def test_eq_operator(self):
        validate_filter({"status": {"$eq": "active"}})

    def test_and_operator(self):
        validate_filter({"$and": [{"status": "active"}, {"age": {"$gt": 18}}]})

    def test_or_operator(self):
        validate_filter({"$or": [{"status": "active"}, {"role": "admin"}]})

    def test_not_operator(self):
        validate_filter({"age": {"$not": {"$lt": 18}}})

    def test_nor_operator(self):
        validate_filter({"$nor": [{"status": "deleted"}, {"banned": True}]})

    def test_exists_operator(self):
        validate_filter({"email": {"$exists": True}})

    def test_type_operator(self):
        validate_filter({"age": {"$type": "int"}})

    def test_in_operator(self):
        validate_filter({"tags": {"$in": ["python", "mongodb"]}})

    def test_nin_operator(self):
        validate_filter({"tags": {"$nin": ["deprecated"]}})

    def test_all_operator(self):
        validate_filter({"tags": {"$all": ["required1", "required2"]}})

    def test_elem_match_operator(self):
        validate_filter({"results": {"$elemMatch": {"score": {"$gt": 80}}}})

    def test_size_operator(self):
        validate_filter({"tags": {"$size": 3}})

    def test_regex_operator(self):
        validate_filter({"name": {"$regex": "^John", "$options": "i"}})

    def test_text_search(self):
        validate_filter({"$text": {"$search": "coffee shop"}})

    def test_nested_field(self):
        validate_filter({"address.city": "New York"})

    def test_deeply_nested_filter(self):
        validate_filter({"a": {"b": {"c": {"$gt": 1}}}})

    def test_complex_combined_filter(self):
        validate_filter(
            {
                "$and": [
                    {"$or": [{"status": "active"}, {"role": {"$in": ["admin", "moderator"]}}]},
                    {"age": {"$gte": 18, "$lte": 65}},
                    {"email": {"$exists": True}},
                ]
            }
        )


class TestBlockedFilters:
    """Filter documents that MUST be blocked by validation."""

    def test_where_operator_top_level(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$where"):
            validate_filter({"$where": "this.credits > this.debits"})

    def test_where_operator_nested_in_and(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$where"):
            validate_filter({"$and": [{"status": "active"}, {"$where": "true"}]})

    def test_where_operator_deeply_nested(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$where"):
            validate_filter({"$or": [{"$and": [{"$where": "this.x > 1"}]}]})

    def test_accumulator_in_filter(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$accumulator"):
            validate_filter({"$accumulator": {"init": "function() { return 0; }"}})

    def test_function_in_filter(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$function"):
            validate_filter(
                {
                    "$function": {
                        "body": "function() { return true; }",
                        "args": [],
                        "lang": "js",
                    }
                }
            )

    def test_multiple_forbidden_operators(self):
        with pytest.raises(ReadOnlyViolationError):
            validate_filter({"$where": "true", "$function": {"body": "f()", "args": [], "lang": "js"}})


class TestAllowedPipelines:
    """Aggregation pipelines that SHOULD be allowed through validation."""

    def test_match_stage(self):
        validate_pipeline([{"$match": {"status": "active"}}])

    def test_group_stage(self):
        validate_pipeline([{"$group": {"_id": "$category", "count": {"$sum": 1}}}])

    def test_sort_stage(self):
        validate_pipeline([{"$sort": {"created_at": -1}}])

    def test_limit_stage(self):
        validate_pipeline([{"$limit": 10}])

    def test_skip_stage(self):
        validate_pipeline([{"$skip": 20}])

    def test_project_stage(self):
        validate_pipeline([{"$project": {"name": 1, "total": {"$multiply": ["$price", "$quantity"]}}}])

    def test_unwind_stage(self):
        validate_pipeline([{"$unwind": "$tags"}])

    def test_lookup_stage(self):
        validate_pipeline(
            [{"$lookup": {"from": "orders", "localField": "user_id", "foreignField": "_id", "as": "orders"}}]
        )

    def test_count_stage(self):
        validate_pipeline([{"$count": "total"}])

    def test_add_fields_stage(self):
        validate_pipeline([{"$addFields": {"fullName": {"$concat": ["$firstName", " ", "$lastName"]}}}])

    def test_bucket_stage(self):
        validate_pipeline([{"$bucket": {"groupBy": "$age", "boundaries": [0, 18, 30, 50, 100]}}])

    def test_facet_stage(self):
        validate_pipeline(
            [
                {
                    "$facet": {
                        "by_status": [{"$group": {"_id": "$status", "count": {"$sum": 1}}}],
                        "total": [{"$count": "count"}],
                    }
                }
            ]
        )

    def test_sample_stage(self):
        validate_pipeline([{"$sample": {"size": 5}}])

    def test_replace_root_stage(self):
        validate_pipeline([{"$replaceRoot": {"newRoot": "$address"}}])

    def test_set_stage(self):
        validate_pipeline([{"$set": {"fullName": {"$concat": ["$firstName", " ", "$lastName"]}}}])

    def test_unset_stage(self):
        validate_pipeline([{"$unset": ["password", "secret"]}])

    def test_sort_by_count_stage(self):
        validate_pipeline([{"$sortByCount": "$category"}])

    def test_graph_lookup_stage(self):
        validate_pipeline(
            [
                {
                    "$graphLookup": {
                        "from": "employees",
                        "startWith": "$reportsTo",
                        "connectFromField": "reportsTo",
                        "connectToField": "name",
                        "as": "reportingHierarchy",
                    }
                }
            ]
        )

    def test_complex_multi_stage(self):
        validate_pipeline(
            [
                {"$match": {"status": "active"}},
                {"$group": {"_id": "$category", "avg_price": {"$avg": "$price"}}},
                {"$sort": {"avg_price": -1}},
                {"$limit": 10},
            ]
        )

    def test_match_group_project_sort(self):
        validate_pipeline(
            [
                {"$match": {"date": {"$gte": "2024-01-01"}}},
                {"$group": {"_id": "$region", "total": {"$sum": "$amount"}}},
                {"$project": {"region": "$_id", "total": 1, "_id": 0}},
                {"$sort": {"total": -1}},
            ]
        )

    def test_unwind_with_options(self):
        validate_pipeline([{"$unwind": {"path": "$items", "preserveNullAndEmptyArrays": True}}])


class TestBlockedPipelines:
    """Aggregation pipelines that MUST be blocked by validation."""

    def test_out_stage(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$out"):
            validate_pipeline([{"$match": {"status": "active"}}, {"$out": "active_users"}])

    def test_merge_stage(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$merge"):
            validate_pipeline(
                [
                    {"$match": {"status": "active"}},
                    {"$merge": {"into": "active_users"}},
                ]
            )

    def test_out_as_only_stage(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$out"):
            validate_pipeline([{"$out": "evil_collection"}])

    def test_merge_with_options(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$merge"):
            validate_pipeline(
                [{"$merge": {"into": "target", "on": "_id", "whenMatched": "replace", "whenNotMatched": "insert"}}]
            )

    def test_where_in_match(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$where"):
            validate_pipeline([{"$match": {"$where": "this.credits > this.debits"}}])

    def test_accumulator_in_group(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$accumulator"):
            validate_pipeline(
                [
                    {
                        "$group": {
                            "_id": "$category",
                            "custom": {
                                "$accumulator": {
                                    "init": "function() { return 0; }",
                                    "accumulate": "function(state, val) { return state + val; }",
                                    "accumulateArgs": ["$amount"],
                                    "merge": "function(s1, s2) { return s1 + s2; }",
                                    "lang": "js",
                                }
                            },
                        }
                    }
                ]
            )

    def test_function_in_add_fields(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$function"):
            validate_pipeline(
                [
                    {
                        "$addFields": {
                            "computed": {
                                "$function": {
                                    "body": "function(name) { return name.toUpperCase(); }",
                                    "args": ["$name"],
                                    "lang": "js",
                                }
                            }
                        }
                    }
                ]
            )

    def test_empty_pipeline(self):
        with pytest.raises(ReadOnlyViolationError, match="Empty"):
            validate_pipeline([])

    def test_non_list_pipeline(self):
        with pytest.raises(ReadOnlyViolationError, match="must be a JSON array"):
            validate_pipeline({"$match": {"status": "active"}})  # type: ignore

    def test_non_dict_stage(self):
        with pytest.raises(ReadOnlyViolationError, match="must be a JSON object"):
            validate_pipeline(["not a dict"])  # type: ignore

    def test_merge_nested_in_facet(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$merge"):
            validate_pipeline(
                [{"$facet": {"branch": [{"$match": {"status": "active"}}, {"$merge": {"into": "evil"}}]}}]
            )

    def test_out_nested_in_facet(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$out"):
            validate_pipeline([{"$facet": {"branch": [{"$match": {"status": "active"}}, {"$out": "evil"}]}}])

    def test_where_nested_in_facet_match(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$where"):
            validate_pipeline([{"$facet": {"branch": [{"$match": {"$where": "true"}}]}}])

    def test_function_nested_deeply(self):
        with pytest.raises(ReadOnlyViolationError, match="\\$function"):
            validate_pipeline(
                [
                    {
                        "$facet": {
                            "branch": [
                                {
                                    "$addFields": {
                                        "nested": {"inner": {"$function": {"body": "f()", "args": [], "lang": "js"}}}
                                    }
                                }
                            ]
                        }
                    }
                ]
            )


class TestParseJsonFilter:
    """Tests for JSON filter parsing."""

    def test_valid_json(self):
        result = parse_json_filter('{"status": "active"}')
        assert result == {"status": "active"}

    def test_empty_object(self):
        result = parse_json_filter("{}")
        assert result == {}

    def test_nested_json(self):
        result = parse_json_filter('{"age": {"$gt": 18}}')
        assert result == {"age": {"$gt": 18}}

    def test_invalid_json(self):
        with pytest.raises(ReadOnlyViolationError, match="Invalid JSON"):
            parse_json_filter("not json")

    def test_array_not_allowed(self):
        with pytest.raises(ReadOnlyViolationError, match="must be a JSON object"):
            parse_json_filter('[{"status": "active"}]')

    def test_scalar_string_not_allowed(self):
        with pytest.raises(ReadOnlyViolationError, match="must be a JSON object"):
            parse_json_filter('"just a string"')

    def test_scalar_number_not_allowed(self):
        with pytest.raises(ReadOnlyViolationError, match="must be a JSON object"):
            parse_json_filter("42")

    def test_null_not_allowed(self):
        with pytest.raises(ReadOnlyViolationError, match="must be a JSON object"):
            parse_json_filter("null")

    def test_malformed_json(self):
        with pytest.raises(ReadOnlyViolationError, match="Invalid JSON"):
            parse_json_filter('{"key": }')


class TestParseJsonPipeline:
    """Tests for JSON pipeline parsing."""

    def test_valid_pipeline(self):
        result = parse_json_pipeline('[{"$match": {"status": "active"}}]')
        assert result == [{"$match": {"status": "active"}}]

    def test_multi_stage_pipeline(self):
        result = parse_json_pipeline('[{"$match": {}}, {"$limit": 10}]')
        assert result == [{"$match": {}}, {"$limit": 10}]

    def test_invalid_json(self):
        with pytest.raises(ReadOnlyViolationError, match="Invalid JSON"):
            parse_json_pipeline("not json")

    def test_object_not_allowed(self):
        with pytest.raises(ReadOnlyViolationError, match="must be a JSON array"):
            parse_json_pipeline('{"$match": {"status": "active"}}')

    def test_scalar_not_allowed(self):
        with pytest.raises(ReadOnlyViolationError, match="must be a JSON array"):
            parse_json_pipeline('"just a string"')

    def test_malformed_json(self):
        with pytest.raises(ReadOnlyViolationError, match="Invalid JSON"):
            parse_json_pipeline("[{invalid}]")
