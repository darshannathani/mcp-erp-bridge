import html
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import (
    PASSWORD,
    USER,
    Clock,
    client_for,
    csrf_in,
    decide,
    log_in,
    lossy,
    propose,
    query,
    settings_env,
    state_of,
)

from approval.config import Settings

GONE = "This change was already decided or has expired. Nothing was done."
CSP = "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
CLOSED_STORE = "postgresql://approval_app:test-approval@127.0.0.1:1/bridge"


@pytest.fixture
def client(db):
    with client_for(db["approval_app"]) as client:
        yield client


@pytest.fixture
def user(client):
    assert log_in(client).status_code == 303
    return client


def text_of(page):
    """The page as a reader gets it: tags out, entities resolved, one space between words."""
    page = re.sub(r"</?bdi>", "", page)  # inline: no space is seen there
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", page)).split())


# Without a login


def test_the_list_needs_a_login(client, db):
    propose(db)
    response = client.get("/")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert "4500004711" not in response.text


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_a_decision_without_a_login_changes_nothing(client, db, decision):
    change = propose(db)
    response = decide(client, change, decision, csrf="guess")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert state_of(db, change) == "pending"


def test_login_page_has_a_form_and_does_not_refresh(client):
    page = client.get("/login").text
    for part in ('name="username"', 'name="password"', 'name="csrf"'):
        assert part in page
    assert 'http-equiv="refresh"' not in page


@pytest.mark.parametrize("username, password", [(USER, "wrong"), ("someone", PASSWORD), ("", "")])
def test_wrong_credentials_do_not_log_in(client, username, password):
    response = log_in(client, username, password)
    assert response.status_code == 401
    assert "Wrong user name or password." in response.text
    assert client.get("/").status_code == 303


@pytest.mark.parametrize("token", [None, "", "wrong", "å"])
def test_login_needs_its_token(client, token):
    client.get("/login")
    data = {"username": USER, "password": PASSWORD}
    if token is not None:
        data["csrf"] = token
    assert client.post("/login", data=data).status_code == 403
    assert client.get("/").status_code == 303


def test_login_token_without_its_cookie_is_refused(client):
    token = csrf_in(client.get("/login").text)
    client.cookies.clear()
    data = {"username": USER, "password": PASSWORD, "csrf": token}
    assert client.post("/login", data=data).status_code == 403


def test_the_session_cookie_is_new_at_login_and_protected(client):
    first = log_in(client)
    cookies = first.headers.get_list("set-cookie")
    cookie = next(c for c in cookies if c.startswith("approval_session="))
    lower = cookie.lower()
    assert "httponly" in lower and "samesite=strict" in lower and "secure" not in lower
    token = csrf_in(client.get("/").text)
    session = client.cookies["approval_session"]
    log_in(client)
    assert client.cookies["approval_session"] != session
    assert csrf_in(client.get("/").text) != token


def test_the_cookie_can_be_marked_secure(db):
    with client_for(db["approval_app"], APPROVAL_COOKIE_SECURE="true") as client:
        client.base_url = "https://127.0.0.1"
        cookies = log_in(client).headers.get_list("set-cookie")
    assert cookies and all("secure" in cookie.lower() for cookie in cookies)


def test_a_forged_session_cookie_is_worthless(client):
    client.cookies.set("approval_session", "eyJzaWQiOiJ4In0=.abc.def")
    assert client.get("/").status_code == 303


def test_a_session_ends_after_eight_hours(db):
    clock = Clock()
    with client_for(db["approval_app"], clock) as client:
        log_in(client)
        clock.now += 8 * 3600 - 1
        assert client.get("/").status_code == 200
        clock.now += 1
        assert client.get("/").headers["location"] == "/login"


def test_logout_ends_the_session_even_for_a_copy_of_the_cookie(user, db):
    change = propose(db)
    token = csrf_in(user.get("/").text)
    copy = user.cookies["approval_session"]
    response = user.post("/logout", data={"csrf": token})
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert user.get("/").status_code == 303
    user.cookies.set("approval_session", copy)
    assert decide(user, change, csrf=token).headers["location"] == "/login"
    assert state_of(db, change) == "pending"


@pytest.mark.parametrize("token", ["", "wrong"])
def test_logout_needs_the_token(user, token):
    assert user.post("/logout", data={"csrf": token}).status_code == 403
    assert user.get("/").status_code == 200


def test_logout_is_not_a_link(user):
    assert user.get("/logout").status_code == 405
    assert user.get("/").status_code == 200


# Blocking after wrong passwords


def test_five_wrong_passwords_block_login_for_a_minute(db):
    clock = Clock()
    with client_for(db["approval_app"], clock) as client:
        for _ in range(4):
            assert log_in(client, password="wrong").status_code == 401
        assert log_in(client, password="wrong").status_code == 429
        response = log_in(client)
        assert response.status_code == 429
        assert "blocked for 1 minute" in response.text
        clock.now += 59
        assert log_in(client).status_code == 429
        assert client.get("/").status_code == 303
        clock.now += 1
        # A full five tries again.
        assert log_in(client, password="wrong").status_code == 401
        assert log_in(client).status_code == 303


def test_a_right_password_starts_the_count_again(client):
    for _ in range(2):
        for _ in range(4):
            assert log_in(client, password="wrong").status_code == 401
        assert log_in(client).status_code == 303


def test_a_post_without_the_token_does_not_count(client):
    for _ in range(6):
        client.post("/login", data={"username": USER, "password": "wrong"})
    assert log_in(client).status_code == 303


# The list


def test_the_page_shows_what_will_be_written(user, db):
    change = propose(db, minutes=24)
    page = user.get("/").text
    shown = text_of(page)
    for part in (
        "Pending changes (1)",
        "Order 4500004711, line 10",
        "expires in 24 min",
        "M8 steel bolts, supplier Nordwind Metall",
        "Now After",
        "Delivery date 2027-01-08 2027-01-15",
        "Asked by: demo-agent",
        "Reason, written by the agent: Supplier confirmed a one-week delay",
    ):
        assert part in shown
    assert f'action="/changes/{change}/decision"' in page
    # Each button is described by the sentence that says what it decides.
    summary = f'id="change-{change}"'
    assert summary in page
    assert page.count(f'aria-describedby="change-{change}"') == 2
    assert (
        "Order 4500004711, line 10: delivery date from 2027-01-08 to 2027-01-15." in shown
    )
    assert 'value="approve"' in page and 'value="reject"' in page


REFRESH = '<meta http-equiv="refresh" content="5">'
CHECK_LINK = '<a href="/">Check for new changes</a>'


def test_nothing_moves_by_itself_while_a_change_is_pending(user, db):
    propose(db)
    page = user.get("/").text
    assert 'http-equiv="refresh"' not in page
    assert CHECK_LINK in page
    # So that the minutes left are not taken for live values.
    assert re.search(r"Loaded at \d\d:\d\d:\d\d UTC", text_of(page))


@pytest.mark.parametrize("left", ["nothing", "decided", "expired"])
def test_the_list_refreshes_itself_while_nothing_is_pending(user, db, left):
    if left != "nothing":
        change = propose(db, minutes=-1 if left == "expired" else 30)
        query(db["approval_app"], "SELECT decide_change(%s, 'rejected', 'x')", change)
    page = user.get("/").text
    assert REFRESH in page
    assert CHECK_LINK not in page and "Loaded at" not in page


def test_a_quantity_has_its_unit(user, db):
    propose(db, kind="quantity", before="100", after="120")
    assert "Quantity 100 PC 120 PC" in text_of(user.get("/").text)


def test_oldest_first_so_that_new_changes_do_not_move_the_buttons(user, db):
    propose(db, line=20)
    propose(db, line=10)
    page = text_of(user.get("/").text)
    assert page.index("line 20") < page.index("line 10")


def test_text_from_others_is_only_text(user, db):
    propose(
        db,
        reason="<script>alert(1)</script>",
        supplier_name="Müller & Söhne <Nord>",
        description='"><img src=x onerror=alert(1)>',
        agent="<b>agent</b>",
    )
    page = user.get("/").text
    assert "<script" not in page and "<img" not in page and "<b>" not in page
    shown = text_of(page)
    for part in ("<script>alert(1)</script>", "Müller & Söhne <Nord>", "<b>agent</b>"):
        assert part in shown


def test_hidden_and_reordering_characters_are_made_visible(user, db):
    propose(
        db,
        reason="safe\u202egnp.exe\u2069 zero\u200bwidth\ufeff two\nlines \u3164",
        supplier_name="Nord\u2066wind",
    )
    page = user.get("/").text
    for character in "\u202e\u2069\u200b\ufeff\u2066\u3164":
        assert character not in page
    shown = text_of(page)
    assert "safe[U+202E]gnp.exe[U+2069] zero[U+200B]width[U+FEFF] two lines [U+3164]" in shown
    assert "Nord[U+2066]wind" in shown


def test_recent_changes_have_a_plain_status(user, db):
    words = {
        "approved": "Approved, waiting to be saved",
        "saving": "Saving to the ERP",
        "checking": "Checking whether it was saved",
        "saved": "Saved",
        "rejected": "Rejected",
        "expired": "Expired",
        "conflict": "Conflict",
        "failed": "Failed",
        "needs_attention": "Needs attention",
    }
    paths = {
        "saving": ["saving"],
        "checking": ["saving", "checking"],
        "saved": ["saving", "saved"],
        "conflict": ["saving", "conflict"],
        "failed": ["saving", "failed"],
        "needs_attention": ["saving", "checking", "needs_attention"],
    }
    for line, state in enumerate(words, start=1):
        change = propose(db, line=line)
        if state == "expired":
            query(db["bridge_app"], "UPDATE changes SET state = 'expired' WHERE id = %s", change)
            continue
        decision = "rejected" if state == "rejected" else "approved"
        query(db["approval_app"], "SELECT decide_change(%s, %s, 'x')", change, decision)
        for step in paths.get(state, []):
            query(db["bridge_app"], "UPDATE changes SET state = %s WHERE id = %s", step, change)
        query(
            db["bridge_app"],
            "UPDATE changes SET detail = %s WHERE id = %s AND state IN ('saving', 'checking')",
            f"<detail of {state}>",
            change,
        )
    page = user.get("/").text
    rows = re.findall(r'<li class="([^"]*)">(.*?)</li>', page, re.DOTALL)
    by_line = {
        int(re.search(r"line (\d+)", text_of(row))[1]): (css, text_of(row)) for css, row in rows
    }
    for line, (state, word) in enumerate(words.items(), start=1):
        css, row = by_line[line]
        assert word in row and "2027-01-08 → 2027-01-15" in row
        assert ("attention" in css) == (state == "needs_attention")
    assert "<detail of checking>" in by_line[3][1]
    assert "Pending changes (0)" in text_of(page)


def test_an_expired_change_the_worker_has_not_swept_is_not_offered(user, db):
    propose(db, minutes=-1)
    page = user.get("/").text
    assert "Pending changes (0)" in text_of(page)
    assert "/decision" not in page and "Expired" in page


def test_recent_holds_the_twenty_latest(user, db):
    for line in range(1, 23):
        change = propose(db, line=line)
        query(db["approval_app"], "SELECT decide_change(%s, 'rejected', 'x')", change)
    rows = [text_of(row) for row in re.findall(r"<li[^>]*>(.*?)</li>", user.get("/").text, re.S)]
    assert [int(re.search(r"line (\d+)", row)[1]) for row in rows] == list(range(22, 2, -1))


# Deciding


@pytest.mark.parametrize(
    "decision, state, message",
    [
        ("approve", "approved", "Approved. The change will now be saved to the ERP."),
        ("reject", "rejected", "Rejected. Nothing will be saved."),
    ],
)
def test_a_decision_is_recorded_and_its_result_shown(user, db, decision, state, message):
    change = propose(db)
    response = decide(user, change, decision)
    assert response.status_code == 303 and response.headers["location"] == "/result"
    row = query(db["bridge_app"], "SELECT state, decided_by FROM changes WHERE id = %s", change)
    assert row == [(state, USER)]
    assert message in user.get("/result").text
    assert message not in user.get("/").text


def test_a_link_can_not_make_up_a_message(user):
    made_up = "?result=approved&code=approved&message=Approved"
    assert "Approved" not in user.get(f"/{made_up}").text
    response = user.get(f"/result{made_up}")
    assert response.status_code == 303 and response.headers["location"] == "/"


def test_the_result_needs_a_login(user, db):
    change = propose(db)
    token = csrf_in(user.get("/").text)
    decide(user, change, csrf=token)
    user.post("/logout", data={"csrf": token})
    response = user.get("/result")
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert "4500004711" not in response.text
    # Nor does the next login inherit it.
    log_in(user)
    assert user.get("/result").headers["location"] == "/"


def assert_nothing_to_press(page):
    """No form, no refresh, and only the way back, which is first on the page."""
    assert "<form" not in page and "<button" not in page and "/decision" not in page
    assert 'http-equiv="refresh"' not in page
    assert re.findall(r"<a [^>]*>", page) == ['<a class="back" href="/">']
    assert page.index('class="back"') < page.index("<h1")


@pytest.mark.parametrize(
    "how, decision, message",
    [
        ("recorded", "approve", "Approved. The change will now be saved to the ERP."),
        ("recorded", "reject", "Rejected. Nothing will be saved."),
        ("repeated", "approve", "You already approved this change."),
        ("repeated", "reject", "You already rejected this change."),
        ("refused", "approve", GONE),
        ("expired", "reject", GONE),
    ],
)
def test_after_a_decision_comes_a_page_that_names_it(user, db, how, decision, message):
    change = propose(db, kind="quantity", before="100", after="120",
                     minutes=-1 if how == "expired" else 30)  # fmt: skip
    propose(db, line=20)  # still waiting: it must not be offered here
    token = csrf_in(user.get("/").text)
    if how == "repeated":
        decide(user, change, decision, csrf=token)
    if how == "refused":
        query(db["approval_app"], "SELECT decide_change(%s, 'approved', 'first')", change)
    assert decide(user, change, decision, csrf=token).headers["location"] == "/result"
    # The same after a reload: it can not vanish.
    for _ in range(2):
        page = user.get("/result").text
        shown = text_of(page)
        assert message in shown
        assert "Order 4500004711, line 10: quantity from 100 PC to 120 PC." in shown
        assert "line 20" not in shown
        assert_nothing_to_press(page)


def test_a_result_for_no_change_names_none(user):
    decide(user, "00000000-0000-0000-0000-000000000000")
    page = user.get("/result").text
    assert GONE in page and "Order" not in text_of(page).replace("Purchase order", "")
    assert_nothing_to_press(page)


def test_error_pages_after_a_decision_offer_nothing_to_press(user, db):
    change = propose(db)
    page = user.post(f"/changes/{change}/decision", data={"decision": "approve"}).text
    assert_nothing_to_press(page)


def test_the_way_back_can_not_be_hit_at_once(client):
    css = client.get("/static/style.css").text
    assert re.search(r"\.back \{[^}]*animation: arrive 0s 1s backwards", css)
    assert re.search(r"@keyframes arrive \{ from \{ visibility: hidden", css)


@pytest.mark.parametrize("token", [None, "", "wrong"])
def test_a_missing_or_wrong_token_changes_nothing(user, db, token):
    change = propose(db)
    data = {"decision": "approve"}
    if token is not None:
        data["csrf"] = token
    assert user.post(f"/changes/{change}/decision", data=data).status_code == 403
    assert state_of(db, change) == "pending"


@pytest.mark.parametrize("decision", ["approved", "rejected", "APPROVE", "", None])
def test_only_approve_or_reject_is_a_decision(user, db, decision):
    change = propose(db)
    data = {"csrf": csrf_in(user.get("/").text)}
    if decision is not None:
        data["decision"] = decision
    assert user.post(f"/changes/{change}/decision", data=data).status_code == 400
    assert state_of(db, change) == "pending"


def test_two_decisions_in_one_form_are_refused(user, db):
    change = propose(db)
    body = f"csrf={csrf_in(user.get('/').text)}&decision=approve&decision=reject"
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    response = user.post(f"/changes/{change}/decision", content=body, headers=headers)
    assert response.status_code == 400 and state_of(db, change) == "pending"


def test_a_huge_form_is_refused(client):
    assert client.post("/login", content=b"x" * 100_000).status_code == 413


def test_a_change_id_that_is_none(user):
    assert decide(user, "nonsense").status_code == 404


@pytest.mark.parametrize("how", ["expired", "approved", "rejected", "unknown"])
def test_deciding_what_can_not_be_decided(user, db, how):
    change = propose(db, minutes=-1 if how == "expired" else 30)
    if how in ("approved", "rejected"):
        query(db["approval_app"], "SELECT decide_change(%s, %s, 'first')", change, how)
    before = state_of(db, change)
    target = "00000000-0000-0000-0000-000000000000" if how == "unknown" else change
    assert decide(user, target).status_code == 303
    assert GONE in user.get("/result").text
    assert state_of(db, change) == before


# The states a change may go through after it was approved.
LATER = {
    "approved": [],
    "saving": ["saving"],
    "checking": ["saving", "checking"],
    "saved": ["saving", "saved"],
    "conflict": ["saving", "conflict"],
    "failed": ["saving", "failed"],
    "needs_attention": ["saving", "checking", "needs_attention"],
}


@pytest.mark.parametrize("state", LATER)
def test_approving_again_says_so(user, db, state):
    change = propose(db)
    token = csrf_in(user.get("/").text)
    decide(user, change, csrf=token)
    for step in LATER[state]:
        query(db["bridge_app"], "UPDATE changes SET state = %s WHERE id = %s", step, change)
    assert decide(user, change, csrf=token).status_code == 303
    page = user.get("/result").text
    assert "You already approved this change." in page
    assert "Nothing was done" not in page
    assert state_of(db, change) == state
    assert query(db["postgres"], "SELECT count(*) FROM audit_log") == [(1,)]


def test_rejecting_again_says_so(user, db):
    change = propose(db)
    token = csrf_in(user.get("/").text)
    decide(user, change, "reject", csrf=token)
    decide(user, change, "reject", csrf=token)
    page = user.get("/result").text
    assert "You already rejected this change." in page
    assert "Nothing was done" not in page


@pytest.mark.parametrize("first, second", [("approve", "reject"), ("reject", "approve")])
def test_the_opposite_decision_afterwards_does_nothing(user, db, first, second):
    change = propose(db)
    token = csrf_in(user.get("/").text)
    decide(user, change, first, csrf=token)
    before = state_of(db, change)
    decide(user, change, second, csrf=token)
    page = user.get("/result").text
    assert GONE in page and "You already" not in page
    assert state_of(db, change) == before


def test_a_repeat_that_can_not_be_looked_up_claims_nothing(db):
    change = propose(db)
    query(db["approval_app"], "SELECT decide_change(%s, 'approved', %s)", change, USER)
    with lossy(db["approval_app"], b"SELECT state, decided_by") as url:
        with client_for(url) as client:
            log_in(client)
            decide(client, change)
            page = client.get("/result").text
    assert "may or may not have been recorded" in page
    assert "Nothing was done" not in page


def test_two_approvals_at_once(db):
    change = propose(db)
    barrier = threading.Barrier(2)
    with client_for(db["approval_app"]) as first, client_for(db["approval_app"]) as second:
        clients = [first, second]
        for client in clients:
            log_in(client)
        tokens = [csrf_in(client.get("/").text) for client in clients]

        def approve(client, token):
            barrier.wait()
            assert decide(client, change, csrf=token).status_code == 303
            return client.get("/result").text

        with ThreadPoolExecutor(2) as threads:
            pages = list(threads.map(approve, clients, tokens))
    assert sorted("You already approved this change." in page for page in pages) == [False, True]
    assert not any(GONE in page for page in pages)
    assert sorted("Approved. The change" in page for page in pages) == [False, True]
    assert query(db["postgres"], "SELECT count(*) FROM audit_log") == [(1,)]


# A store that fails


def assert_unavailable(response):
    assert response.status_code == 503
    assert "The store is unavailable" in response.text
    assert 'http-equiv="refresh"' not in response.text
    assert "Traceback" not in response.text and "test-approval" not in response.text


def test_without_the_store(db):
    with client_for(CLOSED_STORE) as client:
        log_in(client)
        assert_unavailable(client.get("/"))
        health = client.get("/health")
    assert health.status_code == 503 and health.json() == {"status": "unavailable"}


def test_a_decision_the_store_never_got(db):
    change = propose(db)
    with client_for(db["approval_app"]) as client:
        log_in(client)
        token = csrf_in(client.get("/").text)
        client.app.store._url = CLOSED_STORE
        response = decide(client, change, csrf=token)
    assert_unavailable(response)
    assert "recorded nothing" in response.text
    assert state_of(db, change) == "pending"


@pytest.mark.parametrize("hang", [False, True])
def test_a_decision_whose_answer_is_lost(db, hang):
    change = propose(db)
    with lossy(db["approval_app"], b"SELECT decide_change", hang) as url:
        with client_for(url) as client:
            client.app.store.timeout = 2
            log_in(client)
            started = time.monotonic()
            response = decide(client, change)
            assert time.monotonic() - started < 6
            assert response.status_code == 303
            page = client.get("/result").text
    assert "Order 4500004711, line 10" in text_of(page)
    assert_nothing_to_press(page)
    assert "may or may not have been recorded" in page
    assert "Nothing was done" not in page and "recorded nothing" not in page
    assert state_of(db, change) == "approved"


def test_a_lost_answer_is_told_even_if_the_store_is_gone(db):
    change = propose(db)
    with lossy(db["approval_app"], b"SELECT decide_change") as url:
        with client_for(url) as client:
            log_in(client)
            decide(client, change)
            client.app.store._url = CLOSED_STORE
            response = client.get("/result")
    assert response.status_code == 200
    assert "may or may not have been recorded" in response.text
    assert "Order 4500004711, line 10" in text_of(response.text)


def test_an_unexpected_error_gives_a_plain_page_with_the_headers(db, monkeypatch):
    with client_for(db["approval_app"]) as client:
        log_in(client)

        def crash():
            raise RuntimeError("password=hunter2")

        monkeypatch.setattr(client.app.store, "lists", crash)
        client._transport.raise_server_exceptions = False
        response = client.get("/")
    assert response.status_code == 500 and "hunter2" not in response.text
    assert response.headers["content-security-policy"] == CSP


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200 and response.json() == {"status": "ok"}


# Every response


@pytest.mark.parametrize(
    "path, status",
    [("/login", 200), ("/", 303), ("/health", 200), ("/static/style.css", 200), ("/no", 404),
     ("/static/no", 404), ("/docs", 404), ("/openapi.json", 404)],
)
def test_secure_headers(client, path, status):
    response = client.get(path)
    assert response.status_code == status
    assert response.headers["content-security-policy"] == CSP
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    if not path.startswith("/static"):
        assert response.headers["cache-control"] == "no-store"


def test_only_the_list_refreshes(client):
    assert 'http-equiv="refresh"' not in client.get("/no").text


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1.evil.example", "approval"])
def test_other_host_names_are_refused(user, db, host):
    change = propose(db)
    token = csrf_in(user.get("/").text)
    response = user.post(
        f"/changes/{change}/decision",
        data={"decision": "approve", "csrf": token},
        headers={"Host": host},
    )
    assert response.status_code == 400
    assert response.headers["content-security-policy"] == CSP
    assert state_of(db, change) == "pending"


@pytest.mark.parametrize("host", ["localhost:8090", "127.0.0.1:8090"])
def test_local_host_names_are_allowed(client, host):
    assert client.get("/login", headers={"Host": host}).status_code == 200


def test_more_host_names_can_be_allowed(db):
    hosts = "127.0.0.1,localhost,approval"
    with client_for(db["approval_app"], APPROVAL_ALLOWED_HOSTS=hosts) as client:
        assert client.get("/login", headers={"Host": "approval:8080"}).status_code == 200


# Settings


@pytest.mark.parametrize(
    "name", ["APPROVAL_USER", "APPROVAL_PASSWORD", "APPROVAL_SESSION_SECRET", "DATABASE_URL"]
)
@pytest.mark.parametrize("value", [None, "", "  "])
def test_a_missing_setting_stops_the_start(name, value):
    env = settings_env(CLOSED_STORE)
    del env[name]
    if value is not None:
        env[name] = value
    with pytest.raises(ValueError, match=f"^{name} must be set$"):
        Settings.from_env(env)


def test_a_wrong_secure_setting_stops_the_start_without_quoting_it():
    env = settings_env(CLOSED_STORE, APPROVAL_COOKIE_SECURE="perhaps")
    with pytest.raises(ValueError) as error:
        Settings.from_env(env)
    assert "APPROVAL_COOKIE_SECURE" in str(error.value) and "perhaps" not in str(error.value)


def test_settings_do_not_show_secrets():
    shown = repr(Settings.from_env(settings_env(CLOSED_STORE)))
    for secret in (PASSWORD, "test-only-session-secret", "test-approval"):
        assert secret not in shown
