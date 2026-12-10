"""
Live in-memory log buffer and Termux-style admin console executor for Itachi Universe backend.
"""

from __future__ import annotations

import collections
import logging
import os
import subprocess
import threading
import time
from datetime import datetime, timezone

MAX_LOG_LINES = 400
_log_lock = threading.Lock()
_log_buffer: collections.deque[str] = collections.deque(maxlen=MAX_LOG_LINES)
_installed = False


class _RingBufferHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
            lvl = record.levelname[:4]
            name = record.name.split(".")[-1]
            msg = self.format(record)
            line = f"[{ts}] [{lvl}] {name}: {msg}"
            with _log_lock:
                _log_buffer.append(line)
        except Exception:
            pass


def install_log_handler() -> None:
    """Attach the ring-buffer handler to root & uvicorn loggers (idempotent)."""
    global _installed
    if _installed:
        return
    _installed = True
    handler = _RingBufferHandler()
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter("%(message)s"))

    for logger_name in ("", "uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(logger_name)
        if not any(isinstance(h, _RingBufferHandler) for h in lg.handlers):
            lg.addHandler(handler)
        if lg.level == logging.NOTSET or lg.level > logging.INFO:
            lg.setLevel(logging.INFO)

    with _log_lock:
        _log_buffer.append(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] [INFO] console: Live log buffer initialized.")


def get_logs(lines: int = 120) -> list[str]:
    n = max(1, min(lines, MAX_LOG_LINES))
    with _log_lock:
        items = list(_log_buffer)
    return items[-n:]


def clear_logs() -> None:
    with _log_lock:
        _log_buffer.clear()


def run_command(raw_cmd: str) -> dict:
    """Execute a built-in diagnostic command or a shell command on the server."""
    cmd = (raw_cmd or "").strip()
    if not cmd:
        return {"output": "", "exit_code": 0}

    parts = cmd.split()
    head = parts[0].lower()

    if head == "help":
        return {
            "exit_code": 0,
            "output": (
                "Built-in commands:\n"
                "  status          Show cached stream count, cookies & next refresh\n"
                "  logs [N]        Show last N live server log lines (default 60)\n"
                "  clear-logs      Clear in-memory log buffer\n"
                "  clear-urls      Remove all cached stream URLs (RAM + DB)\n"
                "  refresh-urls    Re-extract all YouTube lecture streams now\n"
                "  fix-durations   Backfill missing video durations on thumbnails\n"
                "  yt-test <id>    Test stream extraction for a YouTube video ID\n"
                "  <shell cmd>     Run any Linux/Python shell command (e.g. yt-dlp --version, df -h)\n"
            ),
        }

    if head == "logs":
        n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 60
        return {"exit_code": 0, "output": "\n".join(get_logs(n)) or "(no logs yet)"}

    if head == "clear-logs":
        clear_logs()
        return {"exit_code": 0, "output": "Logs cleared."}

    if head == "status":
        from . import yt_streams
        st = yt_streams.get_streams_status()
        lines = [
            f"Cached videos (RAM): {st['cached_ram']}",
            f"Cookies loaded:      {st['cookies_loaded']}",
            f"Next auto-refresh:   {st['next_refresh_in_s']}s",
            f"Worker running:      {st['worker_alive']}",
        ]
        return {"exit_code": 0, "output": "\n".join(lines)}

    if head == "clear-urls":
        from . import yt_streams
        n = yt_streams.clear_all_streams()
        return {"exit_code": 0, "output": f"Removed {n} cached stream URLs (RAM + DB)."}

    if head == "fix-durations":
        from . import yt_streams
        updated = yt_streams.backfill_missing_durations()
        return {"exit_code": 0, "output": f"Updated durations for {updated} lectures."}

    if head == "refresh-urls":
        from . import yt_streams
        yt_streams.refresh_all_streams()
        return {"exit_code": 0, "output": "Triggered background stream re-extraction for all lectures."}

    if head == "yt-test" and len(parts) >= 2:
        from . import yt_streams
        vid = yt_streams.youtube_id(parts[1]) or parts[1]
        t0 = time.time()
        try:
            res = yt_streams.get_youtube_streams(f"https://www.youtube.com/watch?v={vid}", vid, force_refresh=True)
            dt = time.time() - t0
            qs = ", ".join(f"{s['label']}({s['kind']})" for s in res.get("streams", []))
            return {
                "exit_code": 0,
                "output": f"OK in {dt:.1f}s | title={res.get('title')}\nQualities: {qs}\nAudio: {'yes' if res.get('audio_url') else 'no'}\nExpires: {res.get('expires_at')}",
            }
        except Exception as exc:
            return {"exit_code": 1, "output": f"FAILED: {exc}"}

    # General shell execution (admin-only, 20s timeout)
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=20,
            cwd=os.getcwd(),
        )
        out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
        out = out.strip()
        if len(out) > 12000:
            out = out[:12000] + "\n... [output truncated]"
        return {"exit_code": proc.returncode, "output": out or "(no output)"}
    except subprocess.TimeoutExpired:
        return {"exit_code": 124, "output": "Command timed out after 20s."}
    except Exception as exc:
        return {"exit_code": 1, "output": f"Error: {exc}"}
