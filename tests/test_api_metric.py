import json
import logging
from unittest.mock import MagicMock

import responses
from prometheus_client import CollectorRegistry

from metrics.api_metric import PrefectApiMetric
from metrics.deployments import PrefectDeployments
from metrics.flow_runs import PrefectFlowRuns
from metrics.flows import PrefectFlows
from metrics.health import ExporterHealth
from metrics.work_pools import PrefectWorkPools


def _make(uri="deployments", **overrides):
    kwargs = dict(
        url="http://prefect.test/api",
        headers={"accept": "application/json"},
        max_retries=3,
        timeout=10,
        logger=logging.getLogger("test"),
        enable_pagination=True,
        pagination_limit=2,
        uri=uri,
    )
    kwargs.update(overrides)
    return PrefectApiMetric(**kwargs)


@responses.activate
def test_maintenance_503_aborts_immediately(monkeypatch):
    sleep_mock = MagicMock()
    monkeypatch.setattr("metrics.api_metric.time.sleep", sleep_mock)

    responses.add(
        responses.POST,
        "http://prefect.test/api/deployments/filter",
        status=503,
        headers={"Retry-After": "1200", "Prefect-Maintenance": "true"},
        json={"detail": "Prefect will retry this request shortly"},
    )

    api = _make()
    result = api._get_with_pagination()

    assert result == []
    # No sleeps. No retries. One call.
    assert sleep_mock.call_count == 0
    assert len(responses.calls) == 1


@responses.activate
def test_partial_results_when_retry_after_hits_mid_pagination(monkeypatch):
    monkeypatch.setattr("metrics.api_metric.time.sleep", MagicMock())

    url = "http://prefect.test/api/deployments/filter"
    responses.add(responses.POST, url, status=200, json=[{"id": "a"}, {"id": "b"}])
    responses.add(
        responses.POST,
        url,
        status=503,
        headers={"Retry-After": "1200", "Prefect-Maintenance": "true"},
        json={"detail": "maintenance"},
    )

    api = _make()
    result = api._get_with_pagination()

    assert result == [{"id": "a"}, {"id": "b"}]
    assert len(responses.calls) == 2


@responses.activate
def test_429_with_retry_after_also_aborts(monkeypatch):
    monkeypatch.setattr("metrics.api_metric.time.sleep", MagicMock())

    responses.add(
        responses.POST,
        "http://prefect.test/api/deployments/filter",
        status=429,
        headers={"Retry-After": "5"},
        json={"detail": "rate limited"},
    )

    api = _make()
    result = api._get_with_pagination()

    assert result == []
    assert len(responses.calls) == 1


@responses.activate
def test_500_without_retry_after_still_retries(monkeypatch):
    sleep_mock = MagicMock()
    monkeypatch.setattr("metrics.api_metric.time.sleep", sleep_mock)

    url = "http://prefect.test/api/deployments/filter"
    for _ in range(3):
        responses.add(responses.POST, url, status=500, json={"err": "boom"})

    api = _make(max_retries=3)
    result = api._get_with_pagination()

    assert result == []
    # 3 attempts, 2 sleeps (between attempts 0->1 and 1->2).
    assert len(responses.calls) == 3
    assert sleep_mock.call_count == 2


@responses.activate
def test_503_without_retry_after_still_retries(monkeypatch):
    """503 alone (no Retry-After header) should NOT trigger the abort path."""
    sleep_mock = MagicMock()
    monkeypatch.setattr("metrics.api_metric.time.sleep", sleep_mock)

    url = "http://prefect.test/api/deployments/filter"
    for _ in range(3):
        responses.add(responses.POST, url, status=503, json={})

    api = _make(max_retries=3)
    result = api._get_with_pagination()

    assert result == []
    assert len(responses.calls) == 3
    assert sleep_mock.call_count == 2


@responses.activate
def test_get_by_ids_chunks_to_pagination_limit():
    url = "http://prefect.test/api/deployments/filter"
    responses.add(responses.POST, url, json=[{"id": "a"}, {"id": "b"}])
    responses.add(responses.POST, url, json=[{"id": "c"}])

    result = _make(pagination_limit=2).get_by_ids(["c", "a", None, "b", "a"])

    assert result == [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    bodies = [json.loads(call.request.body) for call in responses.calls]
    assert bodies == [
        {"deployments": {"id": {"any_": ["a", "b"]}}, "limit": 2},
        {"deployments": {"id": {"any_": ["c"]}}, "limit": 2},
    ]


@responses.activate
def test_get_count():
    responses.add(responses.POST, "http://prefect.test/api/flows/count", json=42)

    assert _make(uri="flows").get_count() == 42


@responses.activate
def test_get_by_ids_stops_after_retry_after(monkeypatch):
    monkeypatch.setattr("metrics.api_metric.time.sleep", MagicMock())

    url = "http://prefect.test/api/deployments/filter"
    responses.add(
        responses.POST,
        url,
        status=503,
        headers={"Retry-After": "1200", "Prefect-Maintenance": "true"},
        json={"detail": "maintenance"},
    )
    responses.add(responses.POST, url, json=[{"id": "c"}])

    result = _make(pagination_limit=2).get_by_ids(["a", "b", "c"])

    assert result == []
    assert len(responses.calls) == 1


@responses.activate
def test_get_by_ids_stops_after_max_retries(monkeypatch):
    monkeypatch.setattr("metrics.api_metric.time.sleep", MagicMock())

    url = "http://prefect.test/api/deployments/filter"
    responses.add(responses.POST, url, json=[{"id": "a"}, {"id": "b"}])
    responses.add(responses.POST, url, status=500, json={"err": "boom"})
    responses.add(responses.POST, url, json=[{"id": "e"}])

    result = _make(max_retries=1, pagination_limit=2).get_by_ids(
        ["a", "b", "c", "d", "e"]
    )

    assert result == [{"id": "a"}, {"id": "b"}]
    assert len(responses.calls) == 2


@responses.activate
def test_get_count_returns_none_on_failure(monkeypatch):
    monkeypatch.setattr("metrics.api_metric.time.sleep", MagicMock())

    url = "http://prefect.test/api/flows/count"
    for _ in range(3):
        responses.add(responses.POST, url, status=500, json={"err": "boom"})

    assert _make(uri="flows", max_retries=3).get_count() is None
    assert len(responses.calls) == 3


@responses.activate
def test_get_count_returns_none_after_retry_after():
    responses.add(
        responses.POST,
        "http://prefect.test/api/flows/count",
        status=429,
        headers={"Retry-After": "5"},
        json={"detail": "rate limited"},
    )

    assert _make(uri="flows").get_count() is None
    assert len(responses.calls) == 1


def _listing_kwargs(registry, **overrides):
    kwargs = dict(
        url="http://prefect.test/api",
        headers={},
        max_retries=3,
        timeout=10,
        logger=logging.getLogger("test"),
        enable_pagination=True,
        pagination_limit=2,
        health=ExporterHealth(registry),
    )
    kwargs.update(overrides)
    return kwargs


def _bodies():
    return [json.loads(call.request.body) for call in responses.calls]


def _truncated(registry, endpoint):
    return registry.get_sample_value(
        "prefect_exporter_poll_truncated_total", {"endpoint": endpoint}
    )


@responses.activate
def test_deployments_page_by_id_cursor_from_the_previous_last_id():
    registry = CollectorRegistry()
    url = "http://prefect.test/api/deployments/filter"
    responses.add(responses.POST, url, json=[{"id": "f"}, {"id": "e"}])
    responses.add(responses.POST, url, json=[{"id": "d"}, {"id": "c"}])
    responses.add(responses.POST, url, json=[{"id": "b"}])

    listing = PrefectDeployments(**_listing_kwargs(registry)).get_deployments_info()

    assert listing == [{"id": i} for i in "fedcb"]
    assert listing.complete is True
    assert _bodies() == [
        {"sort": "ID_DESC", "limit": 2, "offset": 0},
        {
            "sort": "ID_DESC",
            "limit": 2,
            "offset": 0,
            "deployments": {"id": {"lt_": "e"}},
        },
        {
            "sort": "ID_DESC",
            "limit": 2,
            "offset": 0,
            "deployments": {"id": {"lt_": "c"}},
        },
    ]


@responses.activate
def test_cursor_merges_into_the_callers_filter_for_the_same_key():
    registry = CollectorRegistry()
    url = "http://prefect.test/api/deployments/filter"
    responses.add(responses.POST, url, json=[{"id": "f"}, {"id": "e"}])
    responses.add(responses.POST, url, json=[])
    caller_filter = {"deployments": {"id": {"any_": ["e", "f"]}, "paused": True}}

    PrefectDeployments(**_listing_kwargs(registry))._get_with_pagination(caller_filter)

    assert _bodies()[1]["deployments"] == {
        "id": {"any_": ["e", "f"], "lt_": "e"},
        "paused": True,
    }
    assert caller_filter == {
        "deployments": {"id": {"any_": ["e", "f"]}, "paused": True}
    }


@responses.activate
def test_422_on_the_first_cursor_page_falls_back_to_offset_once_per_process():
    registry = CollectorRegistry()
    url = "http://prefect.test/api/flows/filter"
    responses.add(responses.POST, url, status=422, json={"detail": "bad sort"})
    responses.add(responses.POST, url, json=[{"id": "a"}, {"id": "b"}])
    responses.add(responses.POST, url, json=[{"id": "c"}])
    responses.add(responses.POST, url, json=[])
    responses.add(responses.POST, url, json=[{"id": "a"}])
    responses.add(responses.POST, url, json=[])
    flows = PrefectFlows(**_listing_kwargs(registry))

    first = flows.get_flows_info()
    second = flows.get_flows_info()

    assert first == [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    assert first.complete is True
    assert second == [{"id": "a"}]
    assert second.complete is True
    assert _bodies() == [
        {"sort": "ID_DESC", "limit": 2, "offset": 0},
        {"sort": "NAME_ASC", "limit": 2, "offset": 0},
        {"sort": "NAME_ASC", "limit": 2, "offset": 2},
        {"sort": "NAME_ASC", "limit": 2, "offset": 4},
        {"sort": "NAME_ASC", "limit": 2, "offset": 0},
        {"sort": "NAME_ASC", "limit": 2, "offset": 2},
    ]
    assert (
        registry.get_sample_value(
            "prefect_exporter_api_errors_total",
            {"endpoint": "/flows/filter", "status": "422"},
        )
        is None
    )


@responses.activate
def test_cursor_fallback_log_carries_the_start_of_the_422_body(caplog):
    registry = CollectorRegistry()
    url = "http://prefect.test/api/flows/filter"
    detail = "limit must be at most 200 " + "x" * 300
    responses.add(responses.POST, url, status=422, json={"detail": detail})
    responses.add(responses.POST, url, json=[])

    with caplog.at_level(logging.INFO):
        PrefectFlows(**_listing_kwargs(registry)).get_flows_info()

    body = json.dumps({"detail": detail})
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.INFO] == [
        f"/flows/filter refused cursor paging; paging by offset: {body[:200]}"
    ]


@responses.activate
def test_retry_after_on_the_first_cursor_page_keeps_the_cursor_for_the_next_poll():
    registry = CollectorRegistry()
    url = "http://prefect.test/api/deployments/filter"
    responses.add(
        responses.POST,
        url,
        status=503,
        headers={"Retry-After": "1200"},
        json={"detail": "Prefect will retry this request shortly"},
    )
    responses.add(responses.POST, url, json=[])
    deployments = PrefectDeployments(**_listing_kwargs(registry))

    listing = deployments.get_deployments_info()

    assert len(responses.calls) == 1
    assert listing == []
    assert listing.complete is False
    assert _truncated(registry, "/deployments/filter") == 1
    assert deployments.cursor_unsupported is False

    deployments.get_deployments_info()

    assert _bodies()[1] == {"sort": "ID_DESC", "limit": 2, "offset": 0}


@responses.activate
def test_422_after_the_first_cursor_page_marks_the_listing_incomplete(monkeypatch):
    monkeypatch.setattr("metrics.api_metric.time.sleep", MagicMock())
    registry = CollectorRegistry()
    url = "http://prefect.test/api/deployments/filter"
    responses.add(responses.POST, url, json=[{"id": "f"}, {"id": "e"}])
    for _ in range(3):
        responses.add(responses.POST, url, status=422, json={"detail": "bad"})
    deployments = PrefectDeployments(**_listing_kwargs(registry))

    listing = deployments.get_deployments_info()

    assert listing == [{"id": "f"}, {"id": "e"}]
    assert listing.complete is False
    assert deployments.cursor_unsupported is False
    assert _truncated(registry, "/deployments/filter") == 1


@responses.activate
def test_failure_mid_cursor_marks_the_listing_incomplete(monkeypatch):
    monkeypatch.setattr("metrics.api_metric.time.sleep", MagicMock())
    registry = CollectorRegistry()
    url = "http://prefect.test/api/deployments/filter"
    responses.add(responses.POST, url, json=[{"id": "f"}, {"id": "e"}])
    for _ in range(3):
        responses.add(responses.POST, url, status=500)

    listing = PrefectDeployments(**_listing_kwargs(registry)).get_deployments_info()

    assert listing == [{"id": "f"}, {"id": "e"}]
    assert listing.complete is False
    assert len(responses.calls) == 4
    assert _truncated(registry, "/deployments/filter") == 1


@responses.activate
def test_cursor_stops_when_the_server_ignores_it(caplog):
    registry = CollectorRegistry()
    url = "http://prefect.test/api/flows/filter"
    for _ in range(2):
        responses.add(responses.POST, url, json=[{"id": "f"}, {"id": "e"}])
    responses.add(responses.POST, url, json=[{"id": "a"}])

    with caplog.at_level(logging.WARNING):
        listing = PrefectFlows(**_listing_kwargs(registry)).get_flows_info()

    assert listing == [{"id": "f"}, {"id": "e"}]
    assert listing.complete is False
    assert len(responses.calls) == 2
    assert _truncated(registry, "/flows/filter") == 1
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        "/flows/filter ignored the id cursor; stopping with a partial listing"
    ]


@responses.activate
def test_deployments_without_pagination_read_one_offset_page():
    registry = CollectorRegistry()
    url = "http://prefect.test/api/deployments/filter"
    responses.add(responses.POST, url, json=[{"id": "a"}])

    PrefectDeployments(
        **_listing_kwargs(registry, enable_pagination=False)
    ).get_deployments_info()

    assert _bodies() == [{"limit": 2, "offset": 0, "sort": "NAME_ASC"}]


@responses.activate
def test_work_pools_page_by_offset():
    registry = CollectorRegistry()
    url = "http://prefect.test/api/work_pools/filter"
    responses.add(responses.POST, url, json=[{"id": "a"}, {"id": "b"}])
    responses.add(responses.POST, url, json=[{"id": "c"}])
    responses.add(responses.POST, url, json=[])

    listing = PrefectWorkPools(**_listing_kwargs(registry)).get_work_pools_info()

    assert listing == [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    assert _bodies() == [
        {"limit": 2, "offset": 0},
        {"limit": 2, "offset": 2},
        {"limit": 2, "offset": 4},
    ]


@responses.activate
def test_drop_fields_removed_from_offset_pages():
    url = "http://prefect.test/api/flow_runs/filter"
    responses.add(
        responses.POST,
        url,
        status=200,
        json=[
            {"id": "a", "parameters": {"big": "x" * 1000}, "name": "run-a"},
            {"id": "b", "parameters": {"big": "y"}, "name": "run-b"},
        ],
    )
    responses.add(responses.POST, url, status=200, json=[])

    api = _make(uri="flow_runs")
    api.drop_fields = ("parameters",)

    assert api._get_with_pagination() == [
        {"id": "a", "name": "run-a"},
        {"id": "b", "name": "run-b"},
    ]


@responses.activate
def test_drop_fields_removed_from_cursor_pages():
    url = "http://prefect.test/api/flow_runs/filter"
    responses.add(
        responses.POST,
        url,
        status=200,
        json=[{"id": "b", "parameters": {"p": 1}}, {"id": "a", "parameters": {"p": 2}}],
    )
    responses.add(responses.POST, url, status=200, json=[])

    api = _make(uri="flow_runs")
    api.cursor_key = "flow_runs"
    api.drop_fields = ("parameters",)

    assert api._get_with_pagination() == [{"id": "b"}, {"id": "a"}]


@responses.activate
def test_items_untouched_when_no_drop_fields():
    url = "http://prefect.test/api/deployments/filter"
    responses.add(responses.POST, url, status=200, json=[{"id": "a", "parameters": {}}])
    responses.add(responses.POST, url, status=200, json=[])

    assert _make()._get_with_pagination() == [{"id": "a", "parameters": {}}]


def test_flow_runs_drop_parameters():
    assert "parameters" in PrefectFlowRuns.drop_fields
