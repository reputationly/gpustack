import types

import pytest

from gpustack.api.exceptions import BadRequestException
from gpustack.routes.models import validate_vllm_omni_distributed_ray
from gpustack.schemas.models import (
    BackendEnum,
    ModelInstanceDeploymentMetadata,
)
from gpustack.worker.backends import vllm_omni as vllm_omni_module
from gpustack.worker.backends.vllm_omni import VLLMOmniServer
from gpustack_runtime.deployer import ContainerPort


def _make_command_server(backend_parameters=None):
    server = VLLMOmniServer.__new__(VLLMOmniServer)
    server.inference_backend = None
    server._model_path = "/models/magi2"
    server._worker = types.SimpleNamespace(ip="10.0.0.216", ifname="enp131s0f0")
    server._model_instance = types.SimpleNamespace(
        model_name="magi2-482b-w8a8",
        gpu_indexes=[0, 1, 2, 3],
        ports=[40061, 40062],
        computed_resource_claim=None,
        mounted_loras=None,
    )
    server._model = types.SimpleNamespace(
        name="magi2-482b-w8a8",
        backend=BackendEnum.VLLM_OMNI,
        backend_parameters=list(backend_parameters or []),
        backend_version=None,
        categories=["video"],
        env={},
    )
    return server


def test_vllm_omni_single_node_command_does_not_inject_ray():
    server = _make_command_server()

    arguments, injected = server._build_command_args(port=40061)

    assert arguments[:4] == ["vllm", "serve", "/models/magi2", "--omni"]
    assert "--distributed-executor-backend" not in arguments
    assert "--host" in arguments and "--port" in arguments
    assert "--distributed-executor-backend" not in injected


def test_vllm_omni_distributed_command_injects_ray():
    server = _make_command_server()

    arguments, injected = server._build_command_args(port=40061, is_distributed=True)

    assert arguments.count("--distributed-executor-backend") == 1
    index = arguments.index("--distributed-executor-backend")
    assert arguments[index + 1] == "ray"
    assert "--distributed-executor-backend" in injected
    assert "ray" in injected


def test_vllm_omni_distributed_command_keeps_user_ray_without_duplicate():
    server = _make_command_server(
        backend_parameters=["--distributed-executor-backend", "ray"]
    )

    arguments, injected = server._build_command_args(port=40061, is_distributed=True)

    assert arguments.count("--distributed-executor-backend") == 1
    assert "--distributed-executor-backend" not in injected
    assert "ray" not in injected


def test_vllm_omni_distributed_command_accepts_inline_ray():
    server = _make_command_server(
        backend_parameters=["--distributed-executor-backend=ray"]
    )

    arguments, _ = server._build_command_args(port=40061, is_distributed=True)

    assert sum(a.startswith("--distributed-executor-backend") for a in arguments) == 1


@pytest.mark.parametrize(
    "backend_parameters",
    [
        ["--distributed-executor-backend", "mp"],
        ["--distributed-executor-backend=mp"],
        ["--distributed-executor-backend", "external_launcher"],
    ],
)
def test_vllm_omni_distributed_command_rejects_non_ray(backend_parameters):
    server = _make_command_server(backend_parameters=backend_parameters)

    with pytest.raises(
        ValueError, match="only supports --distributed-executor-backend ray"
    ):
        server._build_command_args(port=40061, is_distributed=True)


def test_vllm_omni_strips_user_host_port():
    server = _make_command_server(
        backend_parameters=["--host", "0.0.0.0", "--port=9999", "--foo"]
    )

    arguments, _ = server._build_command_args(port=40061)

    assert "--foo" in arguments
    assert "0.0.0.0" not in arguments
    assert "9999" not in arguments
    assert arguments.count("--host") == 1
    assert arguments[arguments.index("--host") + 1] == "10.0.0.216"
    assert arguments[arguments.index("--port") + 1] == "40061"


def _make_ray_server(worker_ip="10.0.0.216", instance_worker_ip="10.0.0.216"):
    server = VLLMOmniServer.__new__(VLLMOmniServer)
    server._config = types.SimpleNamespace(ray_port_range="41000-41999")
    server._worker = types.SimpleNamespace(ip=worker_ip, ifname="enp131s0f0")
    server._model_instance = types.SimpleNamespace(worker_ip=instance_worker_ip)
    return server


def test_vllm_omni_ray_configuration_leader():
    server = _make_ray_server()

    command, arguments, ports = server._build_ray_configuration(is_leader=True)

    assert command == ["ray", "start"]
    assert "--head" in arguments
    assert "--port=41000" in arguments
    assert "--node-ip-address=10.0.0.216" in arguments
    assert {p.internal for p in ports} >= {41000, 41002, 41003, 41007, 41008, 41009}


def test_vllm_omni_ray_configuration_follower():
    server = _make_ray_server(worker_ip="10.0.0.221")

    command, arguments, _ = server._build_ray_configuration(is_leader=False)

    assert command == ["ray", "start"]
    assert "--head" not in arguments
    assert "--address=10.0.0.216:41000" in arguments
    assert "--node-ip-address=10.0.0.221" in arguments


def test_vllm_omni_ray_env_defaults_and_preserves_overrides():
    server = _make_ray_server()
    server._model_instance.ports = [40061, 40062]
    server._get_selected_gpu_devices = lambda: [types.SimpleNamespace(vendor="NVIDIA")]

    env = {}
    server._apply_ray_env(env)
    assert env == {
        "VLLM_HOST_IP": "10.0.0.216",
        "VLLM_PORT": "40062",
        "RAY_LOG_TO_STDERR": "0",
        "RAY_BACKEND_LOG_LEVEL": "warning",
        "NCCL_SOCKET_IFNAME": "=enp131s0f0",
        "GLOO_SOCKET_IFNAME": "enp131s0f0",
    }

    env = {
        "RAY_LOG_TO_STDERR": "1",
        "RAY_BACKEND_LOG_LEVEL": "info",
        "NCCL_SOCKET_IFNAME": "mlx5_0",
        "GLOO_SOCKET_IFNAME": "eth0",
    }
    server._apply_ray_env(env)
    assert env["RAY_LOG_TO_STDERR"] == "1"
    assert env["RAY_BACKEND_LOG_LEVEL"] == "info"
    assert env["NCCL_SOCKET_IFNAME"] == "mlx5_0"
    assert env["GLOO_SOCKET_IFNAME"] == "eth0"


def test_vllm_omni_ray_env_skips_vllm_port_without_distributed_port():
    server = _make_ray_server()
    server._model_instance.ports = [40061]
    server._get_selected_gpu_devices = lambda: [types.SimpleNamespace(vendor="NVIDIA")]

    env = {}
    server._apply_ray_env(env)

    assert "VLLM_PORT" not in env


def _make_workload_server(worker_ip="10.0.0.216", instance_worker_ip="10.0.0.216"):
    server = VLLMOmniServer.__new__(VLLMOmniServer)
    server._config = types.SimpleNamespace(ray_port_range="41000-41999")
    server._worker = types.SimpleNamespace(ip=worker_ip, ifname="enp131s0f0")
    server._model_instance = types.SimpleNamespace(
        worker_ip=instance_worker_ip,
        model_name="magi2-482b-w8a8",
        gpu_indexes=[0, 1, 2, 3],
    )
    server._get_configured_image = lambda: "registry/magi2:test"
    server._get_configured_resources = lambda: None
    server._get_configured_mounts = lambda: []
    server._get_extra_mounts = lambda: []
    server._get_container_env_config = lambda env: types.SimpleNamespace(
        user=None, group=None, shm_size_gib=1.0
    )
    server._transform_workload_plan = lambda plan: plan
    return server


def _workload_metadata(distributed=False, leader=False, follower=False):
    return ModelInstanceDeploymentMetadata(
        name="magi2-test",
        distributed=distributed,
        distributed_leader=leader,
        distributed_follower=follower,
    )


def test_vllm_omni_non_distributed_workload_has_no_ray_sidecar(monkeypatch):
    server = _make_workload_server()
    server._get_configured_ports = lambda: [ContainerPort(internal=40061)]
    captured = []
    monkeypatch.setattr(
        vllm_omni_module, "create_workload", lambda plan: captured.append(plan)
    )

    server._create_workload(
        deployment_metadata=_workload_metadata(),
        command=None,
        command_script=None,
        command_args=["vllm", "serve", "/models/magi2", "--omni"],
        env={"A": "1"},
    )

    containers = captured[0].containers
    assert [c.name for c in containers] == ["default"]
    assert containers[0].execution.command is None
    assert containers[0].execution.args[0:4] == [
        "vllm",
        "serve",
        "/models/magi2",
        "--omni",
    ]


def test_vllm_omni_ray_leader_workload_has_ray_head_sidecar(monkeypatch):
    server = _make_workload_server()
    server._get_configured_ports = lambda: [
        ContainerPort(internal=40061),
        ContainerPort(internal=40062),
    ]
    captured = []
    monkeypatch.setattr(
        vllm_omni_module, "create_workload", lambda plan: captured.append(plan)
    )

    server._create_workload(
        deployment_metadata=_workload_metadata(distributed=True, leader=True),
        command=None,
        command_script=None,
        command_args=[
            "vllm",
            "serve",
            "/models/magi2",
            "--omni",
            "--distributed-executor-backend",
            "ray",
        ],
        env={"RAY_LOG_TO_STDERR": "0", "RAY_BACKEND_LOG_LEVEL": "warning"},
    )

    containers = captured[0].containers
    assert [c.name for c in containers] == ["default", "ray-head"]
    main, ray_head = containers
    assert main.execution.command is None
    assert "--distributed-executor-backend" in main.execution.args
    assert main.ports == [
        ContainerPort(internal=40061),
        ContainerPort(internal=40062),
    ]
    assert "/tmp" in [m.path for m in main.mounts]
    assert any(m.path == "/tmp" and m.volume == "tmp-volume" for m in main.mounts)
    assert ray_head.execution.command[:2] == ["ray", "start"]
    assert "--head" in ray_head.execution.command
    assert "--port=41000" in ray_head.execution.command
    assert {p.internal for p in ray_head.ports} >= {41000, 41002, 41007}
    assert {e.name: e.value for e in ray_head.envs}["RAY_LOG_TO_STDERR"] == "1"
    assert {e.name: e.value for e in main.envs}["RAY_LOG_TO_STDERR"] == "0"
    assert any(m.path == "/tmp" and m.volume == "tmp-volume" for m in ray_head.mounts)


def test_vllm_omni_ray_follower_workload_runs_ray_start(monkeypatch):
    server = _make_workload_server(
        worker_ip="10.0.0.221", instance_worker_ip="10.0.0.216"
    )
    server._get_configured_ports = lambda: [
        ContainerPort(internal=40061),
        ContainerPort(internal=40062),
    ]
    captured = []
    monkeypatch.setattr(
        vllm_omni_module, "create_workload", lambda plan: captured.append(plan)
    )

    server._create_workload(
        deployment_metadata=_workload_metadata(distributed=True, follower=True),
        command=None,
        command_script=None,
        command_args=[
            "vllm",
            "serve",
            "/models/magi2",
            "--omni",
            "--distributed-executor-backend",
            "ray",
        ],
        env={"A": "1"},
    )

    containers = captured[0].containers
    assert [c.name for c in containers] == ["default"]
    follower = containers[0]
    assert follower.execution.command[:2] == ["ray", "start"]
    assert "--address=10.0.0.216:41000" in follower.execution.command
    assert "--node-ip-address=10.0.0.221" in follower.execution.command
    assert follower.execution.command_script is None
    assert {p.internal for p in follower.ports} >= {
        41003,
        41004,
        41005,
        41006,
        41007,
        41008,
        41009,
    }
    assert "/tmp" not in [m.path for m in follower.mounts]


@pytest.mark.parametrize(
    "backend,distributed,params,gpus_per_replica,raises",
    [
        (
            BackendEnum.VLLM_OMNI,
            True,
            ["--distributed-executor-backend", "ray"],
            16,
            False,
        ),
        (
            BackendEnum.VLLM_OMNI,
            True,
            ["--distributed-executor-backend=ray"],
            16,
            False,
        ),
        (
            BackendEnum.VLLM_OMNI,
            True,
            ["--distributed-executor-backend", "mp"],
            16,
            True,
        ),
        (BackendEnum.VLLM_OMNI, True, None, 16, True),
        (
            BackendEnum.VLLM_OMNI,
            True,
            ["--distributed-executor-backend", "ray"],
            None,
            True,
        ),
        (BackendEnum.VLLM_OMNI, False, None, None, False),
        (
            BackendEnum.VLLM,
            True,
            ["--distributed-executor-backend", "mp"],
            None,
            False,
        ),
    ],
)
def test_validate_vllm_omni_distributed_ray(
    backend, distributed, params, gpus_per_replica, raises
):
    model = types.SimpleNamespace(
        backend=backend,
        distributed_inference_across_workers=distributed,
        backend_parameters=params,
        gpu_selector=(
            types.SimpleNamespace(gpus_per_replica=gpus_per_replica)
            if gpus_per_replica
            else None
        ),
    )

    if raises:
        with pytest.raises(BadRequestException):
            validate_vllm_omni_distributed_ray(model)
    else:
        validate_vllm_omni_distributed_ray(model)
