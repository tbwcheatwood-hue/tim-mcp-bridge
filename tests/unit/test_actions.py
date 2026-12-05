"""Unit tests for disabled-by-default controlled actions and approval guarantees."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from bridge.actions import ActionDeniedError, ControlledActionController
from bridge.policy import BridgeConfig, PolicyViolationError


def test_actions_disabled_by_default_and_kill_switch(tmp_path: Path) -> None:
    db = tmp_path / "actions.db"
    default_ctrl = ControlledActionController(db, config=BridgeConfig())
    prev = default_ctrl.preview(
        action_name="bounded_text_preview",
        args={"text": "hello world", "label": "smoke"},
        actor_id="tim",
    )
    assert prev["side_effects"] is False
    assert prev["status"] == "pending"
    assert "token" not in prev
    approved = default_ctrl.approve(prev["approval_id"], approved_by="operator-tim")

    with pytest.raises(ActionDeniedError, match="read-only mode"):
        default_ctrl.execute(
            approval_id=prev["approval_id"],
            token=approved["token"],
            action_name="bounded_text_preview",
            args={"text": "hello world", "label": "smoke"},
            actor_id="tim",
            idempotency_key="idem-default-1",
        )
    assert default_ctrl.execution_count() == 0

    kill_ctrl = ControlledActionController(
        db,
        config=BridgeConfig(read_only_mode=False, actions_enabled=True, kill_switch=True),
    )
    with pytest.raises(ActionDeniedError, match="Kill switch"):
        kill_ctrl.execute(
            approval_id=prev["approval_id"],
            token=approved["token"],
            action_name="bounded_text_preview",
            args={"text": "hello world", "label": "smoke"},
            actor_id="tim",
            idempotency_key="idem-kill-1",
        )
    assert kill_ctrl.execution_count() == 0


def test_approval_denies_altered_replayed_expired_cancelled_and_rejected(
    tmp_path: Path,
) -> None:
    db = tmp_path / "actions.db"
    cfg = BridgeConfig(read_only_mode=False, actions_enabled=True, kill_switch=False)
    secret = b"0123456789abcdef0123456789abcdef"
    ctrl = ControlledActionController(db, config=cfg, hmac_secret=secret, quota_per_hour=2)

    p1 = ctrl.preview(
        action_name="bounded_text_preview",
        args={"text": "approved text", "label": "one"},
        actor_id="tim",
    )
    a1 = ctrl.approve(p1["approval_id"], approved_by="operator-tim")

    # Altered arguments must fail with zero side effects
    with pytest.raises(ActionDeniedError, match="arguments do not match"):
        ctrl.execute(
            approval_id=p1["approval_id"],
            token=a1["token"],
            action_name="bounded_text_preview",
            args={"text": "tampered text", "label": "one"},
            actor_id="tim",
            idempotency_key="idem-tamper-1",
        )
    assert ctrl.execution_count() == 0

    # Actor mismatch must fail
    with pytest.raises(ActionDeniedError, match="actor mismatch"):
        ctrl.execute(
            approval_id=p1["approval_id"],
            token=a1["token"],
            action_name="bounded_text_preview",
            args={"text": "approved text", "label": "one"},
            actor_id="mallory",
            idempotency_key="idem-actor-1",
        )
    assert ctrl.execution_count() == 0

    # Valid execution succeeds
    res = ctrl.execute(
        approval_id=p1["approval_id"],
        token=a1["token"],
        action_name="bounded_text_preview",
        args={"text": "approved text", "label": "one"},
        actor_id="tim",
        idempotency_key="idem-ok-1",
    )
    assert res["executed"] is True
    assert res["idempotent_replay"] is False
    assert ctrl.execution_count() == 1

    # Replay of same approval_id with new idempotency_key is denied
    with pytest.raises(ActionDeniedError, match="consumed"):
        ctrl.execute(
            approval_id=p1["approval_id"],
            token=a1["token"],
            action_name="bounded_text_preview",
            args={"text": "approved text", "label": "one"},
            actor_id="tim",
            idempotency_key="idem-replay-new",
        )
    assert ctrl.execution_count() == 1

    # Restart + same idempotency_key + valid matching auth returns cached result
    restarted = ControlledActionController(db, config=cfg, hmac_secret=secret, quota_per_hour=2)
    idem_res = restarted.execute(
        approval_id=p1["approval_id"],
        token=a1["token"],
        action_name="bounded_text_preview",
        args={"text": "approved text", "label": "one"},
        actor_id="tim",
        idempotency_key="idem-ok-1",
    )
    assert idem_res["idempotent_replay"] is True
    assert restarted.execution_count() == 1

    # Cancelled approval denied
    p_cancel = restarted.preview(
        action_name="bounded_text_preview",
        args={"text": "cancel me", "label": "two"},
        actor_id="tim",
    )
    a_cancel = restarted.approve(p_cancel["approval_id"], approved_by="operator-tim")
    restarted.cancel(p_cancel["approval_id"], actor_id="tim")
    with pytest.raises(ActionDeniedError, match="cancelled"):
        restarted.execute(
            approval_id=p_cancel["approval_id"],
            token=a_cancel["token"],
            action_name="bounded_text_preview",
            args={"text": "cancel me", "label": "two"},
            actor_id="tim",
            idempotency_key="idem-cancel-1",
        )

    # Rejected approval denied
    p_rej = restarted.preview(
        action_name="bounded_text_preview",
        args={"text": "reject me", "label": "three"},
        actor_id="tim",
    )
    a_rej = restarted.approve(p_rej["approval_id"], approved_by="operator-tim")
    restarted.reject(p_rej["approval_id"], actor_id="operator-tim")
    with pytest.raises(ActionDeniedError, match="rejected"):
        restarted.execute(
            approval_id=p_rej["approval_id"],
            token=a_rej["token"],
            action_name="bounded_text_preview",
            args={"text": "reject me", "label": "three"},
            actor_id="tim",
            idempotency_key="idem-reject-1",
        )

    # Expired approval denied (advance clock past ttl_seconds without corrupting signature)
    p_exp = restarted.preview(
        action_name="bounded_text_preview",
        args={"text": "expire me", "label": "four"},
        actor_id="tim",
        ttl_seconds=5,
    )
    a_exp = restarted.approve(p_exp["approval_id"], approved_by="operator-tim")
    future_dt = datetime.now(UTC) + timedelta(seconds=30)
    with patch("bridge.actions.datetime") as mock_dt:
        mock_dt.now.return_value = future_dt
        mock_dt.fromisoformat.side_effect = datetime.fromisoformat
        with pytest.raises(ActionDeniedError, match="expired"):
            restarted.execute(
                approval_id=p_exp["approval_id"],
                token=a_exp["token"],
                action_name="bounded_text_preview",
                args={"text": "expire me", "label": "four"},
                actor_id="tim",
                idempotency_key="idem-exp-1",
            )
    assert restarted.execution_count() == 1


def test_idempotent_replay_rejects_mismatched_actor_token_or_args(tmp_path: Path) -> None:
    """Regression test for AUD-F01: idempotency key never bypasses auth or arg binding."""
    db = tmp_path / "actions.db"
    cfg = BridgeConfig(read_only_mode=False, actions_enabled=True, kill_switch=False)
    ctrl = ControlledActionController(db, config=cfg, hmac_secret=b"s" * 32)
    p1 = ctrl.preview(
        action_name="bounded_text_preview",
        args={"text": "legit", "label": "ok"},
        actor_id="tim",
    )
    a1 = ctrl.approve(p1["approval_id"], approved_by="operator-tim")
    ctrl.execute(
        approval_id=p1["approval_id"],
        token=a1["token"],
        action_name="bounded_text_preview",
        args={"text": "legit", "label": "ok"},
        actor_id="tim",
        idempotency_key="shared-idem-1",
    )

    with pytest.raises(ActionDeniedError):
        ctrl.execute(
            approval_id="apr_bogus",
            token="forged",  # noqa: S106
            action_name="bounded_text_preview",
            args={"text": "legit", "label": "ok"},
            actor_id="mallory",
            idempotency_key="shared-idem-1",
        )

    with pytest.raises(ActionDeniedError, match="Invalid approval signature"):
        ctrl.execute(
            approval_id=p1["approval_id"],
            token="forged",  # noqa: S106
            action_name="bounded_text_preview",
            args={"text": "legit", "label": "ok"},
            actor_id="tim",
            idempotency_key="shared-idem-1",
        )

    with pytest.raises(ActionDeniedError, match="arguments do not match"):
        ctrl.execute(
            approval_id=p1["approval_id"],
            token=a1["token"],
            action_name="bounded_text_preview",
            args={"text": "tampered", "label": "ok"},
            actor_id="tim",
            idempotency_key="shared-idem-1",
        )

    p2 = ctrl.preview(
        action_name="bounded_text_preview",
        args={"text": "legit", "label": "ok"},
        actor_id="tim",
    )
    a2 = ctrl.approve(p2["approval_id"], approved_by="operator-tim")
    with pytest.raises(ActionDeniedError, match="Idempotency key mismatch"):
        ctrl.execute(
            approval_id=p2["approval_id"],
            token=a2["token"],
            action_name="bounded_text_preview",
            args={"text": "legit", "label": "ok"},
            actor_id="tim",
            idempotency_key="shared-idem-1",
        )


def test_preview_cannot_execute_without_separate_approval_and_reject_requires_actor(
    tmp_path: Path,
) -> None:
    """Regression test for AUD-F02: preview returns no token and reject requires actor_id."""
    db = tmp_path / "actions.db"
    cfg = BridgeConfig(read_only_mode=False, actions_enabled=True, kill_switch=False)
    ctrl = ControlledActionController(db, config=cfg, hmac_secret=b"k" * 32)
    prev = ctrl.preview(
        action_name="bounded_text_preview",
        args={"text": "pending check", "label": "wait"},
        actor_id="agent",
    )
    assert "token" not in prev
    assert prev["requires_human_approval"] is True

    with pytest.raises(ActionDeniedError, match="Invalid approval signature"):
        ctrl.execute(
            approval_id=prev["approval_id"],
            token="",
            action_name="bounded_text_preview",
            args={"text": "pending check", "label": "wait"},
            actor_id="agent",
            idempotency_key="idem-unapproved-1",
        )

    with pytest.raises(PolicyViolationError, match="actor_id is required"):
        ctrl.reject(prev["approval_id"], actor_id="   ")
    with pytest.raises(PolicyViolationError, match="actor_id is required"):
        ctrl.cancel(prev["approval_id"], actor_id="")
