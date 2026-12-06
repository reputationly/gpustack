"""宿主 RAM 记账：可配置 + 拒因归因。

背景：LightX2V / vLLM-Omni 这类 profile 后端把整卡记为 VRAM，但主机 RAM 曾经
一律记 2 GiB。vLLM-Omni 实测单副本最高 186 GiB，于是调度一路放行、容器起来
加载权重时被内核 OOM 杀掉，界面上只看到「一直 starting」，看不出是内存不足。
"""

import pytest

from gpustack.policies.candidate_selectors.lightx2v_resource_fit_selector import (
    _MIN_RAM_CLAIM,
    parse_ram_claim,
    resolve_ram_claim,
)
from gpustack.schemas.models import Model


def _model(env=None, name="m"):
    m = Model(name=name, replicas=1)
    m.env = env
    return m


class TestParseRamClaim:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("206158430208", 206158430208),  # 裸字节
            ("192GiB", 192 * 1024**3),
            ("192G", 192 * 1024**3),
            ("192GB", 192 * 1024**3),
            ("192gib", 192 * 1024**3),  # 大小写不敏感
            ("512M", 512 * 1024**2),
            ("1T", 1024**4),
        ],
    )
    def test_accepts_bytes_and_human_units(self, raw, expected):
        assert parse_ram_claim(raw) == expected

    @pytest.mark.parametrize("raw", ["", "  ", "abc", "192XB", "GiB", "-5G"])
    def test_rejects_garbage(self, raw):
        with pytest.raises(ValueError):
            parse_ram_claim(raw)


class TestResolveRamClaim:
    def test_defaults_to_minimum_when_unset(self):
        assert resolve_ram_claim(_model()) == _MIN_RAM_CLAIM
        assert resolve_ram_claim(_model(env={})) == _MIN_RAM_CLAIM

    def test_reads_env_override(self):
        m = _model(env={"GPUSTACK_MODEL_RAM_CLAIM": "192GiB"})
        assert resolve_ram_claim(m) == 192 * 1024**3

    def test_invalid_value_falls_back_instead_of_crashing(self):
        # 一个写错的值不能让模型彻底调度不了 —— 退回 2 GiB 并告警，
        # 至少行为和改动前一致。
        m = _model(env={"GPUSTACK_MODEL_RAM_CLAIM": "notanumber"}, name="broken")
        assert resolve_ram_claim(m) == _MIN_RAM_CLAIM
