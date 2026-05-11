import multiprocessing as mp
import os
import queue
import time
import traceback

import base58
import nacl.signing

BASE58_CHARS = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")

MAX_PATTERN_LENGTH = 8


def validate_pattern(text: str) -> bool:
    return 0 < len(text) <= MAX_PATTERN_LENGTH and all(c in BASE58_CHARS for c in text)


def _worker(
    prefix: str,
    suffix: str,
    result_queue: mp.Queue,
    stop_event: mp.Event,
    counter: mp.Value,
    error_queue: mp.Queue,
):
    try:
        prefix_bytes = prefix.encode("ascii") if prefix else b""
        suffix_bytes = suffix.encode("ascii") if suffix else b""
        prefix_len = len(prefix_bytes)
        suffix_len = len(suffix_bytes)
        local_count = 0
        flush_interval = 1000

        while not stop_event.is_set():
            seed = os.urandom(32)
            signing_key = nacl.signing.SigningKey(seed)
            public_bytes = bytes(signing_key.verify_key)
            address_bytes = base58.b58encode(public_bytes)

            local_count += 1

            prefix_ok = not prefix_bytes or address_bytes[:prefix_len] == prefix_bytes
            suffix_ok = not suffix_bytes or address_bytes[-suffix_len:] == suffix_bytes

            if prefix_ok and suffix_ok:
                private_bytes = bytes(signing_key)
                keypair = list(private_bytes + public_bytes)
                with counter.get_lock():
                    counter.value += local_count
                result_queue.put({
                    "address": address_bytes.decode("ascii"),
                    "keypair": keypair,
                })
                stop_event.set()
                return

            if local_count % flush_interval == 0:
                with counter.get_lock():
                    counter.value += local_count
                local_count = 0

    except Exception:
        error_queue.put(traceback.format_exc())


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

    def start(self):
        self.start_time = time.monotonic()
        self.stop_event.clear()
        with self.counter.get_lock():
            self.counter.value = 0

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
                ),
                daemon=True,
            )
            p.start()
            self.processes.append(p)

    def stop(self):
        self.stop_event.set()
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
        return not self.stop_event.is_set() and any(p.is_alive() for p in self.processes)
