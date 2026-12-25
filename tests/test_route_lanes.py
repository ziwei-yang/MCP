"""Tests for the three-lane routing (plan T10, section 4.7).

Every test uses a temporary database and a temporary config; no model is called.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import time
from typing import Any

import yaml

from agent_broker.config import DEFAULT_CONFIG_YAML, parse_and_validate_config
from agent_broker.models import ErrorCode, QuotaSnapshot, RuntimeRoutingState, WindowUsage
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


def _exhaust_account(svc: BrokerService, cfg: Any, acc_id: str, now: float) -> RuntimeRoutingState:
    acct = cfg.accounts[acc_id]
    subject = SUBJECTS[acc_id]
    for bucket in {w.quota_bucket for w in cfg.workers.values() if w.account == acc_id}:
        scope = make_quota_scope_id(acct.driver, canonical_subject_hash(subject), bucket)
        svc.db.commit_probe_snapshot(
            cfg,
            acc_id,
            subject,
            None,
            probe_seq=2,
            probe_started_at=now - 1,
            snapshots=[
                QuotaSnapshot(
                    quota_scope_id=scope,
                    driver=acct.driver,
                    bucket=bucket,
                    windows={"7d": WindowUsage("7d", 100.0, now + 5 * 86400, required=True)},
                    ordinary_usage_allowed=False,
                    probe_started_at=now - 2,
                    observed_at=now,
                    source="test",
                )
            ],
            now=now,
        )
    with svc.db.readonly() as conn:
        return svc.db.build_routing_state(conn, cfg, now)


def test_single_model_routes_one_forward_and_adversary_on_same_model(tmp_path: Path) -> None:
    """只有 1 个可用模型家族（且只有 1 个账号）时，排 forward1 + adversary，绝不排 forward2。"""
    svc, cfg, state = _service_and_state(tmp_path)
    # 停用 agy_opus_acc01，只留 opus_acc01 一个账号
    workers = {
        wid: (replace(w, enabled=False) if wid == "agy_opus_acc01" else w)
        for wid, w in cfg.workers.items()
    }
    cfg1 = replace(cfg, workers=workers)
    passed = {lane: ["claude-opus"] for lane in ALL_LANES}
    decision = route_lanes(cfg1, state, "review", missing=ALL_LANES, passed=passed)
    assert decision.picked_workers == {"forward1": "opus_acc01", "adversary": "opus_acc01"}
    assert "forward2" not in decision.picked_workers


def test_single_family_two_workers_never_runs_two_forwards(tmp_path: Path) -> None:
    """同一模型家族有 2 个账号时，正向仍只排 forward1 一路，反方优先分到另一个账号，绝不拿同一家族跑两路正向。"""
    svc, cfg, state = _service_and_state(tmp_path)
    passed = {lane: ["claude-opus"] for lane in ALL_LANES}
    decision = route_lanes(cfg, state, "review", missing=ALL_LANES, passed=passed)
    assert set(decision.picked_workers) == {"forward1", "adversary"}
    assert "forward2" not in decision.picked_workers
    assert len(set(decision.picked_workers.values())) == 2
    assert set(decision.picked_workers.values()) == {"opus_acc01", "agy_opus_acc01"}


def test_single_model_concurrency_one_runs_in_two_batches(tmp_path: Path) -> None:
    """1 个模型家族且 max_concurrency=1 时，分两批各排 1 路，不超并发，最终跑出 forward1 + adversary。"""
    svc, cfg, state = _service_and_state(tmp_path)
    workers = {
        wid: (
            replace(w, max_concurrency=1)
            if wid == "opus_acc01"
            else (replace(w, enabled=False) if wid == "agy_opus_acc01" else w)
        )
        for wid, w in cfg.workers.items()
    }
    cfg1 = replace(cfg, workers=workers)
    passed = {lane: ["claude-opus"] for lane in ALL_LANES}

    batch1 = route_lanes(cfg1, state, "review", missing=ALL_LANES, passed=passed)
    assert batch1.picked_workers == {"forward1": "opus_acc01"}

    # 第一批跑完释放并发后，第二批传 used_families + used_forward_families，forward2 跳过同家族，只排 adversary。
    batch2 = route_lanes(
        cfg1,
        state,
        "review",
        missing=("forward2", "adversary"),
        used_families=["claude-opus"],
        used_forward_families=["claude-opus"],
        passed=passed,
    )
    assert batch2.picked_workers == {"adversary": "opus_acc01"}


def test_two_models_route_two_forwards_and_adversary_reusing_one(tmp_path: Path) -> None:
    """2 个可用模型家族时，正向两路各用不同家族，反方共用其中一家。"""
    svc, cfg, state = _service_and_state(tmp_path)
    passed = {lane: ["claude-opus", "gemini-neon"] for lane in ALL_LANES}
    decision = route_lanes(cfg, state, "review", missing=ALL_LANES, passed=passed)
    assert set(decision.picked_workers) == set(ALL_LANES)
    fams = _families(cfg, decision.picked_workers)
    assert {fams["forward1"], fams["forward2"]} == {"claude-opus", "gemini-neon"}
    assert fams["adversary"] in {"claude-opus", "gemini-neon"}


def test_three_models_still_prefer_three_distinct_families(tmp_path: Path) -> None:
    """有 3 个或更多可用模型家族时，仍优先给反方用第三个不同家族。"""
    svc, cfg, state = _service_and_state(tmp_path)
    passed = {lane: ["claude-opus", "gemini-neon", "minimax"] for lane in ALL_LANES}
    decision = route_lanes(cfg, state, "review", missing=ALL_LANES, passed=passed)
    assert set(decision.picked_workers) == set(ALL_LANES)
    fams = _families(cfg, decision.picked_workers)
    assert len(set(fams.values())) == 3
    assert fams["forward1"] == "claude-opus"
    assert fams["forward2"] == "gemini-neon"
    assert fams["adversary"] == "minimax"


def test_rerun_or_reuse_prefers_unused_family_over_used_families(tmp_path: Path) -> None:
    """重跑单路或沿用旧路时，used_families 计入复用计数：有未用家族必先选未用家族，无未用家族才回退复用。"""
    svc, cfg, state = _service_and_state(tmp_path)
    # 1. 重跑反方：forward1=claude-opus、forward2=minimax 已成，还有 glm 可用，必选 glm 而非复用 minimax。
    d1 = route_lanes(
        cfg,
        state,
        "review",
        missing=("adversary",),
        used_families=["claude-opus", "minimax"],
        used_forward_families=["claude-opus", "minimax"],
        passed={"adversary": ["claude-opus", "minimax", "glm"]},
    )
    assert _families(cfg, d1.picked_workers) == {"adversary": "glm"}

    # 2. 只剩已占家族（claude-opus、minimax）可用时，回退复用 minimax（反方优先级更高）。
    d2 = route_lanes(
        cfg,
        state,
        "review",
        missing=("adversary",),
        used_families=["claude-opus", "minimax"],
        used_forward_families=["claude-opus", "minimax"],
        passed={"adversary": ["claude-opus", "minimax"]},
    )
    assert _families(cfg, d2.picked_workers) == {"adversary": "minimax"}

    # 3. 沿用 adversary=minimax，重跑 forward1+forward2：有 2 个未占家族（claude-opus, gemini-neon）优先它们。
    d3 = route_lanes(
        cfg,
        state,
        "review",
        missing=("forward1", "forward2"),
        used_families=["minimax"],
        used_forward_families=(),
        passed={
            "forward1": ["claude-opus", "gemini-neon", "minimax"],
            "forward2": ["claude-opus", "gemini-neon", "minimax"],
        },
    )
    assert set(_families(cfg, d3.picked_workers).values()) == {"claude-opus", "gemini-neon"}


def test_no_eligible_model_surfaces_broker_error_code(tmp_path: Path) -> None:
    """无可用模型时透传 broker 最高优先 error_code 与原因；能用名单在审核池无匹配模型时 error_code=None 且原因明确（P2-1）。"""
    svc, cfg, state = _service_and_state(tmp_path)
    # 分支 (a)：能用名单（不含 Fable）在审核池里没有匹配的模型 -> error_code=None 且原因明确。
    no_match = route_lanes(cfg, state, "review", missing=ALL_LANES, passed={l: [] for l in ALL_LANES})
    assert no_match.picked_workers == {}
    assert no_match.error_code is None
    assert no_match.reason and "能用名单（不含 Fable）在审核池里没有匹配的模型" in no_match.reason

    # 分支 (b)：名单内所有模型额度用完 -> 透传 broker 的 QUOTA_BLOCKED/QUOTA_EXCEEDED error_code 与原因。
    now = time.time()
    state = _exhaust_account(svc, cfg, "minimax_acc01", now)
    exhausted = route_lanes(
        cfg,
        state,
        "review",
        missing=ALL_LANES,
        passed={l: ["minimax"] for l in ALL_LANES},
    )
    assert exhausted.picked_workers == {}
    assert exhausted.error_code in (ErrorCode.QUOTA_EXCEEDED, ErrorCode.QUOTA_BLOCKED)
    assert exhausted.reason and "minimax_acc01" in exhausted.reason


def test_approved_models_exhausted_surfaces_broker_error_even_if_unapproved_worker_eligible(
    tmp_path: Path,
) -> None:
    """审核池里有未进能用名单的 deepseek_acc01 可用，但名单内模型全部额度耗尽时，仍透传名单内模型的最高优先 error_code。"""
    svc, cfg, state = _service_and_state(tmp_path)
    now = time.time()
    state = _exhaust_account(svc, cfg, "minimax_acc01", now)
    state = _exhaust_account(svc, cfg, "glm_acc01", now)
    # deepseek_acc01 仍是可用的，但不在 passed 名单里。
    decision = route_lanes(
        cfg,
        state,
        "review",
        missing=ALL_LANES,
        passed={l: ["minimax", "glm"] for l in ALL_LANES},
    )
    assert decision.picked_workers == {}
    assert decision.error_code in (ErrorCode.QUOTA_EXCEEDED, ErrorCode.QUOTA_BLOCKED)
    assert decision.reason and ("minimax_acc01" in decision.reason or "glm_acc01" in decision.reason)


def test_all_eligible_approved_models_already_tried_reports_exhausted_reason(tmp_path: Path) -> None:
    """名单内有模型本身可用，但全部被 used_forward_families/tried/tried_workers 排除时返回明确原因，并附带名单内其他不可用模型的原因（P2-3）。"""
    svc, cfg, state = _service_and_state(tmp_path)
    now = time.time()
    state = _exhaust_account(svc, cfg, "minimax_acc01", now)
    # 停用 agy_opus_acc01，留 opus_acc01 可用，minimax_acc01 额度用完。
    workers = {
        wid: (replace(w, enabled=False) if wid == "agy_opus_acc01" else w)
        for wid, w in cfg.workers.items()
    }
    cfg1 = replace(cfg, workers=workers)
    # forward1=claude-opus 已成，adversary 已试过 claude-opus 失败，下一批排 forward2 + adversary：
    decision = route_lanes(
        cfg1,
        state,
        "review",
        missing=("forward2", "adversary"),
        used_families=["claude-opus"],
        used_forward_families=["claude-opus"],
        tried={"adversary": ["claude-opus"]},
        passed={"forward2": ["claude-opus", "minimax"], "adversary": ["claude-opus", "minimax"]},
    )
    assert decision.picked_workers == {}
    assert decision.error_code is None
    assert decision.reason is not None
    assert "均已在本轮试过或已占满正向路" in decision.reason
    # P2-3：附带名单内不可用模型 minimax_acc01 的原因，不丢信息。
    assert "minimax_acc01" in decision.reason
