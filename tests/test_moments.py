"""The three demo moments."""

import uuid
from datetime import date, timedelta

from conftest import history_rows


def test_a_normal_change_is_saved_once(agent, approver, fresh_line, propose):
    change_id = propose(fresh_line)

    approver.approve(change_id)

    assert agent.wait_for(change_id, "saved")["detail"] is None
    assert len(history_rows(fresh_line.order, change_id)) == 1


def test_a_lost_reply_does_not_write_twice(agent, approver, faults, fresh_line, propose):
    change_id = propose(fresh_line)
    faults.lose_replies()

    approver.approve(change_id)

    # The detail shows that the bridge did miss the reply and found the change in the history.
    status = agent.wait_for(change_id, "saved")
    assert "had no record of the ERP's confirmation" in status["detail"]
    assert len(history_rows(fresh_line.order, change_id)) == 1


def test_another_users_edit_wins_over_an_older_preview(
    agent, approver, erp_as_mueller, fresh_line, propose
):
    change_id = propose(fresh_line)
    # Neither the date before nor the one proposed.
    muellers_date = f"{date.fromisoformat(fresh_line.new_date) + timedelta(days=1):%Y%m%d}"
    erp_as_mueller.change(
        fresh_line.order, fresh_line.line, f"mueller-{uuid.uuid4().hex[:20]}", EINDT=muellers_date
    )

    approver.approve(change_id)

    assert "changed after the preview" in agent.wait_for(change_id, "conflict")["detail"]
    assert history_rows(fresh_line.order, change_id) == []
    assert erp_as_mueller.read(fresh_line.order)[1][fresh_line.line]["EINDT"] == muellers_date
