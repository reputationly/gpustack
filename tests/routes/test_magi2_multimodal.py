"""MAGI-2 multimodal support in the GPUStack video facade.

MAGI-2 runs on the same vLLM-Omni backend as MiniMax-H3 but has a different
input contract: 50 reference images (+1 optional first frame), 10 videos,
10 standalone audios, no H3 12-total cap, audio-only r2va allowed, and no
last-frame/keyframe temporal conditioning. These tests pin down:

- a POSITIVE capability detector that does not trust display name/category;
- model-aware caps/admission (H3's 9/3/3/12 and image-or-video guard stay);
- MAGI-2 task-type guards (l2va/flf2v rejected before the H3 fallback);
- the MAGI-2 backfill (first_frame + default reference_groups) and that the
  route calls it INSTEAD of the H3 backfill;
- model-aware upload caps after authorization.

The original H3 tests live untouched in test_minimax_h3_backfill.py.
"""

import inspect
from types import SimpleNamespace

import pytest

from gpustack.api.exceptions import BadRequestException
from gpustack.routes.videos import (
    _MAGI2_TASK_TYPES,
    _backfill_magi2_engine_params,
    _check_input_constraints,
    _check_magi2_task_type,
    _input_cap,
    _is_h3_video_deployment,
    _is_magi2_video_deployment,
    _resolve_input_refs,
    _resolve_upload_target_model,
    _validate_upload_field,
    create_video_task,
    upload_video_input,
)
from gpustack.schemas.models import BackendEnum, Model, SourceEnum

MAGI2_ARGV = ["--model-class-name", "Magi2VideoPipeline"]
MAGI2_NAME = "magi-2-w8a8"


def _vllm_omni(
    name="m",
    source_key="/nfs-data/models/x",
    argv=None,
    categories=None,
    backend=BackendEnum.VLLM_OMNI,
):
    return Model(
        name=name,
        source=SourceEnum.LOCAL_PATH,
        local_path=source_key,
        backend=backend,
        backend_parameters=argv,
        categories=categories or [],
    )


def _magi2_model(**overrides):
    kwargs = {
        "name": MAGI2_NAME,
        "source_key": "/nfs-data/models/MAGI-2",
        "argv": MAGI2_ARGV,
        "categories": ["video"],
    }
    kwargs.update(overrides)
    return _vllm_omni(**kwargs)


def _h3_model():
    return _vllm_omni(
        name="minimax-h3-ref2va",
        source_key="/nfs-data/models/MiniMax-H3/Ref2VA",
        argv=["--task-type", "ref2va"],
        categories=["video"],
    )


# ── capability detector ──────────────────────────────────────────────────────


def test_detector_positive_from_model_class_name_argv():
    # Production model 250 carries --model-class-name Magi2VideoPipeline.
    model = _magi2_model(source_key="/nfs-data/models/omni-0925")
    assert _is_magi2_video_deployment(model) is True


@pytest.mark.parametrize(
    "argv",
    [
        ["--model-class-name", "Magi2VideoPipeline"],
        ["--model-class-name=Magi2VideoPipeline"],
        ["--model-class-name", "magi2videopipeline"],
        ["--model-class-name", "MAGI2VIDEOPIPELINE"],
    ],
)
def test_detector_accepts_tokenized_and_equals_argv(argv):
    model = _magi2_model(source_key="/nfs-data/models/omni-0925", argv=argv)
    assert _is_magi2_video_deployment(model) is True


def test_detector_accepts_raw_string_backend_parameters():
    # Defensive: older rows/direct callers may carry a raw string instead of a
    # list. " ".join must not split it character-by-character.
    model = SimpleNamespace(
        backend=BackendEnum.VLLM_OMNI,
        model_source_key="",
        backend_parameters="--model-class-name Magi2VideoPipeline",
    )
    assert _is_magi2_video_deployment(model) is True


@pytest.mark.parametrize(
    "source_key",
    [
        "/nfs-data/models/MAGI-2",
        "/nfs-data/models/magi2-w8a8",
        "/nfs-data/models/magi_2",
    ],
)
def test_detector_positive_from_checkpoint_source(source_key):
    model = _magi2_model(source_key=source_key, argv=None, categories=[])
    assert _is_magi2_video_deployment(model) is True


def test_detector_requires_backend_vllm_omni():
    model = _magi2_model(
        source_key="/nfs-data/models/MAGI-2",
        backend=BackendEnum.LIGHTX2V,
    )
    assert _is_magi2_video_deployment(model) is False


def test_detector_ignores_display_name_and_video_category():
    # Same display name and video category as production, but no positive
    # evidence in the launch argv or weight path. Category alone must NOT
    # hand MAGI-2's relaxed caps to another vLLM-Omni video model.
    model = _vllm_omni(
        name=MAGI2_NAME,
        source_key="/nfs-data/models/omni-video-0925",
        argv=None,
        categories=["video"],
    )
    assert _is_magi2_video_deployment(model) is False


def test_detector_rejects_h3_and_non_video_vllm_omni():
    h3 = _h3_model()
    assert _is_h3_video_deployment(h3) is True
    assert _is_magi2_video_deployment(h3) is False

    speech = _vllm_omni(
        name="VoxCPM2",
        source_key="/nfs-data/models/VoxCPM2",
        argv=["--model-class-name", "VoxCPM2Pipeline"],
        categories=["text_to_speech"],
    )
    assert _is_h3_video_deployment(speech) is False
    assert _is_magi2_video_deployment(speech) is False


# ── model-aware caps / admission ─────────────────────────────────────────────


def test_input_cap_model_aware_magi2_and_h3_unchanged():
    magi2 = _magi2_model()
    assert _input_cap("image", "r2va", magi2) == 51
    assert _input_cap("video", "r2va", magi2) == 10
    assert _input_cap("audio", "r2va", magi2) == 10
    assert _input_cap("image", "i2v", magi2) == 1
    assert _input_cap("image", "r2va", magi2, upload=True) == 50

    # Historical calls without a model stay exactly at the H3 numbers.
    assert _input_cap("image", "r2va") == 9
    assert _input_cap("video", "r2va") == 3
    assert _input_cap("audio", "r2va") == 3

    # An H3 model is not MAGI-2, so its caps stay 9/3/3.
    h3 = _h3_model()
    assert _input_cap("image", "r2va", h3) == 9
    assert _input_cap("video", "r2va", h3) == 3
    assert _input_cap("audio", "r2va", h3) == 3


def test_magi2_r2va_accepts_50_images_in_reference_mode():
    magi2 = _magi2_model()
    _check_input_constraints({"image": 50}, "r2va", model=magi2)
    _check_input_constraints({"image": 50}, "r2va", model=magi2, extra_params={})
    _check_input_constraints(
        {"image": 50}, "r2va", model=magi2, extra_params={"first_frame": False}
    )


@pytest.mark.parametrize("first_frame", [0, 1, 50, True])
def test_magi2_r2va_accepts_51_images_with_first_frame(first_frame):
    magi2 = _magi2_model()
    _check_input_constraints(
        {"image": 51},
        "r2va",
        model=magi2,
        extra_params={"first_frame": first_frame},
    )


@pytest.mark.parametrize(
    "image_count,extra_params",
    [
        (51, None),
        (51, {}),
        (51, {"first_frame": False}),
        (52, {"first_frame": 0}),
        (52, {"first_frame": True}),
    ],
)
def test_magi2_r2va_rejects_image_overflow(image_count, extra_params):
    magi2 = _magi2_model()
    with pytest.raises(BadRequestException):
        _check_input_constraints(
            {"image": image_count},
            "r2va",
            model=magi2,
            extra_params=extra_params,
        )


def test_magi2_r2va_video_audio_caps_and_no_total_cap():
    magi2 = _magi2_model()
    # 70 refs in total: MAGI-2 has NO H3 12-total cap.
    _check_input_constraints(
        {"image": 50, "video": 10, "audio": 10}, "r2va", model=magi2
    )
    # 15 refs in total on a different modal mix (still > H3's 12).
    _check_input_constraints({"image": 13, "video": 1, "audio": 1}, "r2va", model=magi2)
    for field in ("video", "audio"):
        with pytest.raises(BadRequestException):
            _check_input_constraints({field: 11}, "r2va", model=magi2)


def test_magi2_r2va_audio_only_allowed_but_needs_one_media():
    magi2 = _magi2_model()
    _check_input_constraints({"audio": 1}, "r2va", model=magi2)
    _check_input_constraints({"audio": 10}, "r2va", model=magi2)
    with pytest.raises(BadRequestException):
        _check_input_constraints({}, "r2va", model=magi2)
    with pytest.raises(BadRequestException):
        _check_input_constraints(
            {"image": 0, "video": 0, "audio": 0}, "r2va", model=magi2
        )


@pytest.mark.parametrize(
    "counts",
    [
        {"image": 1, "last_frame": 1},
        {"last_frame": 1},
        {"src_video": 1},
        {"image_mask": 1, "image": 1},
    ],
)
def test_magi2_r2va_rejects_non_reference_media_fields(counts):
    magi2 = _magi2_model()
    with pytest.raises(BadRequestException):
        _check_input_constraints(counts, "r2va", model=magi2)


def test_magi2_i2v_requires_exactly_one_image_and_no_other_media():
    magi2 = _magi2_model()
    _check_input_constraints({"image": 1}, "i2v", model=magi2)
    for counts in (
        {},
        {"image": 0},
        {"image": 2},
        {"image": 1, "video": 1},
        {"image": 1, "audio": 1},
        {"image": 1, "last_frame": 1},
    ):
        with pytest.raises(BadRequestException):
            _check_input_constraints(counts, "i2v", model=magi2)


@pytest.mark.parametrize(
    "counts",
    [
        {"image": 1},
        {"video": 1},
        {"audio": 1},
        {"last_frame": 1},
        {"src_video": 1},
    ],
)
def test_magi2_t2v_rejects_any_media(counts):
    magi2 = _magi2_model()
    with pytest.raises(BadRequestException):
        _check_input_constraints(counts, "t2v", model=magi2)


def test_magi2_t2v_accepts_no_media():
    magi2 = _magi2_model()
    _check_input_constraints({}, "t2v", model=magi2)
    _check_input_constraints({"image": 0, "video": 0, "audio": 0}, "t2v", model=magi2)


@pytest.mark.parametrize("task_type", ["l2va", "flf2v"])
def test_magi2_rejects_l2va_flf2v_with_clear_message(task_type):
    with pytest.raises(BadRequestException) as exc:
        _check_magi2_task_type(task_type, MAGI2_NAME)
    assert "MAGI-2" in exc.value.message
    assert "no last-frame/keyframe temporal conditioning" in exc.value.message

    # The pure constraints helper enforces the same guard for model-aware calls.
    with pytest.raises(BadRequestException):
        _check_input_constraints({"image": 1}, task_type, model=_magi2_model())


@pytest.mark.parametrize(
    "task_type", ["s2v", "sr", "vace", "v2a", "v2v", "rv2v", "r2v", "mv2v", "ads2v"]
)
def test_magi2_rejects_every_other_video_task_type(task_type):
    with pytest.raises(BadRequestException):
        _check_magi2_task_type(task_type, MAGI2_NAME)


def test_magi2_allows_only_its_three_task_types():
    for task_type in ("t2v", "i2v", "r2va"):
        assert task_type in _MAGI2_TASK_TYPES
        _check_magi2_task_type(task_type, MAGI2_NAME)
    # A MAGI-2 deployment has no other capabilities: non-video task types are
    # rejected too instead of being dispatched somewhere it cannot serve.
    for task_type in ("t2i", "i2i", "tts", "cover"):
        with pytest.raises(BadRequestException):
            _check_magi2_task_type(task_type, MAGI2_NAME)


def test_h3_r2va_caps_total_and_image_or_video_guard_unchanged():
    h3 = _h3_model()
    _check_input_constraints({"image": 9}, "r2va", model=h3)
    _check_input_constraints({"image": 6, "video": 3, "audio": 3}, "r2va", model=h3)
    for counts in (
        {"image": 10},
        {"video": 4},
        {"audio": 4},
        {"image": 7, "video": 3, "audio": 3},
        {"audio": 1},
    ):
        with pytest.raises(BadRequestException):
            _check_input_constraints(counts, "r2va", model=h3)

    # Model-omitted calls keep the historical H3 caps too.
    _check_input_constraints({"image": 9}, "r2va")
    with pytest.raises(BadRequestException):
        _check_input_constraints({"image": 10}, "r2va")
    with pytest.raises(BadRequestException):
        _check_input_constraints({"audio": 1}, "r2va")


def test_resolve_input_refs_applies_magi2_caps_with_first_frame(tmp_path, monkeypatch):
    monkeypatch.setattr("gpustack.routes.videos._output_root", lambda: str(tmp_path))
    user = 7
    day_dir = (
        tmp_path / "inputs" / "r2va-magi-2-w8a8" / "2026" / "12" / "29" / str(user)
    )
    day_dir.mkdir(parents=True)
    rels = []
    for i in range(51):
        rel = f"inputs/r2va-magi-2-w8a8/2026/12/29/{user}/img-{i}.png"
        (tmp_path / rel).write_bytes(b"\x89PNG\r\n\x1a\n")
        rels.append(rel)

    magi2 = _magi2_model()
    overrides = _resolve_input_refs(
        {"image": rels},
        user,
        "r2va",
        model=magi2,
        extra_params={"first_frame": 0},
    )
    assert len(overrides["image_path"].split(",")) == 51

    # Same 51 refs without first_frame: all references -> over 50.
    with pytest.raises(BadRequestException):
        _resolve_input_refs({"image": rels}, user, "r2va", model=magi2)

    # Unsupported MAGI-2 task types fail before resolving refs.
    with pytest.raises(BadRequestException):
        _resolve_input_refs({"image": rels[:1]}, user, "l2va", model=magi2)


def test_resolve_input_refs_none_still_enforces_magi2_requirements():
    # input_refs is absent entirely: MAGI-2 i2v/r2va must still be 400 here
    # instead of bypassing admission and reaching the engine.
    magi2 = _magi2_model()
    assert _resolve_input_refs(None, 7, "t2v", model=magi2) == {}
    for task_type in ("i2v", "r2va", "l2va", "flf2v", "tts"):
        with pytest.raises(BadRequestException):
            _resolve_input_refs(None, 7, task_type, model=magi2)


# ── MAGI-2 backfill ──────────────────────────────────────────────────────────


def _backfill_magi2(body, task_type):
    _backfill_magi2_engine_params(body, task_type)
    return body


def test_magi2_backfill_i2v_sets_first_frame_zero_without_h3_keys():
    body = _backfill_magi2({"image_path": "/a.png"}, "i2v")
    assert body["extra_params"] == {"first_frame": 0}
    assert "task" not in body["extra_params"]
    assert "frame_indices" not in body["extra_params"]
    # extra_params stays nested; no new top-level facade fields.
    assert "first_frame" not in body
    assert "reference_groups" not in body
    assert "reference_groups" not in body["extra_params"]


def test_magi2_backfill_i2v_preserves_caller_first_frame_and_params():
    body = _backfill_magi2(
        {"image_path": "/a.png", "extra_params": {"seed": 7, "first_frame": 0}},
        "i2v",
    )
    assert body["extra_params"] == {"seed": 7, "first_frame": 0}
    body = _backfill_magi2(
        {"image_path": "/a.png", "extra_params": {"first_frame": False}}, "i2v"
    )
    assert body["extra_params"]["first_frame"] is False


def test_magi2_backfill_r2va_defaults_first_frame_false_and_groups_order():
    body = _backfill_magi2(
        {
            "image_path": "/i0.png,/i1.png",
            "video_path": "/v0.mp4,/v1.mp4",
            "audio_path": "/a0.wav",
        },
        "r2va",
    )
    assert body["extra_params"] == {
        "first_frame": False,
        "reference_groups": [
            {"image": 0},
            {"image": 1},
            {"video": 0},
            {"video": 1},
            {"audio": 0},
        ],
    }
    # Videos must NOT carry their own audio track in the default groups.
    for group in body["extra_params"]["reference_groups"]:
        if "video" in group:
            assert "audio" not in group
    assert "task" not in body["extra_params"]
    assert "frame_indices" not in body["extra_params"]


def test_magi2_backfill_r2va_preserves_explicit_groups_verbatim():
    groups = [{"video": 0, "audio": "track"}, {"image": 1}]
    extra = {
        "reference_groups": groups,
        "first_frame": 0,
        "duration": 5.0,
    }
    body = _backfill_magi2(
        {
            "image_path": "/first.png,/ref.png",
            "video_path": "/v0.mp4",
            "extra_params": extra,
        },
        "r2va",
    )
    assert body["extra_params"]["reference_groups"] is groups
    assert body["extra_params"]["reference_groups"] == [
        {"video": 0, "audio": "track"},
        {"image": 1},
    ]
    assert body["extra_params"]["first_frame"] == 0
    assert body["extra_params"]["duration"] == 5.0

    # Explicit groups without first_frame: only default first_frame=false is
    # added; the groups are still untouched.
    body = _backfill_magi2(
        {"image_path": "/i.png", "extra_params": {"reference_groups": groups}},
        "r2va",
    )
    assert body["extra_params"]["reference_groups"] is groups
    assert body["extra_params"]["first_frame"] is False


@pytest.mark.parametrize(
    "first_frame,expected_images",
    [
        (0, [1, 2]),
        (1, [0, 2]),
        (True, [1, 2]),
    ],
)
def test_magi2_backfill_r2va_excludes_declared_first_frame_index(
    first_frame, expected_images
):
    body = _backfill_magi2(
        {
            "image_path": "/0.png,/1.png,/2.png",
            "video_path": "/v.mp4",
            "audio_path": "/a.wav",
            "extra_params": {"first_frame": first_frame},
        },
        "r2va",
    )
    assert body["extra_params"]["first_frame"] == first_frame
    assert body["extra_params"]["reference_groups"] == (
        [{"image": i} for i in expected_images] + [{"video": 0}, {"audio": 0}]
    )


def test_magi2_backfill_r2va_audio_only_groups():
    body = _backfill_magi2({"audio_path": "/a.wav,/b.wav"}, "r2va")
    assert body["extra_params"] == {
        "first_frame": False,
        "reference_groups": [{"audio": 0}, {"audio": 1}],
    }


def test_magi2_backfill_r2va_video_only_groups_have_no_track():
    body = _backfill_magi2({"video_path": "/v.mp4"}, "r2va")
    assert body["extra_params"] == {
        "first_frame": False,
        "reference_groups": [{"video": 0}],
    }


def test_magi2_backfill_r2va_replaces_non_dict_extra_params():
    body = _backfill_magi2({"audio_path": "/a.wav", "extra_params": "oops"}, "r2va")
    assert body["extra_params"] == {
        "first_frame": False,
        "reference_groups": [{"audio": 0}],
    }


def test_magi2_backfill_t2v_adds_no_params_and_no_h3_keys():
    body = _backfill_magi2({"prompt": "hi"}, "t2v")
    assert body == {"prompt": "hi"}
    assert "extra_params" not in body


def test_magi2_backfill_ignores_non_magi2_task_types():
    body = _backfill_magi2(
        {"image_path": "/a.png", "extra_params": {"seed": 1}}, "l2va"
    )
    assert body == {"image_path": "/a.png", "extra_params": {"seed": 1}}


# ── create_video_task wiring ─────────────────────────────────────────────────


def test_create_video_task_guards_magi2_before_h3_and_skips_h3_backfill():
    src = inspect.getsource(create_video_task)
    assert "magi2 = _is_magi2_video_deployment(model)" in src
    guard_at = src.index("_check_magi2_task_type(task_type, model_name)")
    assert src.index("magi2 = _is_magi2_video_deployment(model)") < guard_at
    # MAGI-2 unsupported task types are rejected before the H3 guards.
    assert guard_at < src.index("_H3_ONLY_TASK_TYPES")
    assert guard_at < src.index("_h3_ref2va_capability(model) is False")
    # H3-only and Ref2VA-partition guards are skipped for MAGI-2.
    assert src.count("not magi2") >= 2
    # MAGI-2 backfill is the if-branch; H3 stays in the else-branch.
    assert (
        "if magi2:\n"
        "        _backfill_magi2_engine_params(engine_body, task_type)\n"
        "    else:\n"
        "        _backfill_h3_engine_params(engine_body, model.backend, task_type)"
        in src
    )
    # Submit caps receive model context + caller extra_params (first_frame).
    assert "model=model" in src
    assert 'extra_params=body.get("extra_params")' in src


# ── upload endpoint caps ─────────────────────────────────────────────────────


def test_validate_upload_field_is_model_aware_for_magi2():
    magi2 = _magi2_model()
    files = [object() for _ in range(50)]
    assert (
        _validate_upload_field("r2va", MAGI2_NAME, "image", files, target_model=magi2)
        is True
    )
    with pytest.raises(BadRequestException):
        _validate_upload_field(
            "r2va", MAGI2_NAME, "image", files + [object()], target_model=magi2
        )
    for field in ("video", "audio"):
        assert (
            _validate_upload_field(
                "r2va",
                MAGI2_NAME,
                field,
                [object() for _ in range(10)],
                target_model=magi2,
            )
            is True
        )
        with pytest.raises(BadRequestException):
            _validate_upload_field(
                "r2va",
                MAGI2_NAME,
                field,
                [object() for _ in range(11)],
                target_model=magi2,
            )
    assert (
        _validate_upload_field(
            "i2v", MAGI2_NAME, "image", [object()], target_model=magi2
        )
        is False
    )
    with pytest.raises(BadRequestException):
        _validate_upload_field(
            "i2v",
            MAGI2_NAME,
            "image",
            [object(), object()],
            target_model=magi2,
        )


def test_validate_upload_field_h3_and_unknown_models_keep_old_caps():
    h3 = _h3_model()
    for field, cap in (("image", 9), ("video", 3), ("audio", 3)):
        assert (
            _validate_upload_field(
                "r2va",
                "minimax-h3-ref2va",
                field,
                [object() for _ in range(cap)],
                target_model=h3,
            )
            is True
        )
        with pytest.raises(BadRequestException):
            _validate_upload_field(
                "r2va",
                "minimax-h3-ref2va",
                field,
                [object() for _ in range(cap + 1)],
                target_model=h3,
            )
    # No target_model context -> historical model-agnostic caps (9 for r2va).
    assert (
        _validate_upload_field(
            "r2va", MAGI2_NAME, "image", [object() for _ in range(9)]
        )
        is True
    )
    with pytest.raises(BadRequestException):
        _validate_upload_field(
            "r2va", MAGI2_NAME, "image", [object() for _ in range(10)]
        )


def test_upload_endpoint_authorizes_before_target_lookup_and_cap_validation():
    src = inspect.getsource(upload_video_input)
    shape_at = src.index("_validate_upload_shape(task_type, model, field, files)")
    auth_at = src.index("model_allowed_for_user(")
    lookup_at = src.index("_resolve_upload_target_model(session, model)")
    validate_at = src.index("_validate_upload_field(")
    assert shape_at < auth_at < lookup_at < validate_at
    assert "target_model=target_model" in src


@pytest.mark.asyncio
async def test_resolve_upload_target_model_only_relaxes_all_magi2_routes(monkeypatch):
    magi2 = _magi2_model()
    h3 = _h3_model()

    class FakeRouteService:
        def __init__(self, session):
            pass

        async def resolve_route_targets(self, name):
            routes = {
                "route-magi2": [SimpleNamespace(model_id=1)],
                "route-h3": [SimpleNamespace(model_id=2)],
                "route-mixed": [
                    SimpleNamespace(model_id=1),
                    SimpleNamespace(model_id=2),
                ],
            }
            return routes.get(name, [])

    class FakeModelService:
        def __init__(self, session):
            pass

        async def get_by_id(self, model_id):
            return {1: magi2, 2: h3}.get(model_id)

        async def get_by_name(self, name):
            return None

    monkeypatch.setattr("gpustack.routes.videos.ModelRouteService", FakeRouteService)
    monkeypatch.setattr("gpustack.routes.videos.ModelService", FakeModelService)

    assert await _resolve_upload_target_model(object(), "route-magi2") is magi2
    assert await _resolve_upload_target_model(object(), "route-h3") is None
    assert await _resolve_upload_target_model(object(), "route-mixed") is None
    assert await _resolve_upload_target_model(object(), "route-unknown") is None
