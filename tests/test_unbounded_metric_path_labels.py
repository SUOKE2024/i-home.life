"""Unmatched request paths must not become permanent Prometheus labels.

The request tracker records http_requests_total and http_request_duration_seconds
for every /api and /ws call. When no route matches, the label must be one fixed
value shared by every unmatched path. A distinct label per raw path is retained
for the life of the process.

These tests fail while that behavior is present.
"""
import uuid

import pytest
from httpx import AsyncClient
from prometheus_client import Histogram
from prometheus_client.metrics import MetricWrapperBase

from app.config import get_settings
from app.metrics import http_request_duration_seconds, http_requests_total
from app.middleware.rate_limit import reset_rate_limit_store

# One fixed label is the only acceptable cardinality for unmatched paths.
_MAX_UNMATCHED_PATH_LABELS = 1


def _path_labels(metric: MetricWrapperBase) -> set[str]:
    """Path labels still stored on the metric after the request has finished."""
    labels: set[str] = set()
    for family in metric.collect():
        for sample in family.samples:
            path = sample.labels.get("path")
            if path is not None and not sample.name.endswith("_created"):
                labels.add(path)
    return labels


def _assert_unmatched_paths_collapsed(
    metric: MetricWrapperBase,
    before: set[str],
    raw_paths: list[str],
) -> None:
    """New series from this burst must not include attacker-controlled paths."""
    added = _path_labels(metric) - before
    assert len(added) <= _MAX_UNMATCHED_PATH_LABELS, added
    for raw_path in raw_paths:
        assert raw_path not in _path_labels(metric)


async def _get_unmatched(client: AsyncClient, path: str, headers: dict[str, str] | None = None):
    response = await client.get(path, headers=headers)
    # Unmatched HTTP routes are 404. Rate limiting refuses before routing with 429.
    # Either status still reaches the tracker; neither may create a path series.
    assert response.status_code in (404, 429)
    return response


@pytest.mark.asyncio
async def test_unmatched_api_paths_do_not_create_permanent_series(client: AsyncClient):
    """GET /api/<new segment> must not add a counter or histogram series per path.

    No credentials. The series are read after the response returns, so a label
    that survives the request is a permanent in-process time series.
    """
    raw_paths = [f"/api/unmatched-{uuid.uuid4().hex}" for _ in range(5)]
    before_counter = _path_labels(http_requests_total)
    before_histogram = _path_labels(http_request_duration_seconds)

    for raw_path in raw_paths:
        response = await _get_unmatched(client, raw_path)
        assert response.status_code == 404

    _assert_unmatched_paths_collapsed(http_requests_total, before_counter, raw_paths)
    _assert_unmatched_paths_collapsed(
        http_request_duration_seconds, before_histogram, raw_paths
    )
    # Histogram children are the larger allocation (one bucket series each).
    assert isinstance(http_request_duration_seconds, Histogram)


@pytest.mark.asyncio
async def test_unmatched_api_post_paths_do_not_create_permanent_series(client: AsyncClient):
    """POST shares the same tracker. A new body path must not add a series."""
    raw_paths = [f"/api/unmatched-post-{uuid.uuid4().hex}" for _ in range(3)]
    before_counter = _path_labels(http_requests_total)
    before_histogram = _path_labels(http_request_duration_seconds)

    for raw_path in raw_paths:
        response = await client.post(raw_path)
        assert response.status_code in (404, 405, 429)

    _assert_unmatched_paths_collapsed(http_requests_total, before_counter, raw_paths)
    _assert_unmatched_paths_collapsed(
        http_request_duration_seconds, before_histogram, raw_paths
    )


@pytest.mark.asyncio
async def test_rate_limited_unmatched_paths_still_share_one_label(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Requests refused with 429 are still tracked and must not keep the raw path.

    The default limit is per address. Paths past that limit are a separate
    status, and they must collapse onto the same fixed label as other misses.
    """
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_per_minute", 2)
    reset_rate_limit_store()

    raw_paths = [f"/api/limited-{uuid.uuid4().hex}" for _ in range(5)]
    headers = {"X-Forwarded-For": "203.0.113.50"}
    before_counter = _path_labels(http_requests_total)
    before_histogram = _path_labels(http_request_duration_seconds)

    statuses = []
    for raw_path in raw_paths:
        response = await _get_unmatched(client, raw_path, headers=headers)
        statuses.append(response.status_code)

    assert statuses[:2] == [404, 404]
    assert statuses[2:] == [429, 429, 429]
    _assert_unmatched_paths_collapsed(http_requests_total, before_counter, raw_paths)
    _assert_unmatched_paths_collapsed(
        http_request_duration_seconds, before_histogram, raw_paths
    )


@pytest.mark.asyncio
async def test_unmatched_ws_http_paths_do_not_create_permanent_series(client: AsyncClient):
    """HTTP GET /ws/<segment> does not match the websocket route and is tracked.

    The public nginx config proxies every path under /ws/ to the application.
    """
    raw_paths = [f"/ws/unmatched-{uuid.uuid4().hex}" for _ in range(3)]
    before_counter = _path_labels(http_requests_total)
    before_histogram = _path_labels(http_request_duration_seconds)

    for raw_path in raw_paths:
        response = await _get_unmatched(client, raw_path)
        assert response.status_code == 404

    _assert_unmatched_paths_collapsed(http_requests_total, before_counter, raw_paths)
    _assert_unmatched_paths_collapsed(
        http_request_duration_seconds, before_histogram, raw_paths
    )


@pytest.mark.asyncio
async def test_matched_route_keeps_route_template(client: AsyncClient):
    """A route that matches must keep its template, including the path parameter."""
    project_id = "123e4567-e89b-12d3-a456-426614174000"
    raw_path = f"/api/projects/{project_id}"
    template = "/api/projects/{project_id}"

    response = await client.get(raw_path)
    assert response.status_code == 401

    for metric in (http_requests_total, http_request_duration_seconds):
        labels = _path_labels(metric)
        assert raw_path not in labels
        assert template in labels
