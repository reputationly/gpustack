from types import SimpleNamespace

import pytest

from gpustack.schemas.models import BackendEnum
from gpustack.scheduler import scheduler


def _install_fake_scheduler(monkeypatch, used):
    def make_selector(name):
        class FakeSelector:
            def __init__(self, config, model, model_instances):
                used.append(name)

            async def select_candidates(self, workers):
                return []

            def get_messages(self):
                return []

        return FakeSelector

    monkeypatch.setattr(scheduler, "VLLMResourceFitSelector", make_selector("vllm"))
    monkeypatch.setattr(
        scheduler, "VLLMOmniResourceFitSelector", make_selector("vllm_omni")
    )
    monkeypatch.setattr(
        scheduler,
        "DistributedVLLMOmniResourceFitSelector",
        make_selector("distributed_vllm_omni"),
    )

    class FakeFilterChain:
        def __init__(self, filters):
            pass

        async def filter(self, workers):
            return workers, []

    class FakeScoreChain:
        def __init__(self, scorers):
            pass

        async def score(self, candidates):
            return candidates

    for filter_name in (
        "ClusterFilter",
        "GPUMatchingFilter",
        "LabelMatchingFilter",
        "StatusFilter",
        "BackendFrameworkFilter",
        "LocalPathFilter",
    ):
        monkeypatch.setattr(scheduler, filter_name, lambda model: SimpleNamespace())

    monkeypatch.setattr(
        scheduler, "WorkerFilterChain", lambda filters: FakeFilterChain(filters)
    )
    monkeypatch.setattr(scheduler, "is_gguf_model", lambda model: False)
    monkeypatch.setattr(scheduler, "is_omni_model", lambda model: False)
    monkeypatch.setattr(
        scheduler, "PlacementScorer", lambda model, model_instances: None
    )
    monkeypatch.setattr(
        scheduler,
        "ModelFileLocalityScorer",
        lambda model, **kwargs: None,
    )
    monkeypatch.setattr(scheduler, "get_draft_model_source", lambda model: None)
    monkeypatch.setattr(scheduler, "CandidateScoreChain", FakeScoreChain)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "backend,distributed,expected_selector",
    [
        (BackendEnum.VLLM_OMNI, True, "distributed_vllm_omni"),
        (BackendEnum.VLLM_OMNI, False, "vllm_omni"),
        (BackendEnum.VLLM, True, "vllm"),
    ],
)
async def test_find_candidate_routes_vllm_omni_distributed_to_vllm_selector(
    monkeypatch, backend, distributed, expected_selector
):
    used = []
    _install_fake_scheduler(monkeypatch, used)
    model = SimpleNamespace(
        backend=backend,
        distributed_inference_across_workers=distributed,
        name="magi2-482b-w8a8",
        gpu_selector=None,
        worker_selector={},
        env={},
    )

    candidate, _ = await scheduler.find_candidate(
        config=SimpleNamespace(),
        model=model,
        workers=[object()],
        model_instances=[],
    )

    assert candidate is None
    assert used == [expected_selector]
