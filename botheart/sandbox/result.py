"""沙盒执行结果；独立于宿主运行环境。"""
import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass

_MIME = re.compile(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+", re.ASCII)


@dataclass
class SandboxResult:
    ok: bool
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    files: list[dict] | None = None
    infra_error: bool = False


def validate_outputs(data, *, max_bytes: int) -> dict:
    if not isinstance(data, dict) or type(data.get("ok")) is not bool:
        raise ValueError("执行服务结果非法")
    outputs = {}
    for key in ("stdout", "stderr", "error"):
        value = data.get(key)
        if key == "error" and value is None:
            outputs[key] = None
            continue
        if not isinstance(value, str) or len(value.encode("utf-8")) > max_bytes:
            raise ValueError("执行服务输出非法或超限")
        outputs[key] = value
    return outputs


def validate_file(name, encoded, mime, *, max_bytes: int, fallback_mime: bool = False) -> tuple[dict, int]:
    if (not isinstance(name, str) or not name or name in (".", "..")
            or len(name.encode("utf-8")) > 255 or name != name.strip()
            or any(c in name for c in ("/", "\\", ":"))
            or any(unicodedata.category(c).startswith("C") for c in name)):
        raise ValueError("执行服务文件名非法")
    if not isinstance(mime, str) or len(mime) > 127 or _MIME.fullmatch(mime) is None:
        if not fallback_mime:
            raise ValueError("执行服务文件 MIME 非法")
        mime = "application/octet-stream"
    if not isinstance(encoded, str) or len(encoded) > (max_bytes + 2) // 3 * 4:
        raise ValueError("执行服务文件编码超限")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("执行服务文件编码非法") from exc
    if len(raw) > max_bytes:
        raise ValueError("执行服务文件大小超限")
    if base64.b64encode(raw).decode("ascii") != encoded:
        raise ValueError("执行服务文件编码非标准")
    return {"name": name, "b64": encoded, "mime": mime}, len(raw)
