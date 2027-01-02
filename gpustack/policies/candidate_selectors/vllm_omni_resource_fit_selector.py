from collections import defaultdict
from typing import List, Optional

from gpustack.policies.base import ModelInstanceScheduleCandidate
from gpustack.policies.candidate_selectors.lightx2v_resource_fit_selector import (
    LightX2VResourceFitSelector,
    _WHOLE_GPU_MIN_FREE_RATIO,
)
from gpustack.policies.candidate_selectors.vllm_resource_fit_selector import (
    VLLMResourceFitSelector,
)
from gpustack.policies.utils import (
    ListMessageBuilder,
    get_computed_ram_claim,
    get_worker_model_instances,
    group_workers_by_gpu_type,
)
from gpustack.schemas.models import (
    ComputedResourceClaim,
    Model,
    ModelInstanceSubordinateWorker,
)
from gpustack.schemas.workers import Worker

# Absolute VRAM floor for a MULTI-GPU vLLM-Omni instance (the 8B MOSS models:
# TTSD / SoundEffect / VoiceGenerator). On a homogeneous A100-40G fleet it is a
# no-op (every card is 40G >= 30G); on a heterogeneous fleet it keeps those big
# models off cards too small to host a stage. Deliberately NOT applied to the
# single-card TTS models (Qwen3-TTS/VoxCPM2/CosyVoice3/GLM-TTS/MOSS-Nano, some
# needing only ~1-4.5 GiB) — they must stay schedulable on smaller cards.
_MIN_TOTAL_VRAM_BYTES = 30 * 1024**3


class VLLMOmniResourceFitSelector(LightX2VResourceFitSelector):
    """
    Whole-GPU candidate selector for the vLLM-Omni built-in speech engine.

    vLLM-Omni is deployed whole-GPU exclusive (one replica books each chosen
    GPU's entire free VRAM), same as LightX2V/IndexTTS/ACE-Step. The one
    difference from IndexTTS/ACE-Step: those override ``_resolve_gpus_per_replica``
    to a hard ``return 1`` (single-card only). vLLM-Omni does NOT — it INHERITS
    the parent's deploy-input-driven count so small TTS models run on 1 card
    while the 8B MOSS models (TTSD / SoundEffect) run on 2 cards. Those 2-card
    models MUST set ``gpu_selector.gpus_per_replica: 2`` in the catalog entry (and
    pass a matching ``--deploy-config`` that splits the talker + codec across the
    two devices) — GPUStack cannot read the engine-image deploy configs, so the
    card count is a deploy input exactly like the LightX2V wan int8 4-card profile.

    Only two things differ from the parent: the diagnostic label reads
    "vLLM-Omni", and an absolute VRAM floor is enforced via ``_gpu_is_whole`` —
    but ONLY for multi-GPU (8B MOSS) deployments, so small single-card TTS models
    stay schedulable on smaller cards on a heterogeneous fleet.
    """

    _ENGINE_LABEL = "vLLM-Omni"

    @staticmethod
    def _resolve_gpus_per_replica(model: Model) -> int:
        # Deploy-input-driven count (2 for the 8B MOSS models set in the catalog),
        # but default to 1 SILENTLY: single-card is the norm for vLLM-Omni TTS, so
        # unlike the parent we do not emit its "no gpus_per_replica … defaulting to
        # 1" warning (which would also mislabel the engine as "LightX2V") on every
        # single-card deploy. Multi-card models MUST set gpu_selector; if they
        # forget, they fall back to 1 the same as the parent — the catalog entries
        # for MOSS-TTSD/VoiceGenerator/SoundEffect carry gpus_per_replica: 2.
        gpu_selector = model.gpu_selector
        if (
            gpu_selector
            and gpu_selector.gpus_per_replica
            and gpu_selector.gpus_per_replica > 0
        ):
            return gpu_selector.gpus_per_replica
        if gpu_selector and gpu_selector.gpu_ids:
            replicas = model.replicas or 1
            per_replica = len(gpu_selector.gpu_ids) // replicas
            return per_replica if per_replica > 0 else 1
        return 1

    def _gpu_is_whole(self, free_vram: int, total_vram: int) -> bool:
        # Instance method (parent calls it as ``self._gpu_is_whole(...)``) so the
        # large-card floor can be conditional: apply it ONLY to multi-GPU (8B
        # MOSS) deployments, where each stage needs a big card. Single-card TTS
        # models (MOSS-Nano ~1-4.5 GiB) skip the floor and stay schedulable on
        # smaller cards. The parent's whole-GPU free-ratio check always applies.
        if self._gpus_per_replica >= 2 and total_vram < _MIN_TOTAL_VRAM_BYTES:
            return False
        return LightX2VResourceFitSelector._gpu_is_whole(free_vram, total_vram)


class DistributedVLLMOmniResourceFitSelector(VLLMResourceFitSelector):
    """Ray multi-worker selector for distributed vLLM-Omni models.

    A vLLM-Omni replica's GPU count comes from the deploy config / model
    parallelism (e.g. MAGI-2 SP16 = 16 GPUs across four 4-GPU workers), not
    from vLLM's --tensor-parallel-size/--pipeline-parallel-size flags. Reuse
    the vLLM selector's manual Ray placement and claim semantics, while:

      * honoring gpu_selector.gpus_per_replica even when gpu_ids is empty;
      * auto-grouping free homogeneous workers whose GPUs total exactly
        gpus_per_replica, so replica count alone drives scale-out;
      * excluding workers already hosting a distributed instance (Ray needs
        an exclusive worker per distributed instance).

    Replicated GPU workers are booked whole-GPU exclusive, matching the
    single-node VLLMOmniResourceFitSelector.
    """

    def _set_gpu_count(
        self,
        world_size: Optional[int] = None,
        strategies: Optional[List[str]] = None,
    ):
        # vLLM-Omni's GPU count is a deploy input, not a vLLM world size. Let
        # the base class collect manual gpu_ids without its world-size check,
        # then prefer gpus_per_replica for both automatic and manual paths.
        super()._set_gpu_count(world_size=0, strategies=strategies)
        gpus_per_replica = (
            self._model.gpu_selector.gpus_per_replica
            if self._model.gpu_selector
            else None
        )
        if gpus_per_replica and gpus_per_replica > 0:
            self._gpu_count = int(gpus_per_replica)
        elif not self._gpu_count and world_size and world_size > 0:
            self._gpu_count = world_size

    def _validate_arguments(self):
        # vLLM TP/PP/MP arguments describe vLLM's own topology, not the
        # diffusion replica's SP/VA layout or the Ray sidecar cluster.
        return

    def _worker_has_distributed_instance(self, worker: Worker) -> bool:
        for instance in get_worker_model_instances(self._model_instances, worker):
            if (
                instance.distributed_servers
                and instance.distributed_servers.subordinate_workers
            ):
                return True
        return False

    async def select_candidates(
        self, workers: List[Worker]
    ) -> List[ModelInstanceScheduleCandidate]:
        # Ray uses one GCS/dashboard/worker port range per node. Never place a
        # second distributed instance (or another model's distributed Ray
        # instance) on a worker that already hosts one.
        available_workers = [
            worker
            for worker in workers
            if not self._worker_has_distributed_instance(worker)
        ]
        if not available_workers:
            self._messages = [
                str(
                    ListMessageBuilder(
                        "No workers are available for another distributed "
                        "vLLM-Omni replica. Ray mode requires exclusive "
                        "workers for each distributed instance."
                    )
                )
            ]
            return []
        return await super().select_candidates(available_workers)

    def find_multi_worker_multi_gpu_candidates(
        self, workers: List[Worker]
    ) -> List[ModelInstanceScheduleCandidate]:
        if not self._gpu_count or self._gpu_count < 2:
            return []

        candidates: List[ModelInstanceScheduleCandidate] = []
        for gpu_type, workers_of_type in group_workers_by_gpu_type(workers).items():
            candidate = self._find_auto_ray_replica_candidate(workers_of_type, gpu_type)
            if candidate:
                candidates.append(candidate)
        return candidates

    def _manual_select_multi_worker_multi_gpu_candidates(
        self,
        workers: List[Worker],
        gpu_memory_utilization: float,
        request,
        gpu_type: Optional[str] = None,
    ) -> List[ModelInstanceScheduleCandidate]:
        candidates = super()._manual_select_multi_worker_multi_gpu_candidates(
            workers, gpu_memory_utilization, request, gpu_type
        )
        # The inherited helper returns a partial worker group when the
        # selected free pool is short. A distributed vLLM-Omni replica is
        # indivisible, so only accept a group with the full gpus_per_replica.
        valid: List[ModelInstanceScheduleCandidate] = []
        for candidate in candidates:
            total_gpus = len(candidate.gpu_indexes or []) + sum(
                len(sw.gpu_indexes or [])
                for sw in (candidate.subordinate_workers or [])
            )
            if self._gpu_count and total_gpus != self._gpu_count:
                continue
            valid.append(candidate)
        return valid

    def _find_auto_ray_replica_candidate(  # noqa: C901
        self, workers: List[Worker], gpu_type: Optional[str]
    ) -> Optional[ModelInstanceScheduleCandidate]:
        by_gpu_count: dict[int, List[Worker]] = defaultdict(list)
        for worker in workers:
            if not worker.status or not worker.status.gpu_devices:
                continue
            by_gpu_count[len(worker.status.gpu_devices)].append(worker)

        for gpu_count in sorted(by_gpu_count.keys(), reverse=True):
            if gpu_count <= 0 or self._gpu_count % gpu_count != 0:
                continue
            needed_workers = self._gpu_count // gpu_count
            if needed_workers < 2:
                # Single-worker multi-GPU replicas are handled by the inherited
                # single-worker candidate functions.
                continue

            eligible: List[Worker] = []
            for worker in by_gpu_count[gpu_count]:
                free_ratio = self._worker_free_vram_ratio(worker, gpu_type)
                # vLLM-Omni books whole GPUs; do not co-schedule a distributed
                # replica onto a worker that already hosts another workload.
                if free_ratio < _WHOLE_GPU_MIN_FREE_RATIO:
                    continue
                if (
                    self._gpu_memory_utilization > 0
                    and free_ratio < self._gpu_memory_utilization
                ):
                    continue
                eligible.append(worker)

            if len(eligible) < needed_workers:
                continue

            # Deterministic choice: workers with the most free VRAM first.
            eligible.sort(
                key=lambda worker: (
                    -sum(
                        self.get_worker_allocatable_resource(
                            worker, gpu_type
                        ).vram.values()
                    ),
                    worker.name,
                )
            )
            selected = eligible[:needed_workers]
            candidate = self._build_ray_replica_candidate(selected, gpu_type)
            if candidate:
                return candidate
        return None

    def _worker_free_vram_ratio(self, worker: Worker, gpu_type: Optional[str]) -> float:
        allocatable = self.get_worker_allocatable_resource(worker, gpu_type)
        free_ratio = 1.0
        for gpu in worker.status.gpu_devices or []:
            if gpu.memory is None or gpu.memory.total is None:
                return 0.0
            free_ratio = min(
                free_ratio,
                allocatable.vram.get(gpu.index, 0) / gpu.memory.total,
            )
        return free_ratio

    def _build_ray_replica_candidate(
        self,
        selected_workers: List[Worker],
        gpu_type: Optional[str],
    ) -> Optional[ModelInstanceScheduleCandidate]:
        main_worker = selected_workers[0]
        main_gpu_indexes = [gpu.index for gpu in (main_worker.status.gpu_devices or [])]
        candidate = ModelInstanceScheduleCandidate(
            worker=main_worker,
            gpu_type=main_worker.status.gpu_devices[0].type or gpu_type,
            gpu_indexes=main_gpu_indexes,
            gpu_addresses=[],
            computed_resource_claim=self._ray_worker_claim(
                main_worker, main_gpu_indexes
            ),
        )
        candidate.subordinate_workers = []
        for worker in selected_workers[1:]:
            gpu_indexes = [gpu.index for gpu in (worker.status.gpu_devices or [])]
            candidate.subordinate_workers.append(
                ModelInstanceSubordinateWorker(
                    worker_id=worker.id,
                    worker_name=worker.name,
                    worker_ip=worker.ip,
                    worker_ifname=worker.ifname,
                    total_gpus=len(worker.status.gpu_devices or []),
                    gpu_type=(
                        worker.status.gpu_devices[0].type
                        if worker.status.gpu_devices
                        else gpu_type
                    ),
                    gpu_indexes=gpu_indexes,
                    gpu_addresses=[],
                    computed_resource_claim=self._ray_worker_claim(worker, gpu_indexes),
                )
            )
        return candidate

    def _ray_worker_claim(
        self, worker: Worker, gpu_indexes: List[int]
    ) -> ComputedResourceClaim:
        vram_claim = {}
        gpus = worker.status.gpu_devices or []
        for gpu in gpus:
            if gpu.index not in gpu_indexes:
                continue
            if self._gpu_memory_utilization > 0:
                vram_claim[gpu.index] = int(
                    gpu.memory.total * self._gpu_memory_utilization
                )
            else:
                # Match the manual (non-LLM) path: divide the model's explicit
                # VRAM claim across the worker's assigned GPUs.
                vram_claim[gpu.index] = (
                    int(self._vram_claim / len(gpu_indexes)) if gpu_indexes else 0
                )
        return ComputedResourceClaim(
            vram=vram_claim,
            ram=get_computed_ram_claim(self._model, vram_claim),
        )
