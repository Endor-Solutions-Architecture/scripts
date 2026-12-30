from datetime import timedelta

import main as m

T = m.ts("2026-01-10T00:00:00Z")


def f(uuid, opened, closed=None, file="a.py", line="1", cwe="CWE-1"):
    d = lambda n: None if n is None else T + timedelta(days=n)
    return {uuid: dict(uuid=uuid, opened=d(opened), closed=d(closed), file=file, line=line, cwe=cwe)}


def test_compare_splits_each_kind_of_change():
    data = {**f("kept", -5), **f("gone", -5, 1, "b.py"), **f("new", 1, None, "c.py"), **f("old", -5, 1, "d.py"),
            **f("reissued", 1, None, "d.py"), **f("brief", 1, 2, "e.py"), **f("later", 9, None, "f.py")}
    d = m.compare(data, T, T + timedelta(days=3))
    assert (d["gone"], d["new"], d["again"], d["brief"], d["kept"]) == ({"gone"}, {"new"}, [("old", "reissued")], {"brief"}, {"kept"})
    assert len(d["before"]) - len(d["gone"]) + len(d["new"]) == len(d["after"])


def test_window_prefers_full_rescan_after_last_edit():
    rule = {"meta": {"create_time": "2026-01-10T00:00:00Z", "update_time": "2026-01-10T02:00:00Z"}}
    s = lambda h, full: dict(ai=True, full=full, start=T + timedelta(hours=h), end=T + timedelta(hours=h, minutes=5))
    assert m.pick_window(rule, [s(1, True), s(3, False), s(4, True)]) == (T, T + timedelta(hours=4, minutes=5) + m.GRACE)
    assert m.pick_window(rule, [s(1, True)]) == (T, None)


def test_timestamps_with_nanoseconds():
    assert m.ts("2026-01-10T00:00:00.123456789Z").microsecond == 123456
