#!/usr/bin/env python3
# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for VisdomProfilerLogger."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from visdom.loggers.profiler import VisdomProfilerLogger

pytestmark = pytest.mark.unit


def event(key="aten::linear", **kwargs):
    values = {
        "key": key,
        "count": 2,
        "cpu_time_total": 2000.0,
        "self_cpu_time_total": 1000.0,
        "device_time_total": 0.0,
        "cpu_memory_usage": 0,
        "device_memory_usage": 0,
    }
    values.update(kwargs)
    return SimpleNamespace(**values)


def profiler(*events):
    return SimpleNamespace(key_averages=lambda: list(events))


def mock_viz(env="main"):
    viz = Mock()
    viz.env = env
    return viz


class TestInit:
    def test_explicit_env(self):
        logger = VisdomProfilerLogger(mock_viz(), env="training")
        assert logger.env == "training"

    def test_uses_existing_viz_env(self):
        logger = VisdomProfilerLogger(mock_viz("existing"))
        assert logger.env == "existing"

    def test_generates_env_when_viz_env_is_main(self):
        logger = VisdomProfilerLogger(mock_viz())
        assert logger.env.startswith("profiler_")

    @pytest.mark.parametrize("value", [True, False, 1.5, "5", None])
    def test_rejects_invalid_top_k_type(self, value):
        with pytest.raises(TypeError, match="top_k"):
            VisdomProfilerLogger(mock_viz(), top_k=value)

    @pytest.mark.parametrize("value", [0, -1])
    def test_rejects_non_positive_top_k(self, value):
        with pytest.raises(ValueError, match="top_k"):
            VisdomProfilerLogger(mock_viz(), top_k=value)


class TestEventExtraction:
    def test_extracts_cpu_statistics(self):
        result = VisdomProfilerLogger._extract_events(
            profiler(event(key="aten::matmul", count=4))
        )
        assert result[0]["name"] == "aten::matmul"
        assert result[0]["count"] == 4
        assert result[0]["cpu_time"] == 2000.0
        assert result[0]["self_cpu_time"] == 1000.0

    def test_extracts_device_statistics(self):
        result = VisdomProfilerLogger._extract_events(
            profiler(event(device_time_total=5000, device_memory_usage=2048))
        )
        assert result[0]["device_time"] == 5000
        assert result[0]["device_memory"] == 2048

    def test_supports_legacy_cuda_attributes(self):
        legacy_event = SimpleNamespace(
            key="aten::matmul",
            count=1,
            cpu_time_total=1000,
            self_cpu_time_total=500,
            cuda_time_total=3000,
            cpu_memory_usage=0,
            cuda_memory_usage=4096,
        )
        result = VisdomProfilerLogger._extract_events(profiler(legacy_event))
        assert result[0]["device_time"] == 3000
        assert result[0]["device_memory"] == 4096

    def test_missing_statistics_default_to_zero(self):
        result = VisdomProfilerLogger._extract_events(
            profiler(SimpleNamespace(key="aten::relu"))
        )
        assert result[0]["count"] == 0
        assert result[0]["cpu_time"] == 0
        assert result[0]["device_time"] == 0
        assert result[0]["cpu_memory"] == 0

    def test_non_finite_statistics_are_ignored(self):
        result = VisdomProfilerLogger._extract_events(
            profiler(event(cpu_time_total=float("nan")))
        )
        assert result[0]["cpu_time"] == 0

    def test_events_are_sorted_by_execution_time(self):
        slow_cpu = event(key="slow_cpu", cpu_time_total=100)
        slow_device = event(key="slow_device", device_time_total=200)
        fast = event(key="fast", cpu_time_total=20, device_time_total=10)

        result = VisdomProfilerLogger._extract_events(
            profiler(slow_cpu, fast, slow_device)
        )
        assert [item["name"] for item in result] == [
            "slow_device",
            "slow_cpu",
            "fast",
        ]

    def test_rejects_invalid_profiler(self):
        with pytest.raises(TypeError, match="key_averages"):
            VisdomProfilerLogger._extract_events(object())


class TestLog:
    def test_empty_profile_warns_without_plotting(self):
        viz = mock_viz()
        logger = VisdomProfilerLogger(viz)

        with pytest.warns(UserWarning, match="no profiler events"):
            result = logger.log(profiler())

        assert result == []
        viz.table.assert_not_called()
        viz.bar.assert_not_called()

    def test_cpu_only_profile_creates_table_and_cpu_chart(self):
        viz = mock_viz()
        logger = VisdomProfilerLogger(viz)

        logger.log(profiler(event()))

        viz.table.assert_called_once()
        assert viz.bar.call_count == 1
        assert viz.bar.call_args.kwargs["win"] == "profiler_cpu_time"

    def test_device_and_memory_charts_are_created(self):
        viz = mock_viz()
        logger = VisdomProfilerLogger(viz)

        logger.log(
            profiler(
                event(
                    device_time_total=5000,
                    cpu_memory_usage=1024 * 1024,
                    device_memory_usage=2 * 1024 * 1024,
                )
            )
        )

        assert viz.table.call_count == 1
        assert viz.bar.call_count == 3
        assert viz.bar.call_args_list[1].kwargs["win"] == "profiler_device_time"
        assert viz.bar.call_args_list[2].kwargs["win"] == "profiler_memory"

    def test_top_k_limits_displayed_events(self):
        viz = mock_viz()
        logger = VisdomProfilerLogger(viz, top_k=2)

        result = logger.log(
            profiler(
                event(key="first", cpu_time_total=100),
                event(key="second", device_time_total=200),
                event(key="third", cpu_time_total=50),
            )
        )

        assert len(result) == 2
        assert [item["name"] for item in result] == ["second", "first"]

    def test_custom_window_ids_are_used(self):
        viz = mock_viz()
        logger = VisdomProfilerLogger(
            viz,
            summary_win="summary",
            cpu_win="cpu",
        )

        logger.log(profiler(event()))

        assert viz.table.call_args.kwargs["win"] == "summary"
        assert viz.bar.call_args.kwargs["win"] == "cpu"

    def test_returns_normalized_statistics(self):
        logger = VisdomProfilerLogger(mock_viz())
        result = logger.log(profiler(event(key="aten::relu", count=3)))

        assert result[0]["name"] == "aten::relu"
        assert result[0]["count"] == 3

    def test_cpu_and_device_charts_are_ranked_independently(self):
        viz = mock_viz()
        logger = VisdomProfilerLogger(viz, top_k=1)

        cpu_heavy = event(
            key="cpu_heavy",
            cpu_time_total=9000,
            device_time_total=10,
        )
        device_heavy = event(
            key="device_heavy",
            cpu_time_total=100,
            device_time_total=8000,
        )

        result = logger.log(profiler(cpu_heavy, device_heavy))

        # The summary uses combined CPU/device execution-time ranking.
        assert result[0]["name"] == "cpu_heavy"

        # Each chart independently selects its top operator.
        assert viz.bar.call_count == 2

        cpu_chart = viz.bar.call_args_list[0]
        device_chart = viz.bar.call_args_list[1]

        assert cpu_chart.kwargs["opts"]["rownames"] == ["cpu_heavy"]
        assert device_chart.kwargs["opts"]["rownames"] == ["device_heavy"]
