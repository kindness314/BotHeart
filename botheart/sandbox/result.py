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


def _sniff_safe_image_mime(head: bytes) -> str:
    """魔数核验安全位图格式（拒绝 SVG/HTML/脚本伪装为 image/*）。"""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and len(head) >= 12 and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM"):
        return "image/bmp"
    return ""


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
    if mime.lower().startswith("image/"):
        sniffed = _sniff_safe_image_mime(raw[:16])
        mime = sniffed or "application/octet-stream"
    return {"name": name, "b64": encoded, "mime": mime}, len(raw)
