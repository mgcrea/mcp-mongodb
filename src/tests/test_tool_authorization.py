"""How the tools behave once the guard is wired in.

The call *ordering* is what is under test here, not the policy semantics — those live in
mcp-policy-guard's own suite. Specifically: nothing may open a MongoDB connection before the
decision has been made, the resources submitted are the ones the module's comments claim, and
a tool nobody has configured behaves exactly as it did before the guard was a dependency.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from mcp_policy_guard import UNDETERMINED, Decision, PolicyDenied, PolicyUnavailable

import mcp_mongodb.tools.mongodb as tools

ALLOWED = Decision(decision="allow", effect="allow", enforcing=True, reason="ok")

GUARD_VARS = (
    "MCP_REQUIRE_AUTH",
    "MCP_AUTH_ISSUER",
    "MCP_TOOL_ID",
    "MCP_POLICY_URL",
    "MCP_POLICY_FAIL_MODE",
)


class FakeCursor:
    def __init__(self, documents):
        self._documents = list(documents)

    def sort(self, *_args):
        return self

    def limit(self, n):
        return FakeCursor(self._documents[:n])

    def max_time_ms(self, _ms):
        return self

    def __iter__(self):
        return iter(self._documents)


class FakeCollection:
    def __init__(self, documents):
        self.documents = list(documents)

    def find(self, *_args, **_kwargs):
        return FakeCursor(self.documents)

    def aggregate(self, _pipeline, **_kwargs):
        return list(self.documents)

    def estimated_document_count(self):
        return len(self.documents)


class FakeDatabase:
    def __init__(self, collections):
        self._collections = {name: FakeCollection(docs) for name, docs in collections.items()}

    def __getitem__(self, name):
        return self._collections.get(name, FakeCollection([]))

    def list_collection_names(self):
        return list(self._collections)


class FakeClient:
    def __init__(self, collections):
        self._db = FakeDatabase(collections)

    def __getitem__(self, _name):
        return self._db


class StubMCP:
    """Captures the tool functions `register_mongo_tools` decorates."""

    def __init__(self):
        self.tools: dict[str, object] = {}

    def tool(self, *_args, **_kwargs):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture
def call(monkeypatch):
    """Invoke one tool with a fake MongoDB behind it.

    `pymongo.MongoClient` is the seam rather than the module's private `_get_database`, which
    is a closure created inside `register_mongo_tools` and cannot be reached from here.
    """

    def _call(tool_name: str, *args, collections=None, connect=None, **kwargs):
        connect_fn = connect or MagicMock(return_value=FakeClient(collections or {}))
        monkeypatch.setattr(tools.pymongo, "MongoClient", connect_fn)

        stub = StubMCP()
        tools.register_mongo_tools(stub)
        return asyncio.run(stub.tools[tool_name](*args, **kwargs))

    return _call


@pytest.fixture
def never_connects():
    return MagicMock(side_effect=AssertionError("opened a MongoDB connection on a denial"))


@pytest.fixture
def allow(monkeypatch):
    """Stub `guard.require` to allow, returning the mock so call args can be asserted."""
    require = MagicMock(return_value=ALLOWED)
    monkeypatch.setattr(tools.guard, "require", require)
    return require


def _submitted(require) -> set[str] | object:
    resources = require.call_args.args[1]
    if resources is UNDETERMINED:
        return UNDETERMINED
    return {str(resource) for resource in resources}


class TestFindAuthorization:
    def test_a_denied_find_never_opens_a_connection(self, call, monkeypatch, never_connects):
        # The most important assertion in this file. A check that ran *after* the query
        # would have already read the documents it exists to prevent reading.
        monkeypatch.setattr(
            tools.guard,
            "require",
            MagicMock(side_effect=PolicyDenied("denied", resources=("mongo_collection:payroll",))),
        )
        result = call("mongo_find", "payroll", connect=never_connects)
        assert "do not have access to payroll" in result
        never_connects.assert_not_called()

    def test_submits_the_collection_named_in_the_argument(self, call, allow):
        call("mongo_find", "orders", collections={"orders": [{"a": 1}]})
        # Given, not parsed: the `collection` argument is the whole read set for a find.
        assert _submitted(allow) == {"mongo_collection:orders"}

    def test_submits_the_function_name_so_rules_can_scope_to_it(self, call, allow):
        call("mongo_find", "orders", collections={"orders": []})
        assert allow.call_args.args[0] == "mongo_find"

    def test_the_collection_name_is_submitted_verbatim(self, call, allow):
        # Matching is case-insensitive glob, so the exact name matches a rule however the
        # rule was written — while keeping the audit record truthful. MongoDB collection
        # names are case-sensitive, so mangling them here would misreport what was asked for.
        call("mongo_find", "PayRoll", collections={"PayRoll": []})
        assert _submitted(allow) == {"mongo_collection:PayRoll"}

    def test_read_only_validation_still_runs_first(self, call, monkeypatch, never_connects):
        # A deny-list over operators is not policy, and has to stay ahead of it.
        require = MagicMock()
        monkeypatch.setattr(tools.guard, "require", require)
        result = call("mongo_find", "orders", '{"$where": "1 == 1"}', connect=never_connects)
        assert result.startswith("Error:")
        require.assert_not_called()
        never_connects.assert_not_called()

    def test_an_allowed_find_returns_its_documents(self, call, allow):
        result = call("mongo_find", "orders", collections={"orders": [{"a": 1}]})
        assert "Found 1 document(s) in 'orders'" in result

    def test_an_outage_is_not_reported_as_a_permissions_problem(self, call, monkeypatch, never_connects):
        # `PolicyUnavailable` subclasses `PolicyDenied` so the fail-closed path cannot be
        # forgotten — but telling someone they lack permission while the PDP is down sends
        # them to request access they already hold.
        monkeypatch.setattr(
            tools.guard, "require", MagicMock(side_effect=PolicyUnavailable("decision point refused (HTTP 503)"))
        )
        result = call("mongo_find", "orders", connect=never_connects)
        assert "temporarily unavailable" in result
        assert "do not have access" not in result
        never_connects.assert_not_called()


class TestAggregateAuthorization:
    """The decision this whole change turns on.

    `collection` names where the pipeline starts, not what it reads. Every assertion here is
    a way a pipeline could otherwise launder access to a collection the caller may not read.
    """

    def test_a_lookup_is_authorized_as_a_read_of_the_joined_collection(self, call, allow):
        call(
            "mongo_aggregate",
            "orders",
            '[{"$lookup": {"from": "payroll", "localField": "e", "foreignField": "_id", "as": "p"}}]',
            collections={"orders": []},
        )
        # Submitting `orders` alone would have been answered "allow", correctly, to a
        # question that was not the one that mattered.
        assert _submitted(allow) == {"mongo_collection:orders", "mongo_collection:payroll"}

    def test_a_union_with_is_authorized_too(self, call, allow):
        call("mongo_aggregate", "orders", '[{"$unionWith": "archive"}]', collections={"orders": []})
        assert _submitted(allow) == {"mongo_collection:orders", "mongo_collection:archive"}

    def test_a_lookup_buried_in_a_facet_is_authorized(self, call, allow):
        call(
            "mongo_aggregate",
            "orders",
            '[{"$facet": {"j": [{"$lookup": {"from": "payroll", "as": "p"}}]}}]',
            collections={"orders": []},
        )
        assert _submitted(allow) == {"mongo_collection:orders", "mongo_collection:payroll"}

    def test_an_undeterminable_target_submits_UNDETERMINED_not_an_empty_list(self, call, allow, monkeypatch):
        """`[]` here would convert the extractor's failure into an allow.

        `[]` means "this call touches nothing in particular" and is decided on the rules'
        function-level match alone — which for a pipeline whose targets could not be read is
        exactly the laundering the extraction exists to prevent.
        """
        # `$out` is refused outright in read-only mode, so this is the read-write shape.
        monkeypatch.setenv("MONGODB_READONLY", "false")
        call(
            "mongo_aggregate",
            "orders",
            '[{"$out": {"db": "otherdb", "coll": "orders"}}]',
            collections={"orders": []},
        )
        assert _submitted(allow) is UNDETERMINED

    def test_a_denied_pipeline_never_opens_a_connection(self, call, monkeypatch, never_connects):
        monkeypatch.setattr(
            tools.guard,
            "require",
            MagicMock(side_effect=PolicyDenied("denied", resources=("mongo_collection:payroll",))),
        )
        result = call(
            "mongo_aggregate",
            "orders",
            '[{"$lookup": {"from": "payroll", "as": "p"}}]',
            connect=never_connects,
        )
        assert "do not have access to payroll" in result
        never_connects.assert_not_called()

    def test_read_only_validation_still_runs_first(self, call, monkeypatch, never_connects):
        require = MagicMock()
        monkeypatch.setattr(tools.guard, "require", require)
        result = call("mongo_aggregate", "orders", '[{"$out": "copy"}]', connect=never_connects)
        assert result.startswith("Error:")
        require.assert_not_called()
        never_connects.assert_not_called()


class TestDiscoveryScoping:
    def test_list_collections_hides_denied_names(self, call, monkeypatch):
        monkeypatch.setattr(
            tools.guard,
            "filter_resources",
            lambda _kind, values, **_kw: [v for v in values if v != "payroll"],
        )
        result = call("mongo_list_collections", collections={"orders": [], "payroll": [], "customers": []})
        assert "orders" in result and "customers" in result
        # No count, no placeholder, no "1 hidden" — the denied name must not be inferable
        # from the response at all.
        assert "payroll" not in result
        assert "hidden" not in result.lower()

    def test_list_collections_looks_empty_when_everything_is_denied(self, call, monkeypatch):
        monkeypatch.setattr(tools.guard, "filter_resources", lambda _kind, _values, **_kw: [])
        denied = call("mongo_list_collections", collections={"orders": [], "payroll": []})

        monkeypatch.setattr(tools.guard, "filter_resources", lambda _kind, values, **_kw: list(values))
        genuinely_empty = call("mongo_list_collections", collections={})

        # Byte-identical to a genuinely empty database.
        assert denied == genuinely_empty

    def test_list_collections_refuses_when_the_function_itself_is_denied(self, call, monkeypatch):
        # Answering a forbidden call with an empty list would read as "you may list, there is
        # simply nothing here" — a different and false statement. Naming no collection, this
        # is not an enumeration oracle.
        monkeypatch.setattr(tools.guard, "filter_resources", MagicMock(side_effect=PolicyDenied("no rule matched")))
        result = call("mongo_list_collections", collections={"orders": []})
        assert result.startswith("Error:")

    def test_describe_authorizes_before_it_samples(self, call, monkeypatch, never_connects):
        monkeypatch.setattr(tools.guard, "require", MagicMock(side_effect=PolicyDenied("denied")))
        result = call("mongo_describe_collection", "payroll", 5, connect=never_connects)
        never_connects.assert_not_called()
        assert result == "Collection 'payroll' is empty"

    def test_describe_denial_is_indistinguishable_from_absence(self, call, monkeypatch):
        monkeypatch.setattr(tools.guard, "require", MagicMock(side_effect=PolicyDenied("denied")))
        denied = call("mongo_describe_collection", "payroll", 5)

        monkeypatch.setattr(tools.guard, "require", lambda *_a, **_k: ALLOWED)
        # An unknown collection in MongoDB is indistinguishable from an empty one: it yields
        # no documents. Distinguishing a denial from either would confirm the collection is
        # real — the oracle that filtering `mongo_list_collections` exists to avoid, rebuilt
        # one name at a time.
        absent = call("mongo_describe_collection", "payroll", 5, collections={})

        assert denied == absent

    def test_describe_submits_the_collection_it_was_given(self, call, allow):
        call("mongo_describe_collection", "orders", 5, collections={"orders": [{"a": 1}]})
        assert _submitted(allow) == {"mongo_collection:orders"}


class TestUnconfiguredGuardIsANoOp:
    """The constraint that protects the deployment with no `MCP_*` variables set.

    The single worker running this image — `kns-default-staging/ngen-mongodb-tool-staging` —
    has no identity flags, so the platform injects no `MCP_*` variables at all, and it tracks
    the floating `:latest` tag: it picks this build up on its next cold start with no redeploy
    and no approval gate. Adding this dependency must be invisible to it.

    The failure mode is not hypothetical: mcp-policy-guard's own suite carries a regression
    test for the outage where a tool picked the guard up through a dependency update and
    started answering `401 Guard has no issuer configured`.
    """

    @pytest.fixture(autouse=True)
    def _no_guard_configuration(self, monkeypatch):
        for var in GUARD_VARS:
            monkeypatch.delenv(var, raising=False)

    def test_a_find_still_works(self, call):
        # The real `Guard`, not a stub: the point is that the unconfigured path allows.
        result = call("mongo_find", "orders", collections={"orders": [{"a": 1}]})
        assert "Found 1 document(s) in 'orders'" in result

    def test_an_aggregation_still_works(self, call):
        result = call(
            "mongo_aggregate",
            "orders",
            '[{"$lookup": {"from": "payroll", "as": "p"}}]',
            collections={"orders": [{"a": 1}]},
        )
        assert "Aggregation returned 1 result(s) from 'orders'" in result

    def test_an_undeterminable_pipeline_still_runs_when_nothing_is_governing_it(self, call, monkeypatch):
        """The reason `mongo_aggregate` passes `UNDETERMINED` rather than returning early.

        `evaluate()` checks `policy_enabled` *before* it inspects the sentinel, so with no PDP
        configured `UNDETERMINED` short-circuits to allow. An early return would instead
        refuse every pipeline this extractor cannot understand on a deployment where no policy
        exists at all — a parser limitation turned into an outage on merge day.
        """
        monkeypatch.setenv("MONGODB_READONLY", "false")
        result = call(
            "mongo_aggregate",
            "orders",
            '[{"$out": {"db": "otherdb", "coll": "orders"}}]',
            collections={"orders": [{"a": 1}]},
        )
        assert "Aggregation returned 1 result(s) from 'orders'" in result

    def test_listing_collections_still_shows_them_all(self, call):
        result = call("mongo_list_collections", collections={"orders": [], "payroll": []})
        assert "orders" in result and "payroll" in result

    def test_describing_a_collection_still_works(self, call):
        result = call("mongo_describe_collection", "orders", 5, collections={"orders": [{"a": 1}]})
        assert "Collection: orders" in result

    def test_the_guard_reports_itself_inert(self):
        from mcp_policy_guard import GuardConfig

        config = GuardConfig.from_env()
        # No bearer demanded, no PDP consulted. `sse_allowed` stays True, so this deployment
        # keeps the transport list it advertises today.
        assert config.require_auth is False
        assert config.policy_enabled is False
        assert config.sse_allowed is True
