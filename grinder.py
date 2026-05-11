import json
import multiprocessing as mp
import os
import queue
import subprocess
import threading
import time
import traceback

import base58
import nacl.signing

BASE58_CHARS = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")

MAX_PATTERN_LENGTH = 8

# Pre-filter constants
_B58 = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_IDX = {c: i for i, c in enumerate(_B58)}
_T43 = 58**43  # values below this encode to 43 base58 chars; >= encode to 44


def validate_pattern(text: str) -> bool:
    return 0 < len(text) <= MAX_PATTERN_LENGTH and all(c in BASE58_CHARS for c in text)


def _compute_prefix_ranges(prefix: str) -> list[tuple[bytes, bytes]]:
    """Return (lo, hi) byte pairs for 32-byte keys whose base58 starts with prefix.

    Returns an empty list when pre-filtering is not applicable (e.g. prefix
    starts with '1', which would require handling leading-zero bytes).
    """
    if not prefix or prefix[0] == "1":
        return []
    digits = [_B58_IDX.get(ord(c)) for c in prefix]
    if any(d is None for d in digits):
        return []

    L = len(digits)
    _MAX32 = (1 << 256) - 1
    ranges: list[tuple[bytes, bytes]] = []

    # 43-char block: address values in [0, _T43)
    base43 = sum(d * (58 ** (42 - i)) for i, d in enumerate(digits))
    hi43 = min(base43 + 58 ** (43 - L) - 1, _T43 - 1)
    if base43 < _T43:
        ranges.append((base43.to_bytes(32, "big"), hi43.to_bytes(32, "big")))

    # 44-char block: address values in [_T43, _MAX32]
    base44 = sum(d * (58 ** (43 - i)) for i, d in enumerate(digits))
    lo44 = max(base44, _T43)
    hi44 = min(base44 + 58 ** (44 - L) - 1, _MAX32)
    if lo44 <= hi44:
        ranges.append((lo44.to_bytes(32, "big"), hi44.to_bytes(32, "big")))

    return ranges


def _worker(
    prefix: str,
    suffix: str,
    result_queue: mp.Queue,
    stop_event: mp.Event,
    counter: mp.Value,
    error_queue: mp.Queue,
    prefix_ranges: list[tuple[bytes, bytes]],
):
    try:
        prefix_bytes = prefix.encode("ascii") if prefix else b""
        suffix_bytes = suffix.encode("ascii") if suffix else b""
        prefix_len = len(prefix_bytes)
        suffix_len = len(suffix_bytes)
        local_count = 0
        flush_interval = 5000

        while not stop_event.is_set():
            seed = os.urandom(32)
            signing_key = nacl.signing.SigningKey(seed)
            public_bytes = bytes(signing_key.verify_key)

            # Cheap byte-range pre-filter: skip base58 encode for clear misses
            if prefix_ranges and not any(
                lo <= public_bytes <= hi for lo, hi in prefix_ranges
            ):
                local_count += 1
                if local_count == flush_interval:
                    with counter.get_lock():
                        counter.value += flush_interval
                    local_count = 0
                continue

            address_bytes = base58.b58encode(public_bytes)

            prefix_ok = not prefix_bytes or address_bytes[:prefix_len] == prefix_bytes
            suffix_ok = not suffix_bytes or address_bytes[-suffix_len:] == suffix_bytes

            if prefix_ok and suffix_ok:
                private_bytes = bytes(signing_key)
                keypair = list(private_bytes + public_bytes)
                local_count += 1
                with counter.get_lock():
                    counter.value += local_count
                result_queue.put(
                    {
                        "address": address_bytes.decode("ascii"),
                        "keypair": keypair,
                    }
                )
                stop_event.set()
                return

            local_count += 1
            if local_count == flush_interval:
                with counter.get_lock():
                    counter.value += flush_interval
                local_count = 0

    except Exception:
        error_queue.put(traceback.format_exc())


def _find_rust_binary() -> str | None:
    candidates = [
        os.path.join(os.path.dirname(__file__), "solscri-worker"),
        os.path.join(os.path.dirname(__file__), "worker", "target", "release", "solscri-worker"),
    ]
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


class VanityGrinder:
    def __init__(self, prefix: str = "", suffix: str = "", max_workers: int | None = None):
        self.prefix = prefix
        self.suffix = suffix
        self.result_queue: mp.Queue = mp.Queue()
        self.error_queue: mp.Queue = mp.Queue()
        self.stop_event: mp.Event = mp.Event()
        self.counter: mp.Value = mp.Value("q", 0)
        self.processes: list[mp.Process] = []
        self.start_time: float = 0.0
        self.num_workers = max_workers or max(1, os.cpu_count() or 1)
        self._rust_proc: subprocess.Popen | None = None
        self._rust_threads: list[threading.Thread] = []

    def start(self):
        self.start_time = time.monotonic()
        self.stop_event.clear()
        with self.counter.get_lock():
            self.counter.value = 0

        rust_bin = _find_rust_binary()
        if rust_bin:
            self._start_rust(rust_bin)
        else:
            self._start_python()

    def _start_rust(self, binary: str):
        cmd = [binary, "--workers", str(self.num_workers)]
        if self.prefix:
            cmd += ["--prefix", self.prefix]
        if self.suffix:
            cmd += ["--suffix", self.suffix]

        self._rust_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        t_out = threading.Thread(target=self._read_rust_stdout, daemon=True)
        t_err = threading.Thread(target=self._read_rust_stderr, daemon=True)
        t_out.start()
        t_err.start()
        self._rust_threads = [t_out, t_err]

    def _read_rust_stdout(self):
        assert self._rust_proc and self._rust_proc.stdout
        for line in self._rust_proc.stdout:
            line = line.strip()
            if line.startswith(b"RESULT "):
                try:
                    data = json.loads(line[7:])
                    with self.counter.get_lock():
                        self.counter.value = data.get("attempts", self.counter.value)
                    self.result_queue.put(
                        {"address": data["address"], "keypair": data["keypair"]}
                    )
                except (json.JSONDecodeError, KeyError):
                    self.error_queue.put(f"Bad RESULT line: {line!r}")
                self.stop_event.set()
                return
            elif line.startswith(b"ERROR "):
                self.error_queue.put(line[6:].decode(errors="replace"))
                self.stop_event.set()
                return

    def _read_rust_stderr(self):
        assert self._rust_proc and self._rust_proc.stderr
        for line in self._rust_proc.stderr:
            line = line.strip()
            if line.startswith(b"PROGRESS "):
                try:
                    data = json.loads(line[9:])
                    with self.counter.get_lock():
                        self.counter.value = data["attempts"]
                except (json.JSONDecodeError, KeyError):
                    pass

    def _start_python(self):
        prefix_ranges = _compute_prefix_ranges(self.prefix)
        for _ in range(self.num_workers):
            p = mp.Process(
                target=_worker,
                args=(
                    self.prefix,
                    self.suffix,
                    self.result_queue,
                    self.stop_event,
                    self.counter,
                    self.error_queue,
                    prefix_ranges,
                ),
                daemon=True,
            )
            p.start()
            self.processes.append(p)

    def stop(self):
        self.stop_event.set()
        if self._rust_proc is not None:
            self._rust_proc.terminate()
            try:
                self._rust_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._rust_proc.kill()
            self._rust_proc = None
            self._rust_threads.clear()
        else:
            for p in self.processes:
                p.join(timeout=3)
                if p.is_alive():
                    p.terminate()
            self.processes.clear()

    def get_result(self) -> dict | None:
        try:
            return self.result_queue.get_nowait()
        except queue.Empty:
            return None

    def get_error(self) -> str | None:
        try:
            return self.error_queue.get_nowait()
        except queue.Empty:
            return None

    def get_attempts(self) -> int:
        with self.counter.get_lock():
            return self.counter.value

    def get_elapsed(self) -> float:
        if self.start_time == 0.0:
            return 0.0
        return time.monotonic() - self.start_time

    def is_running(self) -> bool:
        if self.stop_event.is_set():
            return False
        if self._rust_proc is not None:
            return self._rust_proc.poll() is None
        return any(p.is_alive() for p in self.processes)
