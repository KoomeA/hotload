import functools
import http.server
import shutil
import subprocess
import threading
import time

import pytest
from yt_dlp.utils import Popen

from hotload import engine, ffguard
from hotload.config import Settings

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")


def _running(marker: str) -> bool:
    return subprocess.run(["pgrep", "-f", marker], capture_output=True).returncode == 0


@needs_ffmpeg
def test_limit_kills_a_runaway_ffmpeg():
    endless = ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc", "-f", "null", "-"]
    started = time.monotonic()
    with ffguard.limit(1), pytest.raises(ffguard.ProcessingTimeout, match="longer than 1 seconds"):
        Popen.run(endless, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.PIPE)
    assert time.monotonic() - started < 10


def test_child_is_killed_not_left_running():
    marker = "37.4821"
    with ffguard.limit(0.5), pytest.raises(ffguard.ProcessingTimeout):
        Popen.run(["sleep", marker])
    assert not _running(f"sleep {marker}")


def test_no_limit_outside_the_context_and_in_other_threads():
    assert Popen.run(["sleep", "0.3"])[2] == 0  # no limit set: runs to completion
    with ffguard.limit(None):
        assert Popen.run(["sleep", "0.3"])[2] == 0  # None means no limit
    result = {}

    def other():  # a thread that did not opt in keeps yt-dlp's behaviour while this one is limited
        result["rc"] = Popen.run(["sleep", "0.8"])[2]

    with ffguard.limit(0.2):
        t = threading.Thread(target=other)
        t.start()
        t.join()
    assert result["rc"] == 0


def test_runs_share_one_budget_per_job():
    """Several slow steps must not each get the full allowance: the job as a whole ends in time."""
    with ffguard.limit(1):
        assert Popen.run(["sleep", "0.6"])[2] == 0
        started = time.monotonic()
        with pytest.raises(ffguard.ProcessingTimeout):
            Popen.run(["sleep", "0.6"])  # only ~0.4 s left
        assert time.monotonic() - started < 0.55
        started = time.monotonic()
        with pytest.raises(ffguard.ProcessingTimeout):
            Popen.run(["true"])  # spent: fails at once, so a tolerated failure cannot restart the clock
        assert time.monotonic() - started < 0.1
    with ffguard.limit(1):
        assert Popen.run(["sleep", "0.6"])[2] == 0  # a new job starts with a full budget


def test_an_explicit_timeout_is_kept():
    with ffguard.limit(60), pytest.raises(subprocess.TimeoutExpired):
        Popen.run(["sleep", "5"], timeout=0.2)


@pytest.fixture
def local_clip(tmp_path):
    src = tmp_path / "srv"
    src.mkdir()
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=d=3:s=160x120:r=10",
                    "-f", "lavfi", "-i", "sine=d=3", "-shortest", "-pix_fmt", "yuv420p", str(src / "clip.mp4")], check=True)
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(src)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/clip.mp4"
    server.shutdown()


@needs_ffmpeg
def test_download_bounds_post_processing(local_clip, tmp_path, monkeypatch):
    """Through real yt-dlp: the audio-extraction FFmpeg run gets the configured limit."""
    seen = []
    real = ffguard._real_run

    def spy(cls, *args, timeout=None, **kwargs):
        seen.append((list(args[0]), timeout))
        return real(cls, *args, timeout=timeout, **kwargs)

    monkeypatch.setattr(ffguard, "_real_run", spy)
    settings = Settings(allow_private_targets=True, postprocess_timeout_seconds=123)
    out = engine.download(local_clip, settings, tmp_path / "o", engine.PRESETS["mp3"])
    assert out.path.suffix == ".mp3"
    extract = [t for cmd, t in seen if cmd[0].endswith("ffmpeg") and any(a.endswith(".mp3") for a in cmd)]
    assert extract and all(0 < t <= 123 for t in extract)  # what is left of the job's budget


@needs_ffmpeg
def test_hung_post_processing_fails_the_job_cleanly(local_clip, tmp_path, monkeypatch):
    """A post-processor whose FFmpeg never finishes is stopped and reported as a normal error, not an internal one."""
    real = ffguard._real_run

    def hang_on_extract(cls, cmd, *args, timeout=None, **kwargs):
        if any(str(a).endswith(".mp3") for a in cmd):
            cmd = ["sleep", "41.937"]  # stands in for an FFmpeg that never returns
        return real(cls, cmd, *args, timeout=timeout, **kwargs)

    monkeypatch.setattr(ffguard, "_real_run", hang_on_extract)
    settings = Settings(allow_private_targets=True, postprocess_timeout_seconds=1)
    started = time.monotonic()
    with pytest.raises(engine.EngineError, match="Processing took longer") as err:
        engine.download(local_clip, settings, tmp_path / "o", engine.PRESETS["mp3"])
    assert not err.value.retryable
    assert time.monotonic() - started < 20
    assert not _running("sleep 41.937")
