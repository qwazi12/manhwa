"""Heron videos never carry Flamingo's name (owner, 2026-12-26)."""
import range_compile as rc
import chapter_seo as cs


def test_title_default_keeps_flamingo_suffix():
    t, d = rc.title("The Shepherd Wizard", 40, 46)
    assert t == "[40-46] The Shepherd Wizard Chapters 40-46 | Flamingo Recap" and d == []


def test_title_without_suffix_has_no_channel_name():
    t, d = rc.title("The Shepherd Wizard", 40, 46, suffix="")
    assert t == "[40-46] The Shepherd Wizard Chapters 40-46" and d == []
    assert "Flamingo" not in t


def test_hashtags_default_brand_last():
    h = cs.hashtags("Murim Psychopath", {})
    assert h[-1] == "#FlamingoRecap" and len(h) <= cs.HASHTAG_MAX


def test_hashtags_no_brand():
    h = cs.hashtags("Murim Psychopath", {"genres": ["Action", "Murim", "Fantasy", "Drama"]}, brand="")
    assert not any("flamingo" in x.lower() for x in h)
    assert len(h) <= cs.HASHTAG_MAX


def test_channel_brand(monkeypatch):
    import server
    reg = {"default_channel": "flamingo", "channels": [
        {"id": "flamingo", "name": "Flamingo Recap", "targets": ["mk:youtube"]},
        {"id": "heron", "name": "Heron Recaps", "targets": ["recap:youtube"]},
        {"id": "x", "name": "X", "targets": ["x:youtube"], "branding": {"title_suffix": "| X Recaps"}}]}
    monkeypatch.setattr(server, "_channel_registry", lambda: reg)
    for tg, want in ((["recap:youtube"], ("", "")),
                     (["mk:youtube"], (" | Flamingo Recap", "#FlamingoRecap")),
                     (["x:youtube"], (" | X Recaps", "#XRecaps")),
                     ([], (" | Flamingo Recap", "#FlamingoRecap"))):
        monkeypatch.setattr(server, "_channel_targets", lambda p, tg=tg: tg)
        assert server._channel_brand("/nowhere") == want
    monkeypatch.setattr(server, "_channel_registry", lambda: {"implicit": True})
    assert server._channel_brand("/nowhere") == (" | Flamingo Recap", "#FlamingoRecap")
