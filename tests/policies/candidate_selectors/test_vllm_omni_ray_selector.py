import pytest

from gpustack.policies.candidate_selectors.vllm_omni_resource_fit_selector import (
    DistributedVLLMOmniResourceFitSelector,
)
from gpustack.schemas.models import (
    BackendEnum,
    CategoryEnum,
    ComputedResourceClaim,
    DistributedServers,
    GPUSelector,
    ModelInstanceStateEnum,
    PlacementStrategyEnum,
)
from tests.fixtures.workers.fixtures import linux_nvidia_4_4080_16gx4
from tests.utils.model import new_model, new_model_instance


def _make_workers(count=8):
    workers = []
    for i in range(count):
        worker = linux_nvidia_4_4080_16gx4()
        worker.id = 100 + i
        worker.name = f"worker-{i}"
        worker.ip = f"10.0.0.{i + 1}"
        worker.ifname = "eth0"
        workers.append(worker)
    return workers


def _make_model(replicas=1, gpus_per_replica=16, gpu_ids=None, claim_gib=64):
    model = new_model(
        1,
        "magi2-482b-w8a8",
        replicas=replicas,
        huggingface_repo_id="Qwen/Qwen3-4B",
        gpu_selector=GPUSelector(
            gpu_ids=gpu_ids,
            gpus_per_replica=gpus_per_replica,
        ),
        placement_strategy=PlacementStrategyEnum.SPREAD,
        distributed_inference_across_workers=True,
        categories=[CategoryEnum.VIDEO],
        backend_parameters=["--distributed-executor-backend", "ray"],
        env={"GPUSTACK_MODEL_VRAM_CLAIM": str(claim_gib * 1024**3)},
    )
    model.backend = BackendEnum.VLLM_OMNI.value
    model.backend_version = "magi2-w8a8-036-ray-custom"
    return model


def _make_selector(config, model, model_instances=None):
    selector = DistributedVLLMOmniResourceFitSelector(
        config, model, list(model_instances or [])
    )

    async def fake_init_model_parameters(workers):
        # Avoid downloading the model config in this focused placement test.
        selector._gpu_memory_utilization = 0

    selector._init_model_parameters = fake_init_model_parameters
    return selector


def _instance_from_candidate(candidate, instance_id=1):
    main = candidate.worker
    instance = new_model_instance(
        instance_id,
        "magi2-482b-w8a8-1",
        1,
        worker_id=main.id,
        state=ModelInstanceStateEnum.RUNNING,
        gpu_indexes=candidate.gpu_indexes,
        computed_resource_claim=candidate.computed_resource_claim,
    )
    instance.gpu_type = candidate.gpu_type
    instance.model_name = "magi2-482b-w8a8"
    instance.distributed_servers = DistributedServers(
        subordinate_workers=list(candidate.subordinate_workers or [])
    )
    return instance


def _candidate_worker_ids(candidate):
    return {candidate.worker.id} | {
        sw.worker_id for sw in (candidate.subordinate_workers or [])
    }


@pytest.mark.asyncio
async def test_auto_selector_groups_four_free_workers(config):
    workers = _make_workers(8)
    model = _make_model()
    selector = _make_selector(config, model)

    assert selector._gpu_count == 16
    candidates = await selector.select_candidates(workers)

    assert len(candidates) == 1
    candidate = candidates[0]
    worker_ids = _candidate_worker_ids(candidate)
    assert len(worker_ids) == 4
    total_gpus = len(candidate.gpu_indexes) + sum(
        len(sw.gpu_indexes) for sw in candidate.subordinate_workers
    )
    assert total_gpus == 16
    expected_per_gpu = 64 * 1024**3 // 4
    claims = [candidate.computed_resource_claim] + [
        sw.computed_resource_claim for sw in candidate.subordinate_workers
    ]
    for claim in claims:
        assert claim is not None and claim.vram
        assert all(value == expected_per_gpu for value in claim.vram.values())


@pytest.mark.asyncio
async def test_second_replica_uses_next_four_workers(config):
    workers = _make_workers(8)
    model = _make_model(replicas=2)

    first_selector = _make_selector(config, model)
    first_candidates = await first_selector.select_candidates(workers)
    assert len(first_candidates) == 1
    first = first_candidates[0]
    first_instance = _instance_from_candidate(first)
    first_ids = _candidate_worker_ids(first)

    second_selector = _make_selector(config, model, [first_instance])
    second_candidates = await second_selector.select_candidates(workers)

    assert len(second_candidates) == 1
    second = second_candidates[0]
    second_ids = _candidate_worker_ids(second)
    assert len(second_ids) == 4
    assert first_ids.isdisjoint(second_ids)
    assert len(first_ids | second_ids) == 8


@pytest.mark.asyncio
async def test_second_replica_pending_when_only_two_free_workers(config):
    workers = _make_workers(6)
    model = _make_model(replicas=2)

    first_selector = _make_selector(config, model)
    first = (await first_selector.select_candidates(workers))[0]
    first_instance = _instance_from_candidate(first)

    second_selector = _make_selector(config, model, [first_instance])
    second_candidates = await second_selector.select_candidates(workers)

    assert second_candidates == []
    assert second_selector.get_messages()


@pytest.mark.asyncio
async def test_auto_selector_skips_partially_occupied_worker(config):
    workers = _make_workers(8)
    occupied_worker = workers[0]
    occupied_claim = ComputedResourceClaim(
        vram={
            0: 15 * 1024**3,
            1: 15 * 1024**3,
        }
    )
    occupied = new_model_instance(
        99,
        "other-model-instance",
        99,
        worker_id=occupied_worker.id,
        state=ModelInstanceStateEnum.RUNNING,
        gpu_indexes=[0, 1],
        computed_resource_claim=occupied_claim,
    )
    occupied.gpu_type = "cuda"

    model = _make_model()
    selector = _make_selector(config, model, [occupied])
    candidates = await selector.select_candidates(workers)

    assert len(candidates) == 1
    assert occupied_worker.id not in _candidate_worker_ids(candidates[0])
