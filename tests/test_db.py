from ptmanager.db import Database


def test_lock_is_exclusive_until_it_goes_stale(tmp_path):
    path = tmp_path / "pt.db"
    db = Database(path)
    other = Database(path)
    assert db.try_lock("checkin", "first")
    assert other.try_lock("checkin", "second") is False
    db.unlock("checkin", "first")
    assert other.try_lock("checkin", "second") is True

    db.conn.execute(
        "UPDATE job_lock SET acquired_at=? WHERE kind=?",
        ("2000-01-01T00:00:00+00:00", "checkin"),
    )
    assert other.try_lock("checkin", "third", stale_minutes=45) is True
