import logging
from typing import List

from gpustack.policies.base import ModelInstanceScheduleCandidate
from gpustack.policies.candidate_selectors.custom_backend_resource_fit_selector import (
    CustomBackendResourceFitSelector,
    EVENT_ACTION_RESOURCE_ESTIMATION,
)
from gpustack.policies.event_recorder.recorder import EventLevelEnum
from gpustack.policies.utils import (
    get_worker_allocatable_resource,
    ListMessageBuilder,
    group_workers_by_gpu_type,
)
from gpustack.schemas.models import Model, ModelInstance
from gpustack.schemas.workers import Worker
from gpustack.config import Config

logger = logging.getLogger(__name__)

EVENT_ACTION_PROFILE_FIT = "lightx2v_profile_fit_msg"

# Minimum RAM reserved per LightX2V instance (host offload staging etc.).
_MIN_RAM_CLAIM = 2 * 1024**3

# Model-level override, same shape as the existing GPUSTACK_MODEL_VRAM_CLAIM.
#
# Why this exists: these profile backends book the WHOLE GPU as VRAM but used to
# book a flat 2 GiB of host RAM. For vLLM-Omni that is off by up to ~90x (measured
# 186 GiB for a ref2va replica): the scheduler let the instance through, the
# container started loading weights, and the kernel OOM-killer killed it. From the
# UI that looks like "stuck starting / keeps restarting" with no hint of the cause,
# because the no-candidate message only ever talked about GPU counts.
#
# Accepts raw bytes ("206158430208") or a human unit ("192GiB" / "192G" / "192GB").
_RAM_CLAIM_ENV = "GPUSTACK_MODEL_RAM_CLAIM"
_UNIT_MULTIPLIERS = {
    "": 1,
    "B": 1,
    "K": 1024,
    "KB": 1024,
    "KIB": 1024,
    "M": 1024**2,
    "MB": 1024**2,
    "MIB": 1024**2,
    "G": 1024**3,
    "GB": 1024**3,
    "GIB": 1024**3,
    "T": 1024**4,
    "TB": 1024**4,
    "TIB": 1024**4,
}


def _gib(n: int) -> int:
    return round(n / 1024**3)


def parse_ram_claim(raw: str) -> int:
    """Parse a RAM claim like "192GiB", "192G" or "206158430208" into bytes.

    Raises ValueError on anything unrecognised so a typo surfaces at schedule time
    instead of silently falling back to 2 GiB (the bug this override exists to fix).
    """
    text = raw.strip().upper().replace(" ", "")
    if not text:
        raise ValueError("empty RAM claim")
    digits = text.rstrip("BKMGTI")
    unit = text[len(digits) :]
    if not digits.isdigit():
        raise ValueError(f"not a number: {raw!r}")
    multiplier = _UNIT_MULTIPLIERS.get(unit)
    if multiplier is None:
        raise ValueError(f"unknown unit {unit!r} in {raw!r}")
    return int(digits) * multiplier


def resolve_ram_claim(model: Model) -> int:
    """Host RAM a single replica of this model must be guaranteed."""
    raw = (model.env or {}).get(_RAM_CLAIM_ENV)
    if raw is None:
        return _MIN_RAM_CLAIM
    try:
        return parse_ram_claim(str(raw))
    except ValueError as exc:
        logger.warning(
            "Invalid %s for model %s (%s); falling back to %d bytes",
            _RAM_CLAIM_ENV,
            model.name,
            exc,
            _MIN_RAM_CLAIM,
        )
        return _MIN_RAM_CLAIM


# LightX2V profiles reserve the WHOLE GPU (dedicated nodes). A GPU only counts as
# usable if nearly all of its VRAM is free — otherwise a whole-GPU profile could
# be co-scheduled onto a GPU already holding another allocation and OOM. The
# small slack tolerates driver/system reservations.
_WHOLE_GPU_MIN_FREE_RATIO = 0.9


class LightX2VResourceFitSelector(CustomBackendResourceFitSelector):
    """
    Profile-table-driven candidate selector for the LightX2V built-in backend.

    Unlike the VRAM-search selectors (vLLM/SGLang/Custom), LightX2V runs on
    homogeneous, dedicated nodes with a profile whose GPU count is fixed at
    deploy time (z_image = 1 card, wan int8 = 4 cards; see
    docs/lightx2v-backend-design.md §3/§5). So placement is purely count-based:

    - reserve exactly ``gpus_per_replica`` GPUs on a single worker;
    - book each chosen GPU's whole free VRAM, so replicas spread one-per-GPU
      (z_image) or one-per-4-GPU-node (wan) and never oversubscribe;
    - no model-weight VRAM estimation — video/image engines lack a standard HF
      config, and the profile already fixes the footprint.

    Manual GPU selection is delegated to the inherited machinery.
    """

    # Diagnostic label used in the no-candidates scheduling message. Subclasses
    # that reuse this whole-GPU placement for another built-in engine (e.g.
    # IndexTTS) override it so ops sees the right engine name.
    _ENGINE_LABEL = "LightX2V"

    def __init__(self, cfg: Config, model: Model, model_instances: List[ModelInstance]):
        super().__init__(cfg, model, model_instances)
        self._gpus_per_replica = self._resolve_gpus_per_replica(model)

    @staticmethod
    def _resolve_gpus_per_replica(model: Model) -> int:
        # LightX2V's per-replica GPU count is a DEPLOY input: GPUStack cannot read
        # the engine-image profiles.yaml, so a multi-GPU profile (e.g. wan int8
        # 4-card) must be deployed with gpu_selector.gpus_per_replica (or pinned
        # gpu_ids). The catalog entry for such profiles is responsible for setting
        # it; if it is missing we fall back to 1 and warn, because silently
        # under-allocating would make the launcher run the wrong (1-card) profile.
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
        logger.warning(
            "LightX2V model %s has no gpus_per_replica or gpu_ids set; defaulting "
            "to 1 GPU/replica. Multi-GPU profiles (e.g. wan int8 4-card) must set "
            "gpus_per_replica at deploy time or they will run the wrong profile.",
            getattr(model, "readable_source", None) or getattr(model, "name", "?"),
        )
        return 1

    def _add_no_candidates_message(self):
        """说清「N 张整卡 + X GiB 宿主内存」。

        父类那句是 "Required VRAM 0.0 GiB, RAM 2.0 GiB" —— profile 后端把整卡
        booked 进 candidate、_vram_claim 恒为 0，所以 VRAM 那半句永远是 0.0 GiB，
        运维看到会以为这个模型不占显存，误导性比信息量大。
        """
        self._event_collector.add(
            EventLevelEnum.INFO,
            EVENT_ACTION_RESOURCE_ESTIMATION,
            str(
                ListMessageBuilder(
                    f"No suitable workers found. Each replica needs "
                    f"{self._gpus_per_replica} whole GPU(s) and "
                    f"{_gib(self._ram_claim)} GiB of host RAM."
                )
            ),
        )

    @staticmethod
    def _gpu_is_whole(free_vram: int, total_vram: int) -> bool:
        """A GPU is usable for a whole-GPU LightX2V profile only if nearly all of
        its VRAM is free (rejects GPUs already holding another allocation)."""
        return total_vram > 0 and free_vram >= total_vram * _WHOLE_GPU_MIN_FREE_RATIO

    async def select_candidates(
        self, workers: List[Worker]
    ) -> List[ModelInstanceScheduleCandidate]:
        # Profile fixes the footprint; skip model-weight estimation. The whole
        # free VRAM of each chosen GPU is booked in the candidate below.
        self._vram_claim = 0
        self._ram_claim = resolve_ram_claim(self._model)

        if self._selected_gpu_workers:
            # User pinned specific GPUs. Reserve those GPUs' whole free VRAM
            # (same as the auto path) rather than the inherited manual path,
            # which would book 0 bytes here (vram_claim=0) and leave the pinned
            # GPUs over-subscribable.
            candidates = self._find_manual_candidates(workers)
        else:
            candidates = self._find_profile_candidates(workers)

        if candidates:
            self._set_messages()
            return candidates

        self._add_no_candidates_message()
        self._set_messages()
        return []

    def _find_profile_candidates(
        self, workers: List[Worker]
    ) -> List[ModelInstanceScheduleCandidate]:
        """
        Reserve exactly ``gpus_per_replica`` free GPUs on a single worker,
        booking each chosen GPU's whole free VRAM.
        """
        need = self._gpus_per_replica
        candidates: List[ModelInstanceScheduleCandidate] = []
        largest_free_count = 0
        best_ram_blocked = 0
        best_ram_blocked_worker = None

        workers_by_gpu_type = group_workers_by_gpu_type(workers)
        for gpu_type, workers_of_type in workers_by_gpu_type.items():
            for worker in workers_of_type:
                if not worker.status or not worker.status.gpu_devices:
                    continue

                allocatable = get_worker_allocatable_resource(
                    self._model_instances, worker, gpu_type
                )
                if allocatable.ram < self._ram_claim:
                    # Remember the best RAM we saw so the rejection message can say
                    # "RAM was the blocker" instead of only reporting GPU counts —
                    # a flat 2 GiB claim used to make this branch unreachable, and
                    # a RAM-starved placement died later as a container OOM.
                    if allocatable.ram > best_ram_blocked:
                        best_ram_blocked = allocatable.ram
                        best_ram_blocked_worker = worker.name
                    continue

                vram_totals = self._get_worker_vram_totals(worker, gpu_type)
                free = [
                    (device.index, allocatable.vram[device.index])
                    for device in worker.status.gpu_devices
                    if self._gpu_is_whole(
                        allocatable.vram.get(device.index, 0),
                        vram_totals.get(device.index, 0),
                    )
                ]
                largest_free_count = max(largest_free_count, len(free))
                if len(free) < need:
                    continue

                chosen = free[:need]
                gpu_indexes = [index for index, _ in chosen]
                vram_distribution = {index: vram for index, vram in chosen}

                if need == 1:
                    candidates.append(
                        self._create_single_gpu_candidate(
                            worker, gpu_indexes, vram_distribution, gpu_type
                        )
                    )
                else:
                    candidates.append(
                        self._create_multi_gpu_candidate(
                            worker, gpu_indexes, vram_distribution, gpu_type
                        )
                    )

        if not candidates:
            msg = (
                f"{self._ENGINE_LABEL} profile needs {need} free GPU(s) on a single worker; "
                f"the largest available worker has {largest_free_count} free GPU(s)."
            )
            if best_ram_blocked_worker is not None:
                # Either GPU was fine and only RAM blocked it, or both blocked it.
                # Say which, with numbers — otherwise the operator sees "no suitable
                # workers" and has no way to tell a RAM problem from a GPU one.
                msg += (
                    f" Host RAM is also a blocker: each replica needs "
                    f"{_gib(self._ram_claim)} GiB, the best worker "
                    f"({best_ram_blocked_worker}) had only {_gib(best_ram_blocked)} GiB "
                    f"available. This limit comes from {_RAM_CLAIM_ENV}."
                )
            self._event_collector.add(
                EventLevelEnum.INFO,
                EVENT_ACTION_PROFILE_FIT,
                str(ListMessageBuilder(msg)),
            )
        return candidates

    def _find_manual_candidates(
        self, workers: List[Worker]
    ) -> List[ModelInstanceScheduleCandidate]:
        """
        Honor the user-pinned GPUs, reserving each chosen GPU's whole free VRAM
        (consistent with the auto path). Restricts placement to the pinned GPU
        indexes so manual selection never books 0 bytes / over-subscribes.
        """
        need = self._gpus_per_replica
        workers_by_name = {w.name: w for w in workers}
        candidates: List[ModelInstanceScheduleCandidate] = []

        for (
            gpu_type,
            indexes_by_worker,
        ) in self._selected_gpu_indexes_by_gpu_type_and_worker.items():
            for worker_name, pinned_indexes in indexes_by_worker.items():
                worker = workers_by_name.get(worker_name)
                if not worker or not worker.status or not worker.status.gpu_devices:
                    continue

                allocatable = get_worker_allocatable_resource(
                    self._model_instances, worker, gpu_type
                )
                if allocatable.ram < self._ram_claim:
                    continue

                vram_totals = self._get_worker_vram_totals(worker, gpu_type)
                free = [
                    index
                    for index in pinned_indexes
                    if self._gpu_is_whole(
                        allocatable.vram.get(index, 0), vram_totals.get(index, 0)
                    )
                ]
                if len(free) < need:
                    continue

                chosen = free[:need]
                vram_distribution = {index: allocatable.vram[index] for index in chosen}

                if need == 1:
                    candidates.append(
                        self._create_single_gpu_candidate(
                            worker, chosen, vram_distribution, gpu_type
                        )
                    )
                else:
                    candidates.append(
                        self._create_multi_gpu_candidate(
                            worker, chosen, vram_distribution, gpu_type
                        )
                    )

        return candidates
