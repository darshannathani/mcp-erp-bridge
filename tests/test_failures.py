"""What goes wrong around a save."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from conftest import (
    ALREADY_APPROVED,
    APPROVED,
    BRIDGE_URL,
    ERP_URL,
    TOO_LATE,
    answers,
    history_rows,
    psql,
    stored_state,
    wait_until,
)


def start_and_wait(services, name: str, url: str) -> None:
    services("start", name)
    wait_until(lambda: answers(url), 90, f"{name} to answer")


def approve_and_wait_for_the_write(approver, line, change_id: str) -> None:
    approver.approve(change_id)
    wait_until(
        lambda: history_rows(line.order, change_id),
        30,
        "the ERP to write the change",
        interval=0.2,
    )
    # The reply is lost, so the bridge is still waiting for it.
    assert stored_state(change_id) == "saving"


def test_erp_stopped_when_saving(agent, approver, services, fresh_line, propose):
    change_id = propose(fresh_line)
    services("stop", "erp")

    approver.approve(change_id)

    detail = agent.wait_for(change_id, "failed", timeout=90)["detail"]
    assert detail == (
        "The ERP gave no usable answer, so the change was not sent. "
        "Nothing was written to the ERP."
    )
    start_and_wait(services, "erp", f"{ERP_URL}/po.wsdl")
    assert history_rows(fresh_line.order, change_id) == []


@pytest.mark.slow
def test_bridge_killed_during_a_save(
    agent, approver, faults, services, fresh_line, propose
):
    change_id = propose(fresh_line)
    faults.lose_replies()
    approve_and_wait_for_the_write(approver, fresh_line, change_id)

    services("kill", "bridge")
    assert stored_state(change_id) == "saving"  # nothing could tidy up
    faults.reset()
    start_and_wait(services, "bridge", f"{BRIDGE_URL}/health")

    # Until the ERP drops the dead process's session, the order stays locked.
    wait_until(lambda: agent.status(change_id)["state"] == "checking", 30, "recovery")
    agent.wait_for(change_id, "saved", timeout=450)
    assert len(history_rows(fresh_line.order, change_id)) == 1


def test_bridge_stopped_during_a_save(
    agent, approver, faults, services, fresh_line, propose
):
    change_id = propose(fresh_line)
    faults.lose_replies()
    approve_and_wait_for_the_write(approver, fresh_line, change_id)

    services("stop", "bridge")
    # The attempt ran to its end before the process did.
    assert stored_state(change_id) == "checking"
    faults.reset()
    start_and_wait(services, "bridge", f"{BRIDGE_URL}/health")

    agent.wait_for(change_id, "saved")
    assert len(history_rows(fresh_line.order, change_id)) == 1


def test_requests_that_never_reach_the_erp(agent, approver, faults, fresh_line, propose):
    change_id = propose(fresh_line)
    faults.lose_requests()

    approver.approve(change_id)

    detail = agent.wait_for(change_id, "needs_attention", timeout=120)["detail"]
    assert "Nothing was written to the ERP." in detail
    assert history_rows(fresh_line.order, change_id) == []


def test_approval_after_expiry(agent, approver, fresh_line, propose):
    # The person has the page open since before the change expired.
    change_id = propose(fresh_line)
    assert change_id in approver.page()
    psql(f"UPDATE changes SET expires_at = now() - interval '1 second' WHERE id = '{change_id}'")

    assert approver.decide(change_id) == TOO_LATE

    assert agent.status(change_id)["state"] == "expired"
    assert change_id not in approver.page().split("<h2>Recent</h2>")[0]
    assert history_rows(fresh_line.order, change_id) == []


def test_two_approvals_at_once(agent, make_approver, fresh_line, propose):
    change_id = propose(fresh_line)
    approvers = [make_approver(), make_approver()]
    together = Barrier(len(approvers))

    def approve(approver):
        together.wait(timeout=10)
        return approver.decide(change_id)

    with ThreadPoolExecutor(len(approvers)) as pool:
        results = list(pool.map(approve, approvers))

    assert sorted(results) == [APPROVED, ALREADY_APPROVED]
    agent.wait_for(change_id, "saved")
    assert len(history_rows(fresh_line.order, change_id)) == 1
