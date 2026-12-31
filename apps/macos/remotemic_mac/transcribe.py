"""语音转写：把遥控器录到的 WAV 交给本地 whisper.cpp / whisper 命令。

默认命令模板（可整套换掉）：

    whisper-cli -m {model} -f {wav} -otxt -of {stub} -l zh -nt

占位符：{model} {wav} {stub} {lang}。转写结果优先读 ``{stub}.txt``，
没有就退回命令的 stdout。全部在本机执行，不上传音频。
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple


@dataclass
class TranscribeResult:
    text: str = ""
    error: str = ""
    command: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.text) and not self.error


def _expand(path: str) -> str:
    return os.path.expanduser(path) if path else path


def binary_available(command_template: str) -> Tuple[bool, str]:
    try:
        argv = shlex.split(command_template)
    except ValueError as exc:
        return False, f"命令模板无法解析: {exc}"
    if not argv:
        return False, "命令模板为空"
    if shutil.which(argv[0]) is None:
        return False, f"找不到可执行文件: {argv[0]}"
    return True, ""


def transcribe(
    wav_path: Path,
    command_template: str,
    model_path: str = "",
    language: str = "zh",
    timeout: float = 120.0,
) -> TranscribeResult:
    wav = Path(wav_path)
    if not wav.exists():
        return TranscribeResult(error=f"录音文件不存在: {wav}")

    ok, reason = binary_available(command_template)
    if not ok:
        return TranscribeResult(error=reason, command=command_template)

    with tempfile.TemporaryDirectory(prefix="remotemic-asr-") as tmp:
        stub = str(Path(tmp) / "out")
        replacements = {
            "{model}": _expand(model_path),
            "{wav}": str(wav),
            "{stub}": stub,
            "{lang}": language,
        }
        try:
            raw_argv = shlex.split(command_template)
        except ValueError as exc:
            return TranscribeResult(error=f"命令模板无法解析: {exc}", command=command_template)
        argv = []
        for token in raw_argv:
            for key, value in replacements.items():
                if key in token:
                    token = token.replace(key, value)
            argv.append(token)
        rendered = shlex.join(argv)
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return TranscribeResult(error=f"转写超时（>{timeout:.0f}s）", command=rendered)
        except OSError as exc:
            return TranscribeResult(error=f"无法启动转写命令: {exc}", command=rendered)

        text = ""
        txt_path = Path(stub + ".txt")
        if txt_path.exists():
            text = txt_path.read_text(encoding="utf-8", errors="replace")
        elif completed.stdout:
            text = completed.stdout

        text = " ".join(text.split()).strip()
        if not text and completed.returncode != 0:
            stderr = (completed.stderr or "").strip().splitlines()
            return TranscribeResult(
                error=f"转写失败(exit {completed.returncode}): {stderr[-1] if stderr else '无输出'}",
                command=rendered,
            )
        return TranscribeResult(text=text, command=rendered)


def playback(path: Path) -> bool:
    """可选：用系统 afplay 回放最近一次录音（自查用）。"""

    if not Path(path).exists() or shutil.which("afplay") is None:
        return False
    try:
        subprocess.Popen(["afplay", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def whisper_cpp_installed() -> bool:
    for name in ("whisper-cli", "whisper", "main"):
        if shutil.which(name):
            return True
    return False


def install_hint() -> str:
    return (
        "未检测到本地转写程序。macOS 上推荐：\n"
        "  brew install whisper-cpp\n"
        "  mkdir -p ~/models && \\\n"
        "  curl -L -o ~/models/ggml-base.bin \\\n"
        "    https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin\n"
        "然后在配置里把 voice.transcribe 设为 true，"
        "transcribe_model 指向 ~/models/ggml-base.bin。"
    )


def model_exists(path: str) -> bool:
    return bool(path) and Path(_expand(path)).exists()
