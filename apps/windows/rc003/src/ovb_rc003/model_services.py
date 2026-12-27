"""Single-attempt model calls. Never follow redirects or log bodies, URLs or keys."""
from __future__ import annotations

import io
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave

from . import model_credentials, model_voice
from .audio_playback import SOURCE_SAMPLE_RATE_HZ

ENDPOINTS = {
    "deep_asr": ("https://api.deepseek.com/v1", ""),
    "silicon": ("https://api.siliconflow.cn/v1", "FunAudioLLM/SenseVoiceSmall"),
    "deep": ("https://api.deepseek.com/v1", "deepseek-flash"),
    "aliyun": ("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus"),
}
MAX_RESULT = 1024 * 1024
REWRITE_SECONDS = 25
SPEECH_SECONDS = 90


class ServiceError(Exception):
    """Only fixed, user-safe information may leave this module."""


def endpoint(key, url="", model=""):
    if key not in ("custom", "aliyun"):
        return ENDPOINTS[key]
    url = url.strip().rstrip("/")
    model = model.strip()
    if key == "aliyun":
        url = url or ENDPOINTS[key][0]
        model = model or ENDPOINTS[key][1]
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or "\\" in url or any(c.isspace() for c in url)
            or not url.isascii() or not model or not model.isprintable()
            or (key == "aliyun" and not parsed.hostname.endswith(".aliyuncs.com"))):
        raise ValueError("invalid service")
    if parsed.port == 0:
        raise ValueError("invalid port")
    return url, model


def configure(key, url, model, token, previous):
    url, model = endpoint(key, url, model)
    if token:
        secret = model_credentials.protect(token, key + "|" + url)
    elif url == previous.get("url") and previous.get("secret"):
        secret = previous["secret"]
    else:
        raise ValueError("missing key")
    return dict(url=url, model=model, secret=secret)


def _access(options, key):
    service = options["services"].get(key, {})
    url, model = endpoint(key, service.get("url", ""), service.get("model", ""))
    secret = model_credentials.restore(service["secret"], key + "|" + url)
    return url, model, secret


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _request(url, *, token="", data=None, content_type="application/json", timeout=15):
    headers = {"Accept": "application/json", "User-Agent": "RemoteMic"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if data is not None:
        headers["Content-Type"] = content_type
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False).encode()
    try:
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as response:
            raw = response.read(MAX_RESULT + 1)
        if len(raw) > MAX_RESULT:
            raise ServiceError("返回内容过长")
        body = json.loads(raw)
        if not isinstance(body, dict) or body.get("error"):
            raise ServiceError("服务返回异常")
        return body
    except urllib.error.HTTPError as exc:
        exc.close()
        raise ServiceError({401: "密钥无效", 403: "无访问权限", 429: "请求受限",
                            402: "余额不足", 404: "请检查地址或模型"}.get(exc.code, "服务请求失败")) from None
    except (ValueError, OSError):
        raise ServiceError("连接失败或超时") from None


def check(options, key):
    url, _, token = _access(options, key)
    # Connectivity test only; never submit a paid sample or real data.
    body = _request(url + "/models", token=token, timeout=8)
    if not isinstance(body.get("data"), list):
        raise ServiceError("列表不可用")


def transcribe(options, samples):
    key = options["speech"]
    url, model, token = _access(options, key)
    audio = io.BytesIO()
    with wave.open(audio, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(SOURCE_SAMPLE_RATE_HZ)
        f.writeframes(samples.tobytes())
    boundary = secrets.token_hex(18)
    body = bytearray()
    if model:
        body.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n'
                     f'{model}\r\n').encode())
    body.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                 'filename="speech.wav"\r\nContent-Type: audio/wav\r\n\r\n').encode())
    body.extend(audio.getvalue())
    body.extend(f"\r\n--{boundary}--\r\n".encode())
    route = "/tools/asr" if key == "deep_asr" else "/audio/transcriptions"
    result = _request(url + route, data=bytes(body), token=token,
                      content_type="multipart/form-data; boundary=" + boundary, timeout=SPEECH_SECONDS)
    if not isinstance(result.get("text"), str):
        raise ServiceError("识别结果异常")
    return result["text"].strip()


def rewrite(options, text, *, root=None, cancel=None):
    key = options["polish"]
    prompt = model_voice.prompt_for(options)
    if options["words"]:
        prompt += "\n\n以下词条仅供核对写法，按需使用：\n" + "\n".join(options["words"])
    args = {"messages": [{"role": "system", "content": prompt}, {"role": "user", "content": text}],
            "stream": False}
    if key == model_voice.LOCAL_POLISH:
        from . import local_polish
        if root is None or cancel is None:
            raise ServiceError("缺少本地润色组件")
        output = local_polish.rewrite(root, args["messages"], cancel, REWRITE_SECONDS)
    else:
        url, args["model"], token = _access(options, key)
        if key == "deep":
            args["thinking"] = {"type": "disabled"}
        elif key == "aliyun":
            args["enable_thinking"] = False
        result = _request(url + "/chat/completions", token=token, data=args, timeout=REWRITE_SECONDS)
        choice = result["choices"][0]
        if choice.get("finish_reason") not in ("stop", None):
            raise ServiceError("润色未完成")
        output = choice["message"]["content"]
    if not isinstance(output, str) or not output.strip() or "\0" in output:
        raise ServiceError("润色结果为空")
    output.encode("utf-8")
    return output.strip()


def run(call, cancel, seconds):
    """A late network result never re-enters the recording or input path."""
    done = threading.Event()
    result = []
    def task():
        try:
            if not cancel.is_set():
                result.append(call())
        except ServiceError as exc:
            result.append(exc)
        except Exception:
            result.append(ServiceError("服务调用失败"))
        finally:
            done.set()

    deadline = time.monotonic() + seconds
    threading.Thread(target=task, name="VoiceService", daemon=True).start()
    while not done.wait(.05):
        if cancel.is_set() or time.monotonic() >= deadline:
            raise ServiceError("请求已取消或超时")
    if not result or cancel.is_set() or time.monotonic() >= deadline:
        raise ServiceError("请求已取消或超时")
    if isinstance(result[0], ServiceError):
        raise result[0]
    return result[0]
