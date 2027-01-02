"""One offline, pinned CPU inference for the synthetic Skeptic qualification.

This development tool is outside the application package. It cannot select a
remote endpoint, infer a provider from a profile, request tools, or retry.
Requires Linux x86-64, bubblewrap and the artifacts in the audit instructions.
"""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryFile
import time
from typing import BinaryIO

MODEL = "Qwen3-8B-Q4_K_M.gguf"
BUILD = "llama-b13810"
INPUT_LIMIT = 3072
OUTPUT_LIMIT = 192
DEADLINE_SECONDS = 150
# Only these published files enter the private mount namespace. Keys are
# Ubuntu loader names, values are digests of the regular files in the release.
PIN = {
    MODEL: "d98cdcbd03e17ce47681435b5150e34c1417f50b5c0019dd560e4882c5745785",
    "llama-completion": "3b6bb9bc57d086af53a81d1a54bd1c1adc63b72a4cdc70811b2f5cf2c3d88a8a",
    "llama-tokenize": "bd132e38d9bde45afdcd77e7a2a2780efd8f2e648ab4fab5cd207c1be081ad7e",
    "libllama-completion-impl.so": "0ae6b8fe7173095f7cb01a882a974d50fd622a20ef768e65e4ac43cfdf06b1c6",
    "libllama-common.so.1": "054fa43e57561b811c27ace228aa1098f3c3f5aeef621a3f9ecc52e895142cdc",
    "libllama.so.1": "8a164693781c8725da2cbb9f130b00d36997a10534e72637da8cf0a6277e6cc6",
    "libggml.so.1": "3ea7cba36f5470e63480fd1ee5c41bb6694bda73606eda50ca5a223110076223",
    "libggml-base.so.1": "39be94ed8874fd4a7a46eb5ce59ca47fac1988dc68b9291c957a380929289788",
    "libggml-cpu-haswell.so": "82bfe3d4914cc29d6fc58499359490d58bf3f932c7ef3887a9f928b8d18d2775",
}


class LocalFailure(RuntimeError):
    """No confirmed charge. Never include the prompt, raw output, stderr or host paths."""


@dataclass(frozen=True)
class Metered:
    text: str
    input_tokens: int
    output_tokens: int
    elapsed_ms: int


def _remaining(end: float) -> float:
    seconds = end - time.monotonic()
    if seconds <= 0:
        raise LocalFailure("Local inference deadline elapsed.")
    return seconds


def _identity(stream: BinaryIO) -> tuple[int, int, int, int, int]:
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise LocalFailure("A pinned artifact is missing.")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _files(stack: ExitStack, root: Path) -> dict[str, BinaryIO]:
    streams = {}
    for name, expected in PIN.items():
        path = root / name if name == MODEL else root / BUILD / name
        handle = stack.enter_context(path.open("rb"))
        before = _identity(handle)
        actual = hashlib.sha256()
        while chunk := handle.read(2**20):
            actual.update(chunk)
        if actual.hexdigest() != expected or before != _identity(handle):
            raise LocalFailure("Local artifact verification failed.")
        handle.seek(0)
        streams[name] = handle
    return streams


def _run(files: dict[str, BinaryIO], command: list[str], end: float) -> tuple[bytes, bytes]:
    # Connect only the checked, open descriptors. Neither executable search paths
    # nor model flags come from a mission, chat, profile or workspace.
    args = [
        "/usr/bin/bwrap", "--die-with-parent", "--unshare-all", "--new-session", "--clearenv",
        "--ro-bind", "/usr/lib", "/usr/lib", "--ro-bind", "/usr/lib64", "/usr/lib64",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/runtime",
        "--chdir", "/tmp", "--setenv", "HOME", "/tmp", "--setenv", "LD_LIBRARY_PATH", "/runtime",
        "--setenv", "LC_ALL", "C",
    ]
    for name, handle in files.items():
        handle.seek(0)
        binding = "--ro-bind-data" if name == "question" else "--ro-bind-fd"
        args.extend([binding, str(handle.fileno()), f"/runtime/{name}"])
    args.extend(["--", f"/runtime/{command[0]}", "--offline", "-m", f"/runtime/{MODEL}",
                 "--no-escape", "-f", "/runtime/question", *command[1:]])
    result = subprocess.run(
        args, pass_fds=tuple(f.fileno() for f in files.values()), stdin=subprocess.DEVNULL,
        capture_output=True, env={}, check=False, timeout=_remaining(end),
    )
    if result.returncode or len(result.stdout) > 32_768 or len(result.stderr) > 65_536:
        raise LocalFailure("Local process did not return a bounded result.")
    return result.stdout, result.stderr


def _usage(stderr: bytes, count: int) -> int:
    # This pinned completion executable reports all sampled tokens including
    # the final end marker. The last sampled token is not evaluated again.
    def single(pattern: bytes) -> int:
        matches = re.findall(pattern, stderr)
        if len(matches) != 1:
            raise LocalFailure("Incomplete local usage record.")
        return int(matches[0])

    prompt = single(rb"prompt eval time = [^\n/]+/\s+(\d+) tokens")
    sampled = single(rb"samplers time = [^\n/]+/\s+(\d+) tokens")
    evaluated = single(rb"total time = [^\n/]+/\s+(\d+) tokens")
    if prompt != count or not 0 < count <= INPUT_LIMIT or not 0 < sampled - count <= OUTPUT_LIMIT:
        raise LocalFailure("Local usage exceeds or differs from the authorized input.")
    if sampled - evaluated != 1:
        raise LocalFailure("Incomplete local generation.")
    return sampled - count


def infer(root: Path, prompt: str, grammar: str, *, timeout: float) -> Metered:
    """Count the exact input before sampling. No networking, caches or shared history."""
    start = time.monotonic()
    end = start + min(DEADLINE_SECONDS, timeout)
    _remaining(end)
    if not prompt or prompt.endswith("\n") or len(prompt.encode()) > 16_384:
        raise LocalFailure("Input size or format is invalid.")
    try:
        with ExitStack() as stack:
            files = _files(stack, root)
            question = stack.enter_context(TemporaryFile())
            question.write(prompt.encode())
            question.seek(0)
            files["question"] = question
            signatures = {name: _identity(f) for name, f in files.items()}
            raw, _ = _run(files, ["llama-tokenize", "--ids"], end)
            tokens = json.loads(raw)
            if (not isinstance(tokens, list) or not 0 < len(tokens) <= INPUT_LIMIT
                    or any(type(token) is not int or token < 0 for token in tokens)):
                raise LocalFailure("Input refused before generation.")
            raw, logs = _run(files, [
                "llama-completion", "-ngl", "0", "-t", "5", "-tb", "5", "-c", "4096", "-n", str(OUTPUT_LIMIT),
                "--no-conversation", "--no-display-prompt", "--no-context-shift", "--no-warmup", "--seed", "159",
                "--temp", "0", "--color", "off", "--log-colors", "off", "--perf", "--grammar", grammar,
            ], end)
            count = _usage(logs, len(tokens))
            if signatures != {name: _identity(f) for name, f in files.items()}:
                raise LocalFailure("The local route changed during the review.")
            output = raw.strip()
            suffix = b" [end of text]"
            # A truncated answer can still incur usage. Never accept its prefix.
            text = output.removesuffix(suffix).decode("ascii") if output.endswith(suffix) else ""
            return Metered(text, len(tokens), count, int((time.monotonic() - start) * 1000))
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        raise LocalFailure("Local review failed without a confirmed receipt.") from None
