"""
ripgrep (rg) 二进制的发现、下载、缓存和执行模块。

核心原则：让 rg 去碰文件系统，Python 只处理结果。
"""

import asyncio
import contextlib
import logging
import os
import platform
import shutil
import sys
from dataclasses import dataclass
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)


class RipgrepFailureCode(str, Enum):
    """搜索后端的稳定分类，使调用方不必解析进程诊断文本。"""

    MULTILINE_REQUIRED = "multiline_required"
    INVALID_TYPE = "invalid_type"
    INVALID_PATTERN = "invalid_pattern"
    INVALID_GLOB = "invalid_glob"
    INVALID_INPUT = "invalid_input"
    PATH_NOT_FOUND = "path_not_found"
    PERMISSION_DENIED = "permission_denied"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    EXECUTION_FAILED = "execution_failed"


_FAILURE_MESSAGES: dict[RipgrepFailureCode, tuple[str, str, str | None]] = {
    RipgrepFailureCode.MULTILINE_REQUIRED: (
        "The pattern requires multiline matching.", "Set multiline=true, or use a single-line pattern.", "pattern"),
    RipgrepFailureCode.INVALID_TYPE: (
        "Invalid file type filter.", 'Use a supported type, omit type, or pass JSON null (not the string "null").', "type"),
    RipgrepFailureCode.INVALID_PATTERN: (
        "Invalid regular expression.", "Correct the pattern using ripgrep regex syntax; escape metacharacters when matching literal text.", "pattern"),
    RipgrepFailureCode.INVALID_GLOB: (
        "Invalid glob pattern.", "Correct the glob syntax and retry.", "glob"),
    RipgrepFailureCode.INVALID_INPUT: (
        "Invalid search arguments.", "Check the search arguments for unsupported values or embedded NUL characters.", None),
    RipgrepFailureCode.PATH_NOT_FOUND: (
        "Search path not found.", "Choose an existing file or directory and retry.", None),
    RipgrepFailureCode.PERMISSION_DENIED: (
        "Search access was denied.", "Choose a permitted search scope; do not bypass access restrictions.", None),
    RipgrepFailureCode.TIMEOUT: (
        "Search timed out.", "Narrow the search scope or simplify the pattern before retrying.", None),
    RipgrepFailureCode.UNAVAILABLE: (
        "The search backend is unavailable.", "Install ripgrep or check its configured executable path, then retry.", None),
    RipgrepFailureCode.EXECUTION_FAILED: (
        "Search could not be completed.", "Check the search scope; inspect the application log if the problem persists.", None),
}


@dataclass(frozen=True)
class RipgrepFailure:
    """给工具的安全错误描述；原始 stderr 和异常仅记录到日志。

    Attributes:
        code: 稳定分类码。
        message: 不包含底层诊断的简洁原因。
        hint: 调用者可以采取的纠正动作。
        field: 可纠正的工具字段（执行后端通用失败时为 None）。
    """

    code: RipgrepFailureCode
    message: str
    hint: str
    field: str | None = None

    @classmethod
    def for_code(cls, code: RipgrepFailureCode) -> "RipgrepFailure":
        """从统一目录构造安全诊断，不把外部 stderr 插值到工具结果。"""
        message, hint, field = _FAILURE_MESSAGES[code]
        return cls(code, message, hint, field)

    def as_dict(self, *, field: str | None = None) -> dict[str, Any]:
        """返回可公开的结构化数据，不携带内部堆栈或命令执行细节。"""
        return {"code": self.code.value, "message": self.message, "hint": self.hint,
                "field": field or self.field, "recoverable": True}

    def render(self, *, field: str | None = None) -> str:
        """渲染发给模型的错误码、原因与下一步；工具状态仍由 is_error 表示。"""
        target = field or self.field
        prefix = f"{target}: " if target else ""
        return f"[{self.code.value}] {prefix}{self.message}\nNext: {self.hint}"


class RipgrepNotFoundError(Exception):
    """rg 不可用时抛出"""


class RipgrepError(Exception):
    """底层执行失败，保留原诊断供日志使用，分类码用于工具边界转换。"""

    def __init__(self, diagnostic: str, *, code: RipgrepFailureCode = RipgrepFailureCode.EXECUTION_FAILED) -> None:
        self.code = code
        super().__init__(diagnostic)

# 平台映射表：平台键 -> (rg 目标三元组, 归档格式)
PLATFORM_MAP = {
    "x64-win32": ("x86_64-pc-windows-msvc", "zip"),
    "arm64-win32": ("aarch64-pc-windows-msvc", "zip"),
    "x64-darwin": ("x86_64-apple-darwin", "tar.gz"),
    "arm64-darwin": ("aarch64-apple-darwin", "tar.gz"),
    "x64-linux": ("x86_64-unknown-linux-musl", "tar.gz"),
    "arm64-linux": ("aarch64-unknown-linux-gnu", "tar.gz"),
}


def get_platform_key() -> str:
    """
    获取当前平台的键名。

    Returns:
        平台键，如 "x64-win32"、"arm64-darwin"
    """
    machine = platform.machine().lower()
    plat = sys.platform

    # 标准化架构名称
    if machine in ("x86_64", "amd64"):
        arch = "x64"
    elif machine in ("aarch64", "arm64"):
        arch = "arm64"
    else:
        arch = machine

    return f"{arch}-{plat}"


def get_rg_binary_name(platform_key: str) -> str:
    """
    获取 rg 二进制文件名。

    Args:
        platform_key: 平台键

    Returns:
        二进制文件名，Windows 上为 "rg.exe"，其他为 "rg"
    """
    if platform_key.endswith("-win32"):
        return "rg.exe"
    return "rg"


def get_cache_dir() -> str:
    """
    获取 rg 缓存目录路径。

    Returns:
        缓存目录路径：~/.illusion/ripgrep/
    """
    from illusion.config.paths import get_config_dir

    return str(get_config_dir() / "ripgrep")


def find_rg_path() -> str:
    """
    查找 rg 二进制路径。

    优先级：
    1. 环境变量 ILLUSION_RIPGREP_PATH
    2. 本地缓存 ~/.illusion/ripgrep/rg
    3. 系统 PATH

    Returns:
        rg 二进制路径

    Raises:
        RipgrepNotFoundError: rg 不可用时
    """
    # 1. 检查环境变量
    env_path = os.environ.get("ILLUSION_RIPGREP_PATH")
    if env_path and os.path.exists(env_path):
        return env_path

    # 2. 检查本地缓存
    cache_dir = get_cache_dir()
    platform_key = get_platform_key()
    binary_name = get_rg_binary_name(platform_key)
    cache_path = os.path.join(cache_dir, binary_name)
    if os.path.exists(cache_path):
        return cache_path

    # 3. 检查系统 PATH
    system_path = shutil.which("rg")
    if system_path:
        return system_path

    # 4. 以上均不可用
    raise RipgrepNotFoundError(
        "ripgrep (rg) 不可用。请手动安装 rg 或设置环境变量 ILLUSION_RIPGREP_PATH。"
        "下载地址：https://github.com/BurntSushi/ripgrep/releases"
    )


# GitHub Releases 下载地址模板
RG_DOWNLOAD_URL = "https://github.com/BurntSushi/ripgrep/releases/download/14.1.1/{archive}"


def extract_zip(zip_path: str, extract_dir: str) -> None:
    """
    解压 ZIP 文件到指定目录。

    Args:
        zip_path: ZIP 文件路径
        extract_dir: 解压目标目录
    """
    import zipfile
    with zipfile.ZipFile(zip_path, "r") as zf:
        # 查找 rg.exe 文件
        for name in zf.namelist():
            if name.endswith("rg.exe"):
                # 提取到目标目录
                zf.extract(name, extract_dir)
                # 移动到目标目录根目录
                extracted = os.path.join(extract_dir, name)
                target = os.path.join(extract_dir, "rg.exe")
                if extracted != target:
                    os.rename(extracted, target)
                break


def extract_tar(tar_path: str, extract_dir: str) -> None:
    """
    解压 TAR.GZ 文件到指定目录。

    Args:
        tar_path: TAR.GZ 文件路径
        extract_dir: 解压目标目录
    """
    import tarfile
    with tarfile.open(tar_path, "r:gz") as tf:
        # 查找 rg 文件
        for member in tf.getmembers():
            if member.name.endswith("/rg") or member.name == "rg":
                # 提取到目标目录；3.12+ 需显式过滤以消除
                # "Python 3.14 will filter extracted tar archives" 弃用警告
                if sys.version_info >= (3, 12):
                    tf.extract(member, extract_dir, filter="data")
                else:
                    tf.extract(member, extract_dir)
                # 移动到目标目录根目录
                extracted = os.path.join(extract_dir, member.name)
                target = os.path.join(extract_dir, "rg")
                if extracted != target:
                    os.rename(extracted, target)
                break


def download_rg() -> str:
    """
    下载 rg 二进制到缓存目录。

    Returns:
        下载后的 rg 二进制路径

    Raises:
        RipgrepNotFoundError: 下载失败时
    """
    import tempfile
    import urllib.request

    platform_key = get_platform_key()
    if platform_key not in PLATFORM_MAP:
        raise RipgrepNotFoundError(f"不支持的平台: {platform_key}")

    target_triple, archive_format = PLATFORM_MAP[platform_key]
    binary_name = get_rg_binary_name(platform_key)
    cache_dir = get_cache_dir()

    # 创建缓存目录
    os.makedirs(cache_dir, exist_ok=True)

    # 构建下载 URL
    if archive_format == "zip":
        archive_name = f"ripgrep-14.1.1-{target_triple}.zip"
    else:
        archive_name = f"ripgrep-14.1.1-{target_triple}.tar.gz"
    url = RG_DOWNLOAD_URL.format(archive=archive_name)

    # 下载文件
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=f".{archive_format}") as tmp:
            tmp_path = tmp.name
            urllib.request.urlretrieve(url, tmp_path)
    except OSError as e:
        raise RipgrepNotFoundError(f"下载 rg 失败: {e}")

    try:
        # 解压文件
        if archive_format == "zip":
            extract_zip(tmp_path, cache_dir)
        else:
            extract_tar(tmp_path, cache_dir)

        # 设置权限（非 Windows）
        rg_path = os.path.join(cache_dir, binary_name)
        if sys.platform != "win32":
            os.chmod(rg_path, 0o755)

        return rg_path
    finally:
        # 清理临时文件
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


async def ensure_ripgrep() -> str:
    """
    确保 rg 可用，返回二进制路径。

    优先级：env > cache > PATH > download

    Returns:
        rg 二进制路径

    Raises:
        RipgrepNotFoundError: rg 不可用时
    """
    try:
        # 委托给线程池避免阻塞事件循环（find_rg_path 会做多次 os.path.exists / shutil.which）
        return await asyncio.to_thread(find_rg_path)
    except RipgrepNotFoundError:
        # 尝试下载（涉及网络与磁盘解压，必须放线程池中执行）
        return await asyncio.to_thread(download_rg)


async def run_rg(args: list[str], cwd: str | None = None,
                 timeout: float = 20.0) -> tuple[str, str, int]:
    """
    执行 rg 命令。

    Args:
        args: rg 命令行参数
        cwd: 工作目录
        timeout: 超时时间（秒）

    Returns:
        (stdout, stderr, returncode) 元组

    Raises:
        RipgrepError: 执行失败或超时时
    """
    import subprocess

    rg_path = await ensure_ripgrep()

    # 构建完整命令
    cmd = [rg_path] + args

    try:
        # 创建子进程
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,  # 防止 Windows 上的句柄继承死锁
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            # Windows 特殊处理
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )

        # 等待完成，带超时
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )
        except TimeoutError:
            # 双重终止机制：先优雅终止，再强制杀死
            try:
                process.terminate()
            except (ProcessLookupError, OSError):
                pass  # 进程已退出
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except (TimeoutError, ProcessLookupError, OSError):
                # 优雅终止超时或失败，强制杀死
                try:
                    process.kill()
                except (ProcessLookupError, OSError):
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=3)
                except (TimeoutError, ProcessLookupError, OSError):
                    pass  # 最终兜底，放弃等待
            raise RipgrepError(f"rg 执行超时（{timeout}秒）", code=RipgrepFailureCode.TIMEOUT)
        except asyncio.CancelledError:
            try:
                process.kill()
            except (ProcessLookupError, OSError):
                pass
            with contextlib.suppress(Exception):
                await process.wait()
            raise

        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        return stdout, stderr, process.returncode if process.returncode is not None else 1

    except RipgrepError:
        raise
    except OSError as e:
        code = (RipgrepFailureCode.PERMISSION_DENIED if isinstance(e, PermissionError) else
                RipgrepFailureCode.PATH_NOT_FOUND if isinstance(e, FileNotFoundError) else
                RipgrepFailureCode.EXECUTION_FAILED)
        raise RipgrepError(f"rg 执行失败: {e}", code=code) from e


def _classify_rg_failure(stderr: str) -> RipgrepFailureCode:
    """按 rg 的诊断分类，不使用 Python 正则校验或重写用户搜索模式。"""
    lowered = stderr.lower()
    signatures = (
        ('the literal "\\n" is not allowed', RipgrepFailureCode.MULTILINE_REQUIRED),
        ("unrecognized file type:", RipgrepFailureCode.INVALID_TYPE),
        ("regex parse error:", RipgrepFailureCode.INVALID_PATTERN),
        ("error parsing glob", RipgrepFailureCode.INVALID_GLOB),
        ("permission denied", RipgrepFailureCode.PERMISSION_DENIED),
        ("access is denied", RipgrepFailureCode.PERMISSION_DENIED),
        ("no such file or directory", RipgrepFailureCode.PATH_NOT_FOUND),
        ("cannot find the", RipgrepFailureCode.PATH_NOT_FOUND),
    )
    return next((code for marker, code in signatures if marker in lowered), RipgrepFailureCode.EXECUTION_FAILED)


async def run_rg_checked(
    args: list[str], cwd: str | None = None, timeout: float = 20.0,
) -> tuple[str | None, RipgrepFailure | None]:
    """运行 rg 并将失败转为安全诊断；取消仍向调用方传播。

    成功返回 (stdout, None)，退出码 1 为成功的空搜索；其它失败返回
    (None, failure)。原始异常及 stderr 只进入内部日志，不透传到模型/界面。

    Args:
        args: rg 命令参数列表，模式与路径由调用方明确分隔。
        cwd: 本次搜索的真实执行目录。
        timeout: 进程执行预算（秒）。

    Returns:
        (stdout, None): 成功；无匹配时 stdout 为空字符串。
        (None, failure): 安全的错误码、字段、原因与纠正动作。

    Raises:
        asyncio.CancelledError: 调用者取消时终止搜索并继续传播取消信号。
    """
    try:
        stdout, stderr, returncode = await run_rg(args, cwd=cwd, timeout=timeout)
    except RipgrepError as exc:
        logger.debug("ripgrep execution failed: %s", exc, exc_info=True)
        return None, RipgrepFailure.for_code(exc.code)
    except RipgrepNotFoundError:
        logger.debug("ripgrep unavailable", exc_info=True)
        return None, RipgrepFailure.for_code(RipgrepFailureCode.UNAVAILABLE)
    except (OSError, ValueError) as exc:
        logger.debug("ripgrep invocation failed", exc_info=True)
        code = (RipgrepFailureCode.PERMISSION_DENIED if isinstance(exc, PermissionError) else
                RipgrepFailureCode.PATH_NOT_FOUND if isinstance(exc, FileNotFoundError) else
                RipgrepFailureCode.INVALID_INPUT if isinstance(exc, ValueError) else
                RipgrepFailureCode.EXECUTION_FAILED)
        return None, RipgrepFailure.for_code(code)
    if returncode == 1:
        return "", None
    if returncode != 0:
        logger.debug("ripgrep exited with code %s: %s", returncode, stderr)
        return None, RipgrepFailure.for_code(_classify_rg_failure(stderr))
    return stdout, None
