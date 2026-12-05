"""Unit tests for disabled-by-default controlled actions and approval guarantees."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from bridge.actions import ActionDeniedError, ControlledActionController
from bridge.policy import BridgeConfig


def test_actions_disabled_by_default_and_kill_switch(tmp_path: Path) -> None:
    db = tmp_path / "actions.db"
    default_ctrl = ControlledActionController(db, config=BridgeConfig())
    prev = default_ctrl.preview(
        action_name="bounded_text_preview",
        args={"text": "hello world", "label": "smoke"},
        actor_id="tim",
    )
    assert prev["side_effects"] is False

    with pytest.raises(ActionDeniedError, match="read-only mode"):
        default_ctrl.execute(
            approval_id=prev["approval_id"],
            token=prev["token"],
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
            token=prev["token"],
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

    # Altered arguments must fail with zero side effects
    with pytest.raises(ActionDeniedError, match="arguments do not match"):
        ctrl.execute(
            approval_id=p1["approval_id"],
            token=p1["token"],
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
            token=p1["token"],
            action_name="bounded_text_preview",
            args={"text": "approved text", "label": "one"},
            actor_id="mallory",
            idempotency_key="idem-actor-1",
        )
    assert ctrl.execution_count() == 0

    # Valid execution succeeds
    res = ctrl.execute(
        approval_id=p1["approval_id"],
        token=p1["token"],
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
            token=p1["token"],
            action_name="bounded_text_preview",
            args={"text": "approved text", "label": "one"},
            actor_id="tim",
            idempotency_key="idem-replay-new",
        )
    assert ctrl.execution_count() == 1

    # Restart + same idempotency_key returns cached result without duplicate side effect
    restarted = ControlledActionController(db, config=cfg, hmac_secret=secret, quota_per_hour=2)
    idem_res = restarted.execute(
        approval_id=p1["approval_id"],
        token=p1["token"],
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
    restarted.cancel(p_cancel["approval_id"], actor_id="tim")
    with pytest.raises(ActionDeniedError, match="cancelled"):
        restarted.execute(
            approval_id=p_cancel["approval_id"],
            token=p_cancel["token"],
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
    restarted.reject(p_rej["approval_id"], actor_id="tim")
    with pytest.raises(ActionDeniedError, match="rejected"):
        restarted.execute(
            approval_id=p_rej["approval_id"],
            token=p_rej["token"],
            action_name="bounded_text_preview",
            args={"text": "reject me", "label": "three"},
            actor_id="tim",
            idempotency_key="idem-reject-1",
        )

    # Expired approval denied
    p_exp = restarted.preview(
        action_name="bounded_text_preview",
        args={"text": "expire me", "label": "four"},
        actor_id="tim",
    )
    past = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE action_approvals SET expires_at = ? WHERE approval_id = ?",
            (past, p_exp["approval_id"]),
        )
        conn.commit()
    with pytest.raises(ActionDeniedError, match="expired"):
        restarted.execute(
            approval_id=p_exp["approval_id"],
            token=p_exp["token"],
            action_name="bounded_text_preview",
            args={"text": "expire me", "label": "four"},
            actor_id="tim",
            idempotency_key="idem-exp-1",
        )
    assert restarted.execution_count() == 1
