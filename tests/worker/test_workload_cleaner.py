from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

from gpustack.worker.workload_cleaner import WorkloadCleaner
from gpustack_runtime.deployer import WorkloadStatusStateEnum

CREATED_AT = "2026-01-01T00:00:00Z"


def _workload(name: str, benchmark: bool = False):
    return SimpleNamespace(
        name=name,
        created_at=CREATED_AT,
        state=WorkloadStatusStateEnum.RUNNING,
        labels={"type": "benchmark"} if benchmark else {},
    )


def _deployment_item(name: str):
    item = MagicMock()
    item.get_deployment_metadata.return_value = SimpleNamespace(name=name)
    return item


def _page(items=None):
    return SimpleNamespace(items=items or [])


def _build_cleaner(model_instances=None, benchmarks=None):
    clientset = MagicMock()
    clientset.model_instances.list.return_value = _page(model_instances)
    clientset.benchmarks.list.return_value = _page(benchmarks)
    cleaner = WorkloadCleaner(lambda: 1, lambda: clientset)
    return cleaner, clientset


def test_cleanup_lists_instances_and_benchmarks_from_authoritative_api():
    cleaner, clientset = _build_cleaner()

    with (
        patch("gpustack.worker.workload_cleaner.list_workloads", return_value=[]),
        patch(
            "gpustack.worker.workload_cleaner.network.is_offline",
            return_value=(True, None),
        ),
    ):
        cleaner.cleanup_orphan_workloads()

    clientset.model_instances.list.assert_called_once_with(
        params={"page": -1}, use_cache=False
    )
    clientset.benchmarks.list.assert_called_once_with(
        params={"page": -1}, use_cache=False
    )


def test_orphan_workload_is_deleted_only_on_confirmed_second_pass():
    cleaner, _ = _build_cleaner()
    workloads = [_workload("orphan")]

    with (
        patch(
            "gpustack.worker.workload_cleaner.list_workloads",
            return_value=workloads,
        ),
        patch("gpustack.worker.workload_cleaner.delete_workload") as delete,
        patch(
            "gpustack.worker.workload_cleaner.network.is_offline",
            return_value=(True, None),
        ),
        patch(
            "gpustack.worker.workload_cleaner.time.monotonic",
            side_effect=[1000.0, 1090.0],
        ),
    ):
        cleaner.cleanup_orphan_workloads()
        delete.assert_not_called()
        assert cleaner._orphan_candidates == {"orphan": 1000.0}

        cleaner.cleanup_orphan_workloads()

    delete.assert_called_once_with("orphan")
    assert cleaner._orphan_candidates == {}


def test_recovered_workload_is_not_deleted_and_leaves_candidates():
    cleaner, clientset = _build_cleaner()
    clientset.model_instances.list.side_effect = [
        _page(),
        _page([_deployment_item("live")]),
    ]
    workloads = [_workload("live")]

    with (
        patch(
            "gpustack.worker.workload_cleaner.list_workloads",
            return_value=workloads,
        ),
        patch("gpustack.worker.workload_cleaner.delete_workload") as delete,
        patch(
            "gpustack.worker.workload_cleaner.network.is_offline",
            return_value=(True, None),
        ),
        patch(
            "gpustack.worker.workload_cleaner.time.monotonic",
            side_effect=[1000.0, 1120.0],
        ),
    ):
        cleaner.cleanup_orphan_workloads()
        cleaner.cleanup_orphan_workloads()

    delete.assert_not_called()
    assert cleaner._orphan_candidates == {}


def test_model_instance_list_failure_skips_cleanup():
    cleaner, clientset = _build_cleaner()
    clientset.model_instances.list.side_effect = RuntimeError("api unavailable")

    with (
        patch(
            "gpustack.worker.workload_cleaner.list_workloads",
            return_value=[_workload("orphan")],
        ),
        patch("gpustack.worker.workload_cleaner.delete_workload") as delete,
    ):
        cleaner.cleanup_orphan_workloads()

    delete.assert_not_called()
    clientset.benchmarks.list.assert_not_called()


def test_workload_within_grace_period_is_never_deleted():
    cleaner, _ = _build_cleaner()

    with (
        patch(
            "gpustack.worker.workload_cleaner.list_workloads",
            return_value=[_workload("young")],
        ),
        patch("gpustack.worker.workload_cleaner.delete_workload") as delete,
        patch(
            "gpustack.worker.workload_cleaner.network.is_offline",
            return_value=(False, None),
        ),
        patch(
            "gpustack.worker.workload_cleaner.time.monotonic",
            side_effect=[1000.0, 1120.0],
        ),
    ):
        cleaner.cleanup_orphan_workloads()
        cleaner.cleanup_orphan_workloads()

    delete.assert_not_called()
    assert cleaner._orphan_candidates == {}


def test_benchmark_workload_behavior_is_unchanged():
    cleaner, _ = _build_cleaner()

    with (
        patch(
            "gpustack.worker.workload_cleaner.list_workloads",
            return_value=[_workload("bench", benchmark=True)],
        ),
        patch("gpustack.worker.workload_cleaner.delete_workload") as delete,
        patch(
            "gpustack.worker.workload_cleaner.network.is_offline",
            return_value=(True, None),
        ),
    ):
        cleaner.cleanup_orphan_workloads()

    assert delete.call_args_list == [call("bench")]
