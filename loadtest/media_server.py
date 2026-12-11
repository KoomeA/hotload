"""A static file server that sends each response at a fixed rate, so a load-test job holds its worker slot about as long
as a real download from a real site would (seconds to minutes), instead of finishing in a fraction of a second.

    python loadtest/media_server.py --dir DIR --bind 11.0.0.1 --port 9200 --rate-mbps 4
"""

import argparse
import mimetypes
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CHUNK = 64 * 1024


def make_handler(root: Path, bytes_per_second: float):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # quiet: thousands of requests
            pass

        def _file(self) -> Path | None:
            path = (root / self.path.split("?", 1)[0].lstrip("/")).resolve()
            return path if path.is_file() and root in path.parents else None

        def _headers(self, path: Path, start: int, end: int, size: int) -> None:
            partial = (start, end) != (0, size - 1)
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()

        def _range(self, size: int) -> tuple[int, int]:
            spec = self.headers.get("Range", "")
            if spec.startswith("bytes=") and "," not in spec:
                first, _, last = spec[6:].partition("-")
                try:
                    if first:
                        return int(first), min(int(last), size - 1) if last else size - 1
                    return max(0, size - int(last)), size - 1
                except ValueError:
                    pass
            return 0, size - 1

        def do_HEAD(self):
            path = self._file()
            if path is None:
                self.send_error(404)
                return
            size = path.stat().st_size
            self._headers(path, *self._range(size), size)

        def do_GET(self):
            path = self._file()
            if path is None:
                self.send_error(404)
                return
            size = path.stat().st_size
            start, end = self._range(size)
            self._headers(path, start, end, size)
            started, sent = time.monotonic(), 0
            with open(path, "rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    sent += len(chunk)
                    remaining -= len(chunk)
                    if bytes_per_second:
                        ahead = sent / bytes_per_second - (time.monotonic() - started)
                        if ahead > 0:
                            time.sleep(ahead)

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9200)
    ap.add_argument("--rate-mbps", type=float, default=0, help="per-response rate in megabits/s (0 = unthrottled)")
    args = ap.parse_args()
    root = Path(args.dir).resolve()
    server = ThreadingHTTPServer((args.bind, args.port), make_handler(root, args.rate_mbps * 1e6 / 8))
    server.daemon_threads = True
    print(f"serving {root} on {args.bind}:{args.port} at {args.rate_mbps or 'unlimited'} Mbit/s per response", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
