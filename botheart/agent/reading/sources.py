"""阅读子系统：限定目录的用户自备原文读取。

职责边界：

- 只做「读某个作品目录下的直接子文件」这一件事：不联网、不调模型、不写库、不改配置；
- 只认 ``root/<work_id>/*.txt``（直接子文件，不递归），其余扩展名与子目录静默忽略；
- 切段复用 ``text.split_passages``，本模块不另写一套切分/截断约定。

错误只有两类，都携带中文理由供接口直接展示：

- ``LocalSourceError``（``ValueError`` 子类）：作品 id 非法、路径逃逸、编码不是 UTF-8、
  超过大小上限。接口层映射为 **422**。
- ``LocalSourceNotFound``（``LocalSourceError`` 子类）：目录不存在、没有 ``.txt``、
  或所有文件都没有可导入的文本。接口层映射为 **404**。它是前者的子类，
  调用方只捕获基类时也不会漏掉它。

安全边界（都必须显式拒绝，不做截断或静默跳过）：

- ``work_id`` 必须是单段名称：空值、``.``/``..``、含 ``/`` 或 ``\\``、绝对路径、
  Windows 盘符一律拒绝；
- ``work_id`` 目录与每个文件都按 ``resolve()`` 解析后校验仍在根目录内，
  且不能等于根目录本身；逃出根目录的符号链接一律拒绝；
- ``st_nlink > 1`` 的文件（hardlink）拒绝：hardlink 的另一个名字无法通过路径校验，
  无法确认它只存在于本目录内；
- 单文件与合计都有硬上限，超限报错而不是截断；大小以 ``open`` 后 ``fstat`` 的真实值
  和限长读回的真实字节数为准，不信任读前的 ``stat()``；
- 目录读写失败（ACL/IO）统一包成 ``LocalSourceError``，不让原始 ``OSError`` 冒成 500。
"""
from __future__ import annotations

import os
import stat
from pathlib import Path, PureWindowsPath

from botheart.agent.reading.text import split_passages

# 单文件上限：1 MiB（含恰好等于）
MAX_FILE_BYTES = 1024 * 1024
# 一轮导入的合计上限：5 MiB（含恰好等于）
MAX_TOTAL_BYTES = 5 * 1024 * 1024
# 单段目标宽度：先按空行分段，过长的段再硬切；最终入库宽度仍由 ingest 的
# ``reading_quote_max_chars × 4`` 统一决定，这里只控制「一个文件切成几段」。
PASSAGE_MAX_CHARS = 1200
# 单轮本地导入送模型的段数上限（即模型调用次数上限）：超过整轮拒绝，不截断。
# 5 MiB 原文经默认宽度切分约 4370 段，全部串行调模型会拖死一个 HTTP 请求。
MAX_LOCAL_PASSAGES = 200
# 唯一接受的扩展名（区分大小写：``.TXT`` 不读）
SOURCE_SUFFIX = ".txt"

# 路径分隔符与空字节：出现任何一个都不可能是单段目录名
_FORBIDDEN_IN_ID = ("/", "\\", "\x00")

# UTF-8 解码：``utf-8-sig`` 只多做一件事——容忍文件头的 BOM，非法字节序列照旧报错
_ENCODING = "utf-8-sig"


class LocalSourceError(ValueError):
    """本地原文目录不合法；``str(exc)`` 是给用户看的中文理由。"""


class LocalSourceNotFound(LocalSourceError):
    """目录/文件不存在或没有可导入的文本（调用方映射 404）。"""


def check_work_id(work_id: str) -> str:
    """校验 ``work_id`` 是否为安全的单段目录名，返回原值。

    Raises:
        LocalSourceError: 空值、含路径分隔符/空字节、``.``/``..``、绝对路径或盘符路径。
    """
    if not isinstance(work_id, str):
        raise LocalSourceError(f"作品 id 必须是字符串，收到 {type(work_id).__name__}")
    if work_id != work_id.strip():
        raise LocalSourceError(f"作品 id 首尾不能有空白：{work_id!r}")
    if not work_id:
        raise LocalSourceError("作品 id 不能为空")
    if work_id in (".", ".."):
        raise LocalSourceError(f"作品 id 不能是 {work_id!r}")
    if any(char in work_id for char in _FORBIDDEN_IN_ID):
        raise LocalSourceError(f"作品 id 不能包含路径分隔符或空字节：{work_id!r}")

    # 用 Windows 口径判断盘符：``C:foo`` 在 POSIX 上不是绝对路径，但在 Windows 上会
    # 解析到别处；两个平台的规则都过一遍才是安全的。
    windows = PureWindowsPath(work_id)
    if windows.drive or windows.root or len(windows.parts) != 1:
        raise LocalSourceError(f"作品 id 必须是单段目录名，不能是绝对路径或盘符路径：{work_id!r}")
    if Path(work_id).is_absolute() or Path(work_id).name != work_id:
        raise LocalSourceError(f"作品 id 必须是单段目录名：{work_id!r}")
    return work_id


def _resolve_within(base: Path, target: Path) -> Path:
    """``target.resolve()`` 后必须仍在 ``base.resolve()`` 之内且不等于它，否则拒绝。

    ``resolve()`` 会访问文件系统（解析 reparse point / 检查可访问性），因此把
    ``OSError`` 一并包成 ``LocalSourceError``：ACL 拒绝时接口应回 422，不是 500。
    """
    try:
        base_resolved = base.resolve()
        resolved = target.resolve()
    except OSError as exc:
        raise LocalSourceError(f"无法解析路径 {target.name!r} 的真实位置：{exc}") from exc
    if resolved == base_resolved:
        raise LocalSourceError(
            f"路径 {target.name!r} 解析后等于原文根目录本身，已拒绝导入"
        )
    if not resolved.is_relative_to(base_resolved):
        raise LocalSourceError(
            f"路径 {target.name!r} 解析后落到原文根目录之外，已拒绝导入"
        )
    return resolved


def _iterdir(directory: Path) -> list[Path]:
    """列目录；ACL/IO 失败包成 ``LocalSourceError``（消息只带目录名，不带绝对路径）。"""
    try:
        return list(directory.iterdir())
    except OSError as exc:
        raise LocalSourceError(f"无法读取原文目录 {directory.name!r}：{exc}") from exc


def local_source_files(root: Path, work_id: str) -> list[Path]:
    """列出 ``root/<work_id>`` 的直接子 ``.txt`` 文件，按文件名稳定排序。

    只列文件，不递归、不读其他扩展名。符号链接按解析后的真实路径校验是否仍在
    ``root`` 内；hardlink（链接数 > 1）一律拒绝，因为它的另一个名字无法校验。

    Raises:
        LocalSourceError: 作品 id 非法、目录或文件解析后逃出 ``root``、存在 hardlink。
        LocalSourceNotFound: 目录不存在，或目录里没有任何 ``.txt`` 文件。
    """
    name = check_work_id(work_id)
    base = Path(root)
    work_dir = _resolve_within(base, base / name)
    try:
        info = work_dir.stat()
    except FileNotFoundError:
        # 404 detail 只给作品 id，不回传解析后的绝对路径
        raise LocalSourceNotFound(f"原文目录不存在：{work_id}") from None
    except OSError as exc:
        raise LocalSourceError(f"无法读取原文目录 {work_id!r}：{exc}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise LocalSourceNotFound(f"原文目录不存在：{work_id}")

    files: list[Path] = []
    for entry in _iterdir(work_dir):
        if not entry.name.endswith(SOURCE_SUFFIX):
            continue
        # 目录名以 .txt 结尾也不算文件；``is_file`` 跟随符号链接，逃逸在下面再拦一次
        try:
            is_file = entry.is_file()
        except OSError as exc:
            raise LocalSourceError(f"无法读取文件 {entry.name!r} 的状态：{exc}") from exc
        if not is_file:
            continue
        resolved = _resolve_within(base, entry)
        try:
            links = resolved.stat().st_nlink
        except OSError as exc:
            raise LocalSourceError(f"无法读取文件 {entry.name!r} 的状态：{exc}") from exc
        if links > 1:
            raise LocalSourceError(
                f"文件 {entry.name} 存在多处硬链接（链接数 {links}），"
                "无法确认它只位于原文目录内，已拒绝导入"
            )
        files.append(entry)
    files.sort(key=lambda item: item.name)
    if not files:
        raise LocalSourceNotFound(
            f"原文目录 {work_id} 里没有可导入的 .txt 文件（只读直接子文件，不递归）"
        )
    return files


def _read_checked(path: Path, *, total_so_far: int) -> bytes:
    """打开文件后按真实状态与限长读字节，单文件/合计上限都在读后复核。

    不信任读前的 ``stat()``：只有 ``open`` 之后 ``fstat`` 的 ``st_size`` 和限长读回的
    实际字节数才算数。超限一律抛错，不截断；读取量最多 ``上限 + 1`` 字节。
    """
    try:
        handle = path.open("rb")
    except OSError as exc:
        raise LocalSourceError(f"无法打开文件 {path.name!r}：{exc}") from exc
    with handle:
        try:
            info = os.fstat(handle.fileno())
        except OSError as exc:
            raise LocalSourceError(f"无法读取文件 {path.name!r} 的状态：{exc}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise LocalSourceError(f"{path.name!r} 不是普通文件，已拒绝导入")
        if info.st_nlink > 1:
            raise LocalSourceError(
                f"文件 {path.name} 存在多处硬链接（链接数 {info.st_nlink}），"
                "无法确认它只位于原文目录内，已拒绝导入"
            )
        if info.st_size > MAX_FILE_BYTES:
            raise LocalSourceError(
                f"文件 {path.name} 有 {info.st_size} 字节，超过单文件上限 "
                f"{MAX_FILE_BYTES} 字节（1 MiB），请拆分后再导入（不做截断导入）"
            )
        if total_so_far + info.st_size > MAX_TOTAL_BYTES:
            raise LocalSourceError(
                f"文件合计 {total_so_far + info.st_size} 字节，超过单轮上限 "
                f"{MAX_TOTAL_BYTES} 字节（5 MiB），请减少文件后再导入（不做截断导入）"
            )

        # 读前再算一次真实可读上限：stat 与打开之间文件可能变大，读回字节数超限即拒绝
        limit = min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - total_so_far)
        try:
            data = handle.read(limit + 1)
        except OSError as exc:
            raise LocalSourceError(f"无法读取文件 {path.name!r}：{exc}") from exc
        if len(data) > limit:
            if limit == MAX_FILE_BYTES:
                raise LocalSourceError(
                    f"文件 {path.name} 读取时已超过单文件上限 {MAX_FILE_BYTES} 字节"
                    "（1 MiB），请拆分后再导入（不做截断导入）"
                )
            raise LocalSourceError(
                f"文件合计超过单轮上限 {MAX_TOTAL_BYTES} 字节（5 MiB），"
                "请减少文件后再导入（不做截断导入）"
            )
        return data


def _load(root: Path, work_id: str) -> tuple[list[Path], list[str]]:
    """读取全部文件并切段，返回（按名排序的文件、段落列表）。"""
    files = local_source_files(root, work_id)

    passages: list[str] = []
    total = 0
    for path in files:
        raw = _read_checked(path, total_so_far=total)
        total += len(raw)
        try:
            text = raw.decode(_ENCODING)
        except UnicodeDecodeError as exc:
            raise LocalSourceError(
                f"文件 {path.name} 不是 UTF-8 编码（第 {exc.start} 字节起无法解码：{exc.reason}），"
                "请另存为 UTF-8 后再导入"
            ) from exc
        passages.extend(split_passages(text, max_chars=PASSAGE_MAX_CHARS))

    if not passages:
        raise LocalSourceNotFound(
            f"原文目录里的 .txt 文件都是空的（或只有空白），没有可导入的段落"
        )
    return files, passages


def load_local_passages(root: Path, work_id: str) -> list[str]:
    """读取 ``root/<work_id>/*.txt`` 并切段，返回按文件名顺序拼接的段落列表。

    Args:
        root: 用户自备原文根目录（通常是 ``settings.reading_path``）。
        work_id: 书目 id，必须是单段目录名。

    Returns:
        段落列表；每个文件内部按空行分段，过长段落按 ``PASSAGE_MAX_CHARS`` 硬切。

    Raises:
        LocalSourceError: 作品 id/路径/编码/大小不合法。
        LocalSourceNotFound: 目录不存在、没有 ``.txt`` 或内容全空。
    """
    return _load(root, work_id)[1]


def load_local_passages_with_sources(root: Path, work_id: str) -> tuple[list[str], list[str]]:
    """同 :func:`load_local_passages`，额外返回按同序排列的来源文件名。

    只列一次目录：段落数与来源文件名来自同一次读取，不会因两次扫描之间文件变化而不一致。
    """
    files, passages = _load(root, work_id)
    return passages, [path.name for path in files]
