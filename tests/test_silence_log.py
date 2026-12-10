"""A device that goes silent, and comes back, says so in the log: the bus alone only shows its
readings gone."""

from tests.test_starter_alarm import Van, orion


def test_a_silent_device_is_logged_once_and_its_return_with_how_long_it_was_gone(caplog):
    van = Van()
    van.feed(orion("1230"))

    with caplog.at_level("INFO"):
        van.now += 15
        van.driver.tick()
        van.driver.tick()  # still silent: no second warning
        van.feed(orion("1230"), after_s=45)

    messages = [record.getMessage() for record in caplog.records]
    assert messages == [
        "charger hq2538q7pre (Orion XS) sent nothing for 15 s; cleared its readings",
        "charger hq2538q7pre (Orion XS) is reporting again after 60 s of silence",
    ]


def test_a_device_that_keeps_reporting_logs_nothing(caplog):
    van = Van()
    with caplog.at_level("INFO"):
        van.feed(orion("1230"))
        van.feed(orion("1230"), after_s=1)
        van.driver.tick()
    assert [
        r for r in caplog.records if "silent" in r.getMessage() or "nothing" in r.getMessage()
    ] == []
