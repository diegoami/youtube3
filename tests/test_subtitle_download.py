from pathlib import Path
from types import SimpleNamespace

import pytest

from youtube3 import download


VIDEO = "BaW_jenozKc"


@pytest.fixture
def backend(monkeypatch):
    metadata = {
        "subtitles": {
            "de": [{"ext": "srv3", "data": "fallback"}, {"ext": "vtt", "data": "manual"}],
            "en-US": [{"ext": "vtt", "data": "regional"}],
            "fr": [{"ext": "ttml", "url": "https://example.test/partial"}],
        },
        "automatic_captions": {
            "de": [{"ext": "vtt", "data": "auto"}],
            "en": [{"ext": "vtt", "url": "https://example.test/timedtext?lang=de&tlang=en"}],
            "it": [{"ext": "vtt", "url": "https://example.test/timedtext?lang=it&kind=asr"}],
            "pt": [{"ext": "vtt", "url": "https://example.test/timedtext?lang=en&tlang=pt"}],
            "pt-orig": [{"ext": "vtt", "url": "https://example.test/timedtext?lang=pt&kind=asr"}],
        },
    }
    calls = []

    class Backend:
        def __init__(self, options):
            assert options["skip_download"]
            assert "download_archive" not in options

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def extract_info(self, url, *, download):
            assert not download
            calls.append(url)
            return metadata

        def dl(self, name, track, *, subtitle):
            assert subtitle
            Path(name).write_bytes(b"partial" if track["ext"] == "ttml" else b"original")
            return track["ext"] != "ttml", True

    monkeypatch.setattr(download, "_backend", lambda: SimpleNamespace(
        YoutubeDL=Backend, utils=SimpleNamespace(DownloadError=RuntimeError)))
    return calls, metadata


def test_local_plan_validates_without_backend(monkeypatch, tmp_path):
    monkeypatch.setattr(download, "_backend", lambda: pytest.fail("loaded yt-dlp"))
    output = tmp_path / "subtitles"
    plan = download.plan_subtitles(VIDEO, output, ["de", "de", "en"])
    assert plan.languages == ("de", "en")
    assert not output.exists()
    with pytest.raises(ValueError, match="language"):
        download.plan_subtitles(VIDEO, output, ["../en"])


def test_exact_tracks_atomic_and_independent_of_archive(backend, tmp_path):
    calls, _ = backend
    archive = tmp_path / ".youtube3-download-archive.txt"
    archive.write_text(f"youtube {VIDEO}\n")
    plan = download.plan_subtitles(VIDEO, tmp_path, ["de", "en", "it", "pt", "fr"], auto_subtitles=True)
    results = download.download_subtitles(plan)
    assert [entry.status for entry in results] == ["saved", "missing", "saved", "saved", "failed"]
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir() if path != archive} == {
        f"{VIDEO}.de.vtt": b"manual",
        f"{VIDEO}.it.auto.vtt": b"original",
        f"{VIDEO}.pt.auto.vtt": b"original",
    }
    assert calls == [download.video_url(VIDEO)]
    assert archive.read_text() == f"youtube {VIDEO}\n"
    second = download.plan_subtitles(VIDEO, tmp_path, ["de", "en-US", "it"])
    assert [entry.status for entry in download.download_subtitles(second)] == [
        "already_present", "saved", "missing",
    ]


def test_fallback_keeps_format(backend, tmp_path):
    _, metadata = backend
    metadata["subtitles"]["de"].pop()
    plan = download.plan_subtitles(VIDEO, tmp_path, ["de"])
    (result,) = download.download_subtitles(plan)
    assert result.path == tmp_path / f"{VIDEO}.de.srv3"
    assert result.path.read_bytes() == b"fallback"


def test_rate_limit_leaves_later_tracks_unattempted(backend, tmp_path, monkeypatch):
    _, metadata = backend
    metadata["subtitles"]["de"] = [{"ext": "vtt", "url": "https://example.test/timedtext"}]
    mock_backend = download._backend()

    def blocked(*args, **kwargs):
        raise RuntimeError("HTTP Error 429: synthetic URL")

    monkeypatch.setattr(mock_backend.YoutubeDL, "dl", blocked)
    plan = download.plan_subtitles(VIDEO, tmp_path, ["de", "en-US"])
    first, second = download.download_subtitles(plan)
    assert (first.status, first.blocked, second.status) == ("failed", True, "unattempted")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(("message", "reason"), [
    ("Connection reset", "Could not transfer subtitles"),
    ("HTTP Error 403: https://example.test/timedtext?sig=synthetic-secret", "HTTP 403"),
])
@pytest.mark.parametrize("cookies", [False, True])
def test_transfer_failure_diagnostics(backend, tmp_path, monkeypatch, capsys, message, reason, cookies):
    def fail(*args, **kwargs):
        raise RuntimeError(message)

    monkeypatch.setattr(download._backend().YoutubeDL, "dl", fail)
    monkeypatch.setattr(download, "_runtime_options", lambda **kwargs: {})
    access = download.AccessOptions(browser="firefox") if cookies else download.AccessOptions()
    plan = download.plan_subtitles(VIDEO, tmp_path, ["fr"], access=access)
    (result,) = download.download_subtitles(plan)
    assert result.status == "failed"
    out, err = capsys.readouterr()
    assert "https://" not in out + err and "synthetic-secret" not in out + err
    if cookies:
        assert out == err == ""
    else:
        assert reason in err
