"""Manual refresh must not be swallowed by the post-error rest window, and skipped accounts must be reported.

Covers the three cases that used to look like "the terminal works but agent-broker fails":
  (a) the operator asks for a refresh while the account is still resting after a failed probe;
  (b) an automatic (non-forced) refresh during that rest window;
  (c) another process currently holding the probe lease.
"""

from __future__ import annotations

import os
from pathlib import Path
import time
from typing import Any

import pytest
import yaml

from agent_broker.adapters import build_default_registry
from agent_broker.models import ProbeResult, QuotaSnapshot, WindowUsage
from agent_broker.router import compute_subject_hash, make_quota_scope_id
from agent_broker.runner import BrokerService

ACCOUNT_ID = "probe_acc01"
SUBJECT = "probe@example.com"


def _write_config(tmp_path: Path) -> Path:
    """One probe-able compat account; nothing else may touch the real config dir."""
    acct_dir = tmp_path / "acct" / "deepseek"
    acct_dir.mkdir(parents=True)
    (acct_dir / "api_key").write_text("sk-unit-test-key\n", encoding="utf-8")
    cfg: dict[str, Any] = {
        "schema_version": 1,
        "drivers": {
            "deepseek": {
                "binary": "claude",
                "enabled": True,
                "capabilities": ["read_only", "write"],
                "allowed_models": ["deepseek-chat"],
            }
        },
        "accounts": {
            ACCOUNT_ID: {
                "driver": "deepseek",
                "enabled": True,
                "auth_isolation": {
                    "mode": "isolated",
                    "env": {"DEEPSEEK_CONFIG_DIR": str(acct_dir)},
                },
            }
        },
        "workers": {
            ACCOUNT_ID: {
                "account": ACCOUNT_ID,
                "quota_bucket": "default",
                "model": "deepseek-chat",
            }
        },
        "roles": {"implement": {"pool": "execution", "mode": "write"}},
        "pools": {
            "execution": {"tiers": [{"name": "primary", "workers": [ACCOUNT_ID]}]}
        },
    }
    cfg_path = tmp_path / "cfg" / "config.yaml"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    return cfg_path


@pytest.fixture
def svc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[BrokerService, Any, list[str]]:
    """Broker service whose only adapter is a fake probe (never shells out)."""
    cfg_path = _write_config(tmp_path)
    registry = build_default_registry()
    probed: list[str] = []

    def _fake_probe(dcfg: Any, acfg: Any, timeout_s: float) -> ProbeResult:
        probed.append(acfg.account_id)
        shash = compute_subject_hash(SUBJECT)
        now = time.time()
        snap = QuotaSnapshot(
            quota_scope_id=make_quota_scope_id(acfg.driver, shash, "default"),
            driver=acfg.driver,
            bucket="default",
            windows={"5h": WindowUsage("5h", 10.0), "7d": WindowUsage("7d", 20.0)},
            ordinary_usage_allowed=True,
            probe_seq=0,
            probe_started_at=now,
            observed_at=now,
        )
        return ProbeResult(
            account_id=acfg.account_id,
            driver=acfg.driver,
            account_subject=SUBJECT,
            cred_fingerprint="unit-test-fingerprint",
            snapshots_by_bucket={"default": snap},
        )

    monkeypatch.setattr(registry.get("deepseek"), "probe_quota", _fake_probe)
    service = BrokerService(config_path=cfg_path, state_dir=tmp_path / "state", registry=registry)
    cfg, warnings = service.load_config()
    assert warnings == []
    return service, cfg, probed


def _lease_row(svc: BrokerService) -> Any:
    with svc.db.readonly() as conn:
        return conn.execute(
            "SELECT error_count, backoff_until, last_error FROM probe_leases WHERE account_id=?",
            (ACCOUNT_ID,),
        ).fetchone()


def test_forced_refresh_probes_during_backoff_and_clears_stale_error(
    svc: tuple[BrokerService, Any, list[str]],
) -> None:
    """(a) A manual refresh ignores the post-error rest window and clears the old error."""
    service, cfg, probed = svc
    # the lease row exists after the first attempt, then the failed probe pushes the rest window
    assert service.db.acquire_probe_lease(ACCOUNT_ID, lease_seconds=1.0) is not None
    service.db.release_probe_lease_error(ACCOUNT_ID, "claude auth status failed rc=1", 30.0)
    assert service.db.probe_block_seconds(ACCOUNT_ID)["rest_left"] > 0.0

    res = service.refresh_quotas(cfg, force=True)

    assert res["errors"] == {}
    assert res["skipped"] == {}
    assert probed == [ACCOUNT_ID]
    assert res["refreshed"], res

    row = _lease_row(service)
    assert row["last_error"] is None
    assert int(row["error_count"]) == 0
    assert float(row["backoff_until"]) == 0.0

    # the status view no longer shows the stale probe error
    status = service.engine_status(refresh=False)
    worker = next(w for w in status["workers"] if w["account"] == ACCOUNT_ID)
    assert worker["last_probe_error"] is None


def test_non_forced_refresh_skips_backoff_account_and_reports_reason(
    svc: tuple[BrokerService, Any, list[str]],
) -> None:
    """(b) An automatic refresh still respects the rest window, but says so."""
    service, cfg, probed = svc
    assert service.db.acquire_probe_lease(ACCOUNT_ID, lease_seconds=1.0) is not None
    service.db.release_probe_lease_error(ACCOUNT_ID, "claude auth status failed rc=1", 30.0)

    res = service.refresh_quotas(cfg)

    assert probed == []
    assert res["refreshed"] == []
    assert res["errors"] == {}
    assert ACCOUNT_ID in res["skipped"]
    reason = res["skipped"][ACCOUNT_ID]
    assert "歇息" in reason and "秒" in reason
    assert service.db.probe_block_seconds(ACCOUNT_ID)["rest_left"] > 0.0


def test_forced_refresh_does_not_steal_a_lease_held_by_another_process(
    svc: tuple[BrokerService, Any, list[str]],
) -> None:
    """(c) A live lease of another process is never stolen, not even by a forced refresh."""
    service, cfg, probed = svc
    seq = service.db.acquire_probe_lease(ACCOUNT_ID, lease_seconds=60.0)
    assert seq is not None

    res = service.refresh_quotas(cfg, force=True)

    assert probed == []
    assert res["refreshed"] == []
    assert res["errors"] == {}
    assert ACCOUNT_ID in res["skipped"]
    reason = res["skipped"][ACCOUNT_ID]
    assert "别的进程" in reason and "秒" in reason


def test_engine_status_refresh_reports_skipped_accounts(
    svc: tuple[BrokerService, Any, list[str]],
) -> None:
    """The status --refresh / engine_status(refresh=True) output carries the skipped field."""
    service, _cfg, _probed = svc
    service.db.acquire_probe_lease(ACCOUNT_ID, lease_seconds=60.0)

    status = service.engine_status(refresh=True)

    refresh_info = status["refresh_info"]
    assert ACCOUNT_ID in refresh_info["skipped"]
    assert "别的进程" in refresh_info["skipped"][ACCOUNT_ID]
    assert refresh_info["refreshed"] == []
    assert refresh_info["errors"] == {}
