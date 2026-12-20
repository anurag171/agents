from engine.scraper import _event_key, _is_repeat


def test_same_event_different_sources_is_repeat():
    a = "Fed holds rates steady, signals one cut this year"
    b = "FED HOLDS RATES STEADY — signals one more cut this year"
    ea, eb = _event_key(a), _event_key(b)
    assert _is_repeat(ea, [(eb, "other")])


def test_different_events_are_not_repeat():
    a = "Oil surges after attack on Red Sea shipping lane"
    b = "Infosys beats quarterly revenue estimates on deal wins"
    assert not _is_repeat(_event_key(a), [(_event_key(b), "other")])


def test_empty_tokens_never_repeat():
    assert not _is_repeat(_event_key("!!!"), [(_event_key("??"), "s")])
