"""Tests for the three-lane routing (plan T10, section 4.7).

Every test uses a temporary database and a temporary config; no model is called.
"""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any

import yaml

from agent_broker.config import DEFAULT_CONFIG_YAML, parse_and_validate_config
from agent_broker.models import QuotaSnapshot, RuntimeRoutingState, WindowUsage
from agent_broker.router import canonical_model_family, make_quota_scope_id, route_lanes
from agent_broker.runner import BrokerService

SUBJECTS = {
    "agy_acc01": "agy@example.com",
    "claude_acc01": "claude@example.com",
    "codex_acc01": "codex@example.com",
    "minimax_acc01": "minimax:abc@api.minimaxi.com",
    "glm_acc01": "glm:abc@open.bigmodel.cn",
    "deepseek_acc01": "deepseek:abc@api.deepseek.com",
}

ALL_LANES = ("forward1", "forward2", "adversary")


def _lane_config(tmp_path: Path) -> dict[str, Any]:
    d = yaml.safe_load(DEFAULT_CONFIG_YAML)
    d["drivers"]["claude"]["allowed_models"] = ["claude-opus-5-6"]
    d["drivers"]["minimax"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["read_only", "write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["MiniMax-M4"],
    }
    d["drivers"]["glm"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["read_only", "write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["glm-5.4[1m]"],
    }
    d["drivers"]["deepseek"] = {
        "binary": "claude",
        "enabled": True,
        "capabilities": ["read_only", "write"],
        "probe": {"enabled": True, "timeout_seconds": 6},
        "allowed_models": ["deepseek-v4-pro"],
    }
    d["accounts"]["minimax_acc01"] = {
        "driver": "minimax",
        "enabled": True,
        "label": "MiniMax",
        "auth_isolation": {"mode": "isolated", "env": {"MINIMAX_CONFIG_DIR": str(tmp_path / "mm")}},
    }
    d["accounts"]["glm_acc01"] = {
        "driver": "glm",
        "enabled": True,
        "label": "GLM",
        "auth_isolation": {"mode": "isolated", "env": {"GLM_CONFIG_DIR": str(tmp_path / "glm")}},
    }
    d["accounts"]["deepseek_acc01"] = {
        "driver": "deepseek",
        "enabled": True,
        "label": "DeepSeek",
        "auth_isolation": {"mode": "isolated", "env": {"DEEPSEEK_CONFIG_DIR": str(tmp_path / "ds")}},
    }
    d["workers"]["opus_acc01"]["model"] = "claude-opus-5-6"
    d["workers"]["minimax_acc01"] = {
        "account": "minimax_acc01",
        "quota_bucket": "default",
        "model": "MiniMax-M4",
        "effort": "high",
        "enabled": True,
        "weight": 1.0,
    }
    d["workers"]["glm_acc01"] = {
        "account": "glm_acc01",
        "quota_bucket": "default",
        "model": "glm-5.4[1m]",
        "effort": "high",
        "enabled": True,
        "weight": 1.0,
    }
    d["workers"]["deepseek_acc01"] = {
        "account": "deepseek_acc01",
        "quota_bucket": "default",
        "model": "deepseek-v4-pro",
        "effort": "high",
        "enabled": True,
        "weight": 1.0,
    }
    d["pools"]["review"] = {
        "fallback_on_non_quota_error": False,
        "fallback_on_concurrency_full": False,
        "tiers": [
            {"name": "primary", "strategy": "remaining_weighted", "workers": ["opus_acc01", "neo_acc01"]},
            {
                "name": "secondary",
                "strategy": "remaining_weighted",
                "workers": ["minimax_acc01", "glm_acc01", "deepseek_acc01", "codex_acc01"],
                "announce_fallback": True,
            },
            {
                "name": "fallback",
                "strategy": "remaining_weighted",
                "workers": ["agy_opus_acc01"],
                "announce_fallback": True,
            },
        ],
    }
    return d


def _service_and_state(tmp_path: Path) -> tuple[BrokerService, Any, RuntimeRoutingState]:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(_lane_config(tmp_path)), encoding="utf-8")
    svc = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state")
    cfg, _warnings = svc.load_config()
    now = time.time()
    for acc_id, subject in SUBJECTS.items():
        acct = cfg.accounts[acc_id]
        buckets = {w.quota_bucket for w in cfg.workers.values() if w.account == acc_id}
        for bucket in buckets:
            scope = make_quota_scope_id(acct.driver, canonical_subject_hash(subject), bucket)
            svc.db.commit_probe_snapshot(
                cfg,
                acc_id,
                subject,
                None,
                probe_seq=1,
                probe_started_at=now - 2,
                snapshots=[
                    QuotaSnapshot(
                        quota_scope_id=scope,
                        driver=acct.driver,
                        bucket=bucket,
                        windows={"7d": WindowUsage("7d", 10.0, now + 5 * 86400, required=True)},
                        ordinary_usage_allowed=True,
                        probe_started_at=now - 5,
                        observed_at=now - 1,
                        source="test",
                    )
                ],
                now=now,
            )
    with svc.db.readonly() as conn:
        state = svc.db.build_routing_state(conn, cfg, now)
    return svc, cfg, state


def canonical_subject_hash(subject: str) -> str:
    from agent_broker.router import compute_subject_hash

    return compute_subject_hash(subject)


def _with_fable(cfg: Any) -> Any:
    """A config that also has a Fable worker in the review pool.

    The config validator refuses a Fable model in the config file, so the worker is
    added to the parsed config directly.
    """
    from dataclasses import replace

    fable = replace(cfg.workers["opus_acc01"], worker_id="fable_acc01", model="claude-fable-5-6")
    workers = {**cfg.workers, "fable_acc01": fable}
    review = cfg.pools["review"]
    tiers = tuple(
        replace(t, workers=t.workers + ("fable_acc01",)) if t.name == "fallback" else t
        for t in review.tiers
    )
    pools = {**cfg.pools, "review": replace(review, tiers=tiers)}
    return replace(cfg, workers=workers, pools=pools)


def _families(cfg: Any, picks: dict[str, str]) -> dict[str, str]:
    return {lane: canonical_model_family(cfg.workers[wid].model) for lane, wid in picks.items()}


def test_three_distinct_families(tmp_path: Path) -> None:
    """The three lanes get three different model families (plan 4.7)."""
    svc, cfg, state = _service_and_state(tmp_path)
    decision = route_lanes(
        cfg,
        state,
        "review",
        missing=ALL_LANES,
        passed={"forward1": ["claude-opus"], "forward2": ["gemini-neon"], "adversary": ["minimax"]},
    )
    assert set(decision.picked_workers) == set(ALL_LANES)
    fams = _families(cfg, decision.picked_workers)
    assert len(set(fams.values())) == 3, fams
    assert fams["forward1"] == "claude-opus"
    assert fams["forward2"] == "gemini-neon"
    assert fams["adversary"] == "minimax"


def test_fable_never_selected(tmp_path: Path) -> None:
    """Fable is in the pool and is still never picked (plan 4.7)."""
    svc, cfg, state = _service_and_state(tmp_path)
    cfg = _with_fable(cfg)
    decision = route_lanes(
        cfg,
        state,
        "review",
        missing=ALL_LANES,
        passed={
            "forward1": ["claude-opus", "claude-fable"],
            "forward2": ["gemini-neon", "claude-fable"],
            "adversary": ["minimax", "claude-fable"],
        },
    )
    picked = list(decision.picked_workers.values())
    assert picked
    assert "fable_acc01" not in picked
    for wid in picked:
        assert "fable" not in cfg.workers[wid].model.lower()


def test_forward_prefers_opus_and_neon(tmp_path: Path) -> None:
    """The forward lanes prefer Opus first and Neon second (plan 4.7)."""
    svc, cfg, state = _service_and_state(tmp_path)
    decision = route_lanes(
        cfg,
        state,
        "review",
        missing=("forward1", "forward2"),
        passed={"forward1": ["claude-opus", "gemini-neon"], "forward2": ["claude-opus", "gemini-neon"]},
    )
    fams = _families(cfg, decision.picked_workers)
    assert fams == {"forward1": "claude-opus", "forward2": "gemini-neon"}


def test_adversary_prefers_minimax_glm_deepseek_codex(tmp_path: Path) -> None:
    """The adversary prefers MiniMax, then GLM, then DeepSeek, then Codex (plan 4.7)."""
    svc, cfg, state = _service_and_state(tmp_path)
    passed = {"adversary": ["minimax", "glm", "deepseek", "gpt"]}
    decision = route_lanes(cfg, state, "review", missing=("adversary",), passed=passed)
    assert _families(cfg, decision.picked_workers) == {"adversary": "minimax"}

    # MiniMax is taken by another lane: the adversary moves on to GLM.
    decision2 = route_lanes(
        cfg,
        state,
        "review",
        missing=("adversary",),
        used_families=["minimax"],
        passed=passed,
    )
    assert _families(cfg, decision2.picked_workers) == {"adversary": "glm"}

    decision3 = route_lanes(
        cfg,
        state,
        "review",
        missing=("adversary",),
        used_families=["minimax", "glm"],
        passed=passed,
    )
    assert _families(cfg, decision3.picked_workers) == {"adversary": "deepseek"}

    decision4 = route_lanes(
        cfg,
        state,
        "review",
        missing=("adversary",),
        used_families=["minimax", "glm", "deepseek"],
        passed=passed,
    )
    assert _families(cfg, decision4.picked_workers) == {"adversary": "gpt"}


def test_only_models_listed_for_the_lane(tmp_path: Path) -> None:
    """Only the models listed as usable for that lane may enter (plan 4.7, P27)."""
    svc, cfg, state = _service_and_state(tmp_path)
    decision = route_lanes(
        cfg,
        state,
        "review",
        missing=("adversary",),
        passed={"adversary": ["deepseek"]},
    )
    assert _families(cfg, decision.picked_workers) == {"adversary": "deepseek"}

    # A lane without a usable model has nobody to run it.
    empty = route_lanes(cfg, state, "review", missing=("adversary",), passed={"adversary": []})
    assert empty.picked_workers == {}
    assert empty.reason


def test_same_family_two_accounts_not_paired(tmp_path: Path) -> None:
    """Two accounts of one family never take two lanes at once (plan 4.7)."""
    svc, cfg, state = _service_and_state(tmp_path)
    decision = route_lanes(
        cfg,
        state,
        "review",
        missing=("forward1", "forward2"),
        passed={"forward1": ["claude-opus"], "forward2": ["claude-opus"]},
    )
    picks = decision.picked_workers
    assert len(picks) == 1, "only one lane can be filled, the other family is busy"
    picked_worker = picks.get("forward1") or picks.get("forward2")
    assert picked_worker in ("opus_acc01", "agy_opus_acc01")
    assert canonical_model_family(cfg.workers[picked_worker].model) == "claude-opus"
