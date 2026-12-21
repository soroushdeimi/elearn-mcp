import json

import pytest

from elearn_mcp import arvan, sso, watch

NOW = 1_700_000_000


def deadline(event_id, course="C1", name="hw", due=NOW + 3600, cmid=1):
    return {
        "event_id": event_id,
        "name": name,
        "module": "assign",
        "course_id": 10,
        "course": course,
        "cmid": cmid,
        "url": f"https://elearn.ut.ac.ir/mod/assign/view.php?id={cmid}",
        "due": due,
        "overdue": False,
    }


def grade(course="C1", grade="10.00"):
    return {
        "course": course,
        "course_url": "https://elearn.ut.ac.ir/course/view.php?id=10",
        "grade": grade,
    }


def notification(nid, subject="s", text="t"):
    return {
        "id": nid,
        "subject": subject,
        "text": text,
        "url": "https://elearn.ut.ac.ir/",
        "time": NOW,
        "read": 0,
        "type": "x",
    }


def course(name="C1", items=None):
    return {"name": name, "items": dict(items or {})}


def snap(deadlines=(), grades=(), notifications=(), courses=None, sent=None):
    return {
        "deadlines": list(deadlines),
        "grades": list(grades),
        "notifications": list(notifications),
        "courses": courses or {},
        "sent": list(sent or []),
    }


def kinds(events):
    return [e["kind"] for e in events]


def test_new_assignment_fires_for_new_event_id():
    old = snap(deadlines=[deadline(1, due=NOW + 200000)])
    new = snap(deadlines=[deadline(1, due=NOW + 200000), deadline(2, name="hw2", due=NOW + 200000)])
    events = watch.diff(old, new, NOW)
    assert kinds(events) == ["new_assignment"]
    assert events[0]["text"] == "C1: hw2"
    assert events[0]["url"].endswith("id=1")


def test_due_soon_fires_once():
    old = snap(deadlines=[deadline(1, due=NOW + 3600)])
    new = snap(deadlines=[deadline(1, due=NOW + 3600)])
    events = watch.diff(old, new, NOW)
    assert kinds(events) == ["due_soon"]
    # second diff with the key recorded in sent: no repeat
    new2 = snap(deadlines=[deadline(1, due=NOW + 3600)], sent=["due:1"])
    assert watch.diff(new2, new2, NOW) == []


def test_due_soon_window_edges():
    # due in the past: not due_soon
    assert kinds(watch.diff(snap(), snap(deadlines=[deadline(1, due=NOW - 10)]), NOW)) == []
    # due exactly at the window edge: fires
    edge = snap(deadlines=[deadline(1, due=NOW + 86400)])
    assert kinds(watch.diff(snap(), edge, NOW)) == ["due_soon"]
    # just past the window: does not fire
    past = snap(deadlines=[deadline(1, due=NOW + 86401)])
    assert kinds(watch.diff(snap(), past, NOW)) == []


def test_new_grade_fires_on_change_and_none_to_value():
    old = snap(grades=[grade(grade="10.00"), grade(course="C2", grade=None)])
    new = snap(grades=[grade(grade="10.00"), grade(course="C2", grade="15.50")])
    events = watch.diff(old, new, NOW)
    assert kinds(events) == ["new_grade"]
    assert events[0]["text"] == "C2: 15.50"
    # unchanged grade: no event
    assert watch.diff(new, new, NOW) == []


def test_new_notification_fires_for_new_id():
    old = snap(notifications=[notification(1)])
    new = snap(notifications=[notification(1), notification(2, subject="new")])
    events = watch.diff(old, new, NOW)
    assert kinds(events) == ["new_notification"]
    assert events[0]["text"] == "new: t"


def test_new_material_fires_for_new_cmid_in_existing_course():
    old = snap(courses={10: course(items={"1": "a", "2": "b"})})
    new = snap(courses={10: course(items={"1": "a", "2": "b", "3": "c"})})
    events = watch.diff(old, new, NOW)
    assert kinds(events) == ["new_material"]
    assert events[0]["key"] == "material:10:3"
    assert events[0]["text"] == "C1: c"


def test_new_material_old_format_state_no_crash_no_flood():
    old = snap(courses={10: [1, 2]})
    new = snap(courses={10: course(items={"1": "a", "2": "b"})})
    assert watch.diff(old, new, NOW) == []
    # a genuinely new item still fires, with the unknown old names ignored
    new2 = snap(courses={10: course(items={"1": "a", "2": "b", "3": "c"})})
    events = watch.diff(old, new2, NOW)
    assert kinds(events) == ["new_material"]
    assert events[0]["key"] == "material:10:3"


def test_new_course_in_snapshot_gives_no_new_material():
    old = snap(courses={10: course(items={"1": "a"})})
    new = snap(
        courses={
            10: course(items={"1": "a"}),
            20: course(name="C2", items={"5": "x", "6": "y"}),
        }
    )
    assert watch.diff(old, new, NOW) == []


def test_first_run_has_no_flood():
    new = snap(
        deadlines=[deadline(1, due=NOW + 3600), deadline(2, due=NOW + 200000)],
        grades=[grade(grade="10.00")],
        notifications=[notification(1)],
        courses={10: course(items={"1": "a", "2": "b"})},
    )
    events = watch.diff(None, new, NOW)
    assert kinds(events) == ["due_soon"]
    assert watch.diff({}, new, NOW) == events


def test_diff_is_pure():
    old = snap(deadlines=[deadline(1)])
    new = snap(deadlines=[deadline(1), deadline(2)])
    first = watch.diff(old, new, NOW)
    second = watch.diff(old, new, NOW)
    assert first == second
    assert old["deadlines"] == [deadline(1)]


class FakeAccounts:
    def __init__(self, snapshot):
        self._snapshot = snapshot

    def ids(self):
        return list(self._snapshot)

    def run(self, account, fn):
        return fn(None)


def test_run_once_saves_state_and_sends_events(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    snapshot = {
        "12345": snap(
            deadlines=[deadline(1, due=NOW + 3600), deadline(2, due=NOW + 200000)],
            grades=[grade(grade="10.00")],
            notifications=[notification(1)],
            courses={10: course(items={"1": "a"})},
        )
    }
    monkeypatch.setattr(watch, "collect", lambda accounts, now, due_within_s=86400: snapshot)
    sent = []

    def record(text, ch):
        sent.append(text)

    events = watch.run_once(FakeAccounts(snapshot), state_path, ["macos"], now=NOW, send=record)
    # first run: only due_soon
    assert kinds(events) == ["due_soon"]
    assert events[0]["account"] == "12345"
    assert events[0]["text"] == "C1: hw (1 ساعت مانده)"
    assert sent == [
        "⏰ مهلت نزدیک — C1: hw (1 ساعت مانده)\nhttps://elearn.ut.ac.ir/mod/assign/view.php?id=1"
    ]
    state = json.loads(state_path.read_text())
    assert state["12345"]["sent"] == ["due:1"]
    assert state["12345"]["deadlines"] == snapshot["12345"]["deadlines"]

    # second run, no changes: nothing sent
    sent.clear()
    events = watch.run_once(FakeAccounts(snapshot), state_path, ["macos"], now=NOW, send=record)
    assert events == []
    assert sent == []


def test_run_once_sends_each_change_on_second_run(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    first = {
        "12345": snap(
            deadlines=[deadline(1)],
            grades=[grade(grade=None)],
            courses={10: course(items={"1": "a"})},
        )
    }
    second = {
        "12345": snap(
            deadlines=[deadline(1), deadline(2, due=NOW + 3600)],
            grades=[grade(grade="10.00")],
            notifications=[notification(1)],
            courses={10: course(items={"1": "a", "2": "b"})},
        )
    }
    monkeypatch.setattr(watch, "collect", lambda accounts, now, due_within_s=86400: first)
    watch.run_once(FakeAccounts(first), state_path, ["macos"], now=NOW, send=lambda text, ch: None)
    monkeypatch.setattr(watch, "collect", lambda accounts, now, due_within_s=86400: second)
    # the new file is downloaded and sent in the same round
    monkeypatch.setattr(
        watch.course,
        "contents",
        lambda s, cid: [
            {"items": [{"cmid": 2, "name": "b", "module": "resource", "visible": True}]}
        ],
    )
    monkeypatch.setattr(watch.course, "download_module", lambda s, cmid, module, dest: [])
    monkeypatch.setattr(watch.notify, "telegram_document", lambda path: None)
    sent = []

    def record(text, ch):
        sent.append(text)

    events = watch.run_once(FakeAccounts(second), state_path, ["macos"], now=NOW, send=record)
    expected = ["due_soon", "new_assignment", "new_grade", "new_material", "new_notification"]
    assert sorted(kinds(events)) == expected
    assert len(sent) == 5
    assert {t.split(" — ")[0] for t in sent} == {watch._LABELS[k] for k in expected}
    # single account: no "[account]" prefix
    assert not any(t.startswith("[") for t in sent)


def test_run_once_missing_state_file(tmp_path, monkeypatch):
    state_path = tmp_path / "nested" / "state.json"
    snapshot = {"12345": snap(deadlines=[deadline(1, due=NOW + 3600)])}
    monkeypatch.setattr(watch, "collect", lambda accounts, now, due_within_s=86400: snapshot)
    events = watch.run_once(
        FakeAccounts(snapshot), state_path, ["macos"], now=NOW, send=lambda text, ch: None
    )
    assert kinds(events) == ["due_soon"]
    assert state_path.exists()


def test_run_once_corrupt_state_file_is_ignored(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    state_path.write_text("{not json")
    snapshot = {"12345": snap()}
    monkeypatch.setattr(watch, "collect", lambda accounts, now, due_within_s=86400: snapshot)
    events = watch.run_once(
        FakeAccounts(snapshot), state_path, ["macos"], now=NOW, send=lambda text, ch: None
    )
    assert events == []
    assert json.loads(state_path.read_text())["12345"]["sent"] == []


def test_collect_uses_accounts_run(monkeypatch):
    calls = []

    class A:
        def ids(self):
            return ["12345"]

        def run(self, account, fn):
            calls.append(account)
            return fn(None)

    monkeypatch.setattr(watch.moodle, "deadlines", lambda s, since, limit: [deadline(1)])
    monkeypatch.setattr(watch.info, "grades", lambda s: [grade()])
    monkeypatch.setattr(watch.info, "notifications", lambda s, limit: [notification(1)])
    courses = [{"id": 10, "fullname": "C1", "shortname": "c1", "url": "u"}]
    monkeypatch.setattr(watch.moodle, "courses", lambda s: courses)
    item = {"cmid": 1, "name": "n", "module": "resource", "url": "u", "visible": True}
    sections = [{"number": 0, "title": "t", "visible": True, "items": [item]}]
    monkeypatch.setattr(watch.course, "contents", lambda s, cid: sections)
    snapshot = watch.collect(A(), NOW)
    assert snapshot["12345"]["courses"] == {10: {"name": "C1", "items": {"1": "n"}}}
    assert snapshot["12345"]["deadlines"] == [deadline(1)]
    assert calls == ["12345"] * 5


def test_message_each_kind_with_and_without_url():
    base = {"account": "12345", "url": "https://elearn.ut.ac.ir/x"}
    assert (
        watch.message({**base, "kind": "new_assignment", "text": "C1: hw"})
        == "📌 تکلیف جدید — C1: hw\nhttps://elearn.ut.ac.ir/x"
    )
    assert (
        watch.message({**base, "kind": "due_soon", "text": "C1: hw (2 ساعت مانده)"})
        == "⏰ مهلت نزدیک — C1: hw (2 ساعت مانده)\nhttps://elearn.ut.ac.ir/x"
    )
    assert (
        watch.message({**base, "kind": "new_grade", "text": "C1: 18.00"})
        == "📊 نمره جدید — C1: 18.00\nhttps://elearn.ut.ac.ir/x"
    )
    assert (
        watch.message({**base, "kind": "new_notification", "text": "s: t"})
        == "🔔 اعلان — s: t\nhttps://elearn.ut.ac.ir/x"
    )
    assert (
        watch.message({**base, "kind": "new_material", "text": "C1: file.pdf"})
        == "📚 فایل جدید — C1: file.pdf\nhttps://elearn.ut.ac.ir/x"
    )
    # no url: single line, no trailing newline
    assert (
        watch.message({"account": "12345", "kind": "new_material", "text": "C1: f", "url": None})
        == "📚 فایل جدید — C1: f"
    )
    # two accounts: prefixed with the account
    assert (
        watch.message({**base, "kind": "new_grade", "text": "C1: 18.00"}, multi=True)
        == "[12345] 📊 نمره جدید — C1: 18.00\nhttps://elearn.ut.ac.ir/x"
    )
    assert (
        watch.message({"account": "12345", "kind": "new_grade", "text": "C1: 18.00", "url": None})
        == "📊 نمره جدید — C1: 18.00"
    )


def test_due_soon_text_has_hours():
    events = watch.diff(snap(), snap(deadlines=[deadline(1, due=NOW + 7200)]), NOW)
    assert events[0]["text"] == "C1: hw (2 ساعت مانده)"
    # half an hour rounds to 0 (banker's rounding)
    events = watch.diff(snap(), snap(deadlines=[deadline(1, due=NOW + 1800)]), NOW)
    assert events[0]["text"] == "C1: hw (0 ساعت مانده)"


def test_run_once_multi_account_prefixes_messages(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    snapshot = {
        "111": snap(deadlines=[deadline(1, due=NOW + 3600)]),
        "222": snap(deadlines=[deadline(1, due=NOW + 3600)]),
    }
    monkeypatch.setattr(watch, "collect", lambda accounts, now, due_within_s=86400: snapshot)
    sent = []
    watch.run_once(
        FakeAccounts(snapshot),
        state_path,
        ["macos"],
        now=NOW,
        send=lambda text, ch: sent.append(text),
    )
    assert sent == [
        "[111] ⏰ مهلت نزدیک — C1: hw (1 ساعت مانده)\nhttps://elearn.ut.ac.ir/mod/assign/view.php?id=1",
        "[222] ⏰ مهلت نزدیک — C1: hw (1 ساعت مانده)\nhttps://elearn.ut.ac.ir/mod/assign/view.php?id=1",
    ]


def test_collect_skips_a_broken_course(monkeypatch):
    class FakeAccounts:
        def ids(self):
            return ["1001"]

        def run(self, account, fn):
            return fn(None)

    monkeypatch.setattr(watch.moodle, "deadlines", lambda s, since, limit: [])
    monkeypatch.setattr(watch.info, "grades", lambda s: [])
    monkeypatch.setattr(watch.info, "notifications", lambda s, n: [])
    monkeypatch.setattr(
        watch.moodle, "courses", lambda s: [{"id": 1, "fullname": "A"}, {"id": 2, "fullname": "B"}]
    )

    def contents(s, cid):
        if cid == 1:
            raise watch.moodle.MoodleError("boom")
        return [{"items": [{"cmid": 5, "name": "x"}]}]

    monkeypatch.setattr(watch.course, "contents", contents)
    snap = watch.collect(FakeAccounts(), 0)
    assert list(snap["1001"]["courses"]) == [2]


def test_collect_only_fetches_what_the_kinds_need(monkeypatch):
    calls = []

    class A:
        def ids(self):
            return ["12345"]

        def run(self, account, fn):
            calls.append(account)
            return fn(None)

    def boom(*args):
        raise AssertionError("must not be fetched")

    monkeypatch.setattr(watch.moodle, "deadlines", lambda s, since, limit: [deadline(1)])
    monkeypatch.setattr(watch.info, "grades", boom)
    monkeypatch.setattr(watch.info, "notifications", boom)
    monkeypatch.setattr(watch.moodle, "courses", boom)
    snapshot = watch.collect(A(), NOW, ("new_assignment", "due_soon"))
    assert snapshot["12345"] == {
        "deadlines": [deadline(1)],
        "grades": [],
        "notifications": [],
        "courses": {},
    }
    assert calls == ["12345"]


def test_run_once_sends_only_selected_kinds_and_uses_due_window(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    first = {"12345": snap(deadlines=[deadline(1, due=NOW + 200000)], grades=[grade()])}
    second = {
        "12345": snap(
            deadlines=[
                deadline(1, due=NOW + 200000),
                deadline(2, name="new", due=NOW + 200000, cmid=2),
                deadline(3, name="soon", due=NOW + 22 * 3600, cmid=3),
                deadline(4, name="later", due=NOW + int(23.5 * 3600), cmid=4),
            ],
            grades=[grade(grade="20.00")],
            notifications=[notification(9)],
        )
    }
    picked = ("new_assignment", "due_soon")
    window = 23 * 3600
    snapshots = iter([first, second])
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: next(snapshots))
    watch.run_once(
        FakeAccounts(first),
        state_path,
        ["telegram"],
        now=NOW,
        send=lambda t, c: None,
        kinds=picked,
        due_within_s=window,
    )
    events = watch.run_once(
        FakeAccounts(second),
        state_path,
        ["telegram"],
        now=NOW,
        send=lambda t, c: None,
        kinds=picked,
        due_within_s=window,
    )
    got = sorted((e["kind"], e["key"]) for e in events)
    assert got == [
        ("due_soon", "due:3"),
        ("new_assignment", "assign:2"),
        ("new_assignment", "assign:3"),
        ("new_assignment", "assign:4"),
    ]


def test_main_rejects_bad_events_and_due_hours(monkeypatch):
    monkeypatch.setattr(
        "elearn_mcp.accounts.load_credentials", lambda: pytest.fail("must fail before login")
    )
    with pytest.raises(SystemExit):
        watch.main(["--once", "--events", "new_assignment,grades"])
    with pytest.raises(SystemExit):
        watch.main(["--once", "--events", " , "])
    with pytest.raises(SystemExit):
        watch.main(["--once", "--due-hours", "0"])


def captcha_hint_error():
    """The error the login path raises when Arvan serves the captcha page."""
    return sso.CaptchaNeeded(arvan.CAPTCHA_HINT)


def test_captcha_block_sends_one_message_and_keeps_the_old_snapshot(tmp_path, monkeypatch):
    """A blocked round notifies once and leaves the last good snapshot untouched."""
    state_path = tmp_path / "state.json"
    good = {"12345": snap(deadlines=[deadline(1, due=NOW + 3600)])}
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: good)
    watch.run_once(FakeAccounts(good), state_path, ["telegram"], now=NOW, send=lambda t, c: None)

    def blocked(accounts, now, kinds):
        raise captcha_hint_error()

    monkeypatch.setattr(watch, "collect", blocked)
    monkeypatch.setattr(watch.arvan, "token_generation", lambda: "gen-a")
    sent = []
    events = watch.run_once(
        FakeAccounts(good), state_path, ["telegram"], now=NOW, send=lambda t, c: sent.append(t)
    )
    assert events == []
    assert sent == [watch.CAPTCHA_MESSAGE]
    # the last successful snapshot is still there for the next good round to diff
    state = json.loads(state_path.read_text())
    assert state["12345"]["deadlines"] == good["12345"]["deadlines"]
    assert state[watch.CAPTCHA_KEY] == {"notified": "gen-a"}


def test_captcha_block_does_not_repeat_the_message(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    monkeypatch.setattr(watch.arvan, "token_generation", lambda: "gen-a")

    def blocked(accounts, now, kinds):
        raise captcha_hint_error()

    monkeypatch.setattr(watch, "collect", blocked)
    sent = []
    for _ in range(3):
        watch.run_once(
            FakeAccounts({}), state_path, ["telegram"], now=NOW, send=lambda t, c: sent.append(t)
        )
    assert sent == [watch.CAPTCHA_MESSAGE]


def test_captcha_message_is_sent_again_for_a_new_generation(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    generations = iter(["gen-a", "gen-a", "gen-b"])
    monkeypatch.setattr(watch.arvan, "token_generation", lambda: next(generations))

    def blocked(accounts, now, kinds):
        raise captcha_hint_error()

    monkeypatch.setattr(watch, "collect", blocked)
    sent = []
    for _ in range(3):
        watch.run_once(
            FakeAccounts({}), state_path, ["telegram"], now=NOW, send=lambda t, c: sent.append(t)
        )
    assert len(sent) == 2
    assert json.loads(state_path.read_text())[watch.CAPTCHA_KEY] == {"notified": "gen-b"}


def test_captcha_state_survives_a_restart(tmp_path, monkeypatch):
    """The notified generation is persisted, so a restarted watcher stays quiet."""
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({watch.CAPTCHA_KEY: {"notified": "gen-a"}}))
    monkeypatch.setattr(watch.arvan, "token_generation", lambda: "gen-a")

    def blocked(accounts, now, kinds):
        raise captcha_hint_error()

    monkeypatch.setattr(watch, "collect", blocked)
    sent = []
    watch.run_once(
        FakeAccounts({}), state_path, ["telegram"], now=NOW, send=lambda t, c: sent.append(t)
    )
    assert sent == []


def test_successful_round_clears_the_captcha_state(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps(
            {
                watch.CAPTCHA_KEY: {"notified": "gen-a"},
                "12345": snap(deadlines=[deadline(1, due=NOW + 200000)]),
            }
        )
    )
    snapshot = {"12345": snap(deadlines=[deadline(1, due=NOW + 200000)])}
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: snapshot)
    watch.run_once(
        FakeAccounts(snapshot), state_path, ["telegram"], now=NOW, send=lambda t, c: None
    )
    assert watch.CAPTCHA_KEY not in json.loads(state_path.read_text())


def test_ordinary_error_still_raises(tmp_path, monkeypatch):
    """A network error is not a captcha block: it must not be swallowed."""
    state_path = tmp_path / "state.json"
    snapshot = {"12345": snap()}
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: snapshot)

    def broken(accounts, now, kinds):
        raise OSError("network down")

    monkeypatch.setattr(watch, "collect", broken)
    sent = []
    with pytest.raises(OSError):
        watch.run_once(
            FakeAccounts(snapshot),
            state_path,
            ["telegram"],
            now=NOW,
            send=lambda t, c: sent.append(t),
        )
    assert sent == []


def test_moodle_error_from_a_download_is_not_a_captcha_block(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    snapshot = {"12345": snap()}
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: snapshot)

    def broken(accounts, now, kinds):
        raise watch.moodle.MoodleError("bad response", "brokenpage")

    monkeypatch.setattr(watch, "collect", broken)
    with pytest.raises(watch.moodle.MoodleError):
        watch.run_once(
            FakeAccounts(snapshot), state_path, ["telegram"], now=NOW, send=lambda t, c: None
        )


def test_work_done_while_blocked_is_reported_after_the_solve(tmp_path, monkeypatch):
    """Nothing is lost while the owner sleeps: the next good round sends the backlog."""
    state_path = tmp_path / "state.json"
    before = {"12345": snap(deadlines=[deadline(1, due=NOW + 200000)])}
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: before)
    watch.run_once(FakeAccounts(before), state_path, ["telegram"], now=NOW, send=lambda t, c: None)

    def blocked(accounts, now, kinds):
        raise captcha_hint_error()

    monkeypatch.setattr(watch, "collect", blocked)
    sent = []
    watch.run_once(
        FakeAccounts(before), state_path, ["telegram"], now=NOW, send=lambda t, c: sent.append(t)
    )
    assert sent == [watch.CAPTCHA_MESSAGE]

    # a new assignment appeared while the captcha was unsolved
    after = {
        "12345": snap(deadlines=[deadline(1, due=NOW + 200000), deadline(2, due=NOW + 200000)])
    }
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: after)
    sent.clear()
    events = watch.run_once(
        FakeAccounts(after), state_path, ["telegram"], now=NOW, send=lambda t, c: sent.append(t)
    )
    assert [e["kind"] for e in events] == ["new_assignment"]
    assert len(sent) == 1


def test_new_material_is_downloaded_and_sent(tmp_path, monkeypatch):
    """A new file is downloaded and sent to Telegram in the same round."""
    state_path = tmp_path / "state.json"
    before = {"12345": snap(courses={10: course(items={"1": "a"})})}
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: before)
    watch.run_once(FakeAccounts(before), state_path, ["telegram"], now=NOW, send=lambda t, c: None)

    after = {"12345": snap(courses={10: course(items={"1": "a", "3": "slide"})})}
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: after)
    sections = [
        {
            "number": 1,
            "title": "t",
            "visible": True,
            "items": [{"cmid": 3, "name": "slide", "module": "resource", "visible": True}],
        }
    ]
    monkeypatch.setattr(watch.course, "contents", lambda s, cid: sections)
    downloaded = []
    monkeypatch.setattr(
        watch.course,
        "download_module",
        lambda s, cmid, module, dest: (
            downloaded.append((cmid, module, dest)) or [dest / "slide.pdf"]
        ),
    )
    sent_files = []
    monkeypatch.setattr(watch.notify, "telegram_document", lambda path: sent_files.append(path))
    events = watch.run_once(
        FakeAccounts(after), state_path, ["telegram"], now=NOW, send=lambda t, c: None
    )
    assert [e["kind"] for e in events] == ["new_material"]
    assert downloaded == [(3, "resource", watch.MATERIALS_DIR / "12345" / "10")]
    assert sent_files == [watch.MATERIALS_DIR / "12345" / "10" / "slide.pdf"]


def test_only_the_owners_account_files_are_downloaded(tmp_path, monkeypatch):
    """Two accounts: each account's new file goes to its own directory."""
    state_path = tmp_path / "state.json"
    before = {
        "111": snap(courses={10: course(items={"1": "a"})}),
        "222": snap(courses={20: course(items={"1": "a"})}),
    }
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: before)
    watch.run_once(FakeAccounts(before), state_path, ["telegram"], now=NOW, send=lambda t, c: None)

    after = {
        "111": snap(courses={10: course(items={"1": "a", "3": "x"})}),
        "222": snap(courses={20: course(items={"1": "a", "4": "y"})}),
    }
    monkeypatch.setattr(watch, "collect", lambda accounts, now, kinds: after)
    sections = {
        10: [{"items": [{"cmid": 3, "name": "x", "module": "resource", "visible": True}]}],
        20: [{"items": [{"cmid": 4, "name": "y", "module": "resource", "visible": True}]}],
    }
    monkeypatch.setattr(watch.course, "contents", lambda s, cid: sections[cid])
    downloaded = []
    monkeypatch.setattr(
        watch.course,
        "download_module",
        lambda s, cmid, module, dest: downloaded.append((cmid, str(dest))) or [],
    )
    monkeypatch.setattr(watch.notify, "telegram_document", lambda path: None)
    watch.run_once(FakeAccounts(after), state_path, ["telegram"], now=NOW, send=lambda t, c: None)
    assert downloaded == [
        (3, str(watch.MATERIALS_DIR / "111" / "10")),
        (4, str(watch.MATERIALS_DIR / "222" / "20")),
    ]


def test_captcha_mid_round_is_not_swallowed_by_a_broken_course(tmp_path, monkeypatch):
    """A captcha on one course must reach the watcher, not look like a broken course."""
    state_path = tmp_path / "state.json"

    class A:
        def ids(self):
            return ["1001"]

        def run(self, account, fn):
            return fn(None)

    monkeypatch.setattr(watch.moodle, "deadlines", lambda *a, **k: [])
    monkeypatch.setattr(watch.info, "grades", lambda *a, **k: [])
    monkeypatch.setattr(watch.info, "notifications", lambda *a, **k: [])
    monkeypatch.setattr(watch.moodle, "courses", lambda *a, **k: [{"id": 10, "fullname": "C1"}])

    def blocked(*a, **k):
        raise watch.moodle.CaptchaNeeded(arvan.CAPTCHA_HINT)

    monkeypatch.setattr(watch.course, "contents", blocked)
    sent = []
    events = watch.run_once(
        A(), state_path, ["telegram"], now=NOW, send=lambda t, c: sent.append(t)
    )
    assert events == []
    assert sent == [watch.CAPTCHA_MESSAGE]
    assert watch.CAPTCHA_KEY in json.loads(state_path.read_text())
