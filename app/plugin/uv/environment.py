"""只读发行元数据及 RECORD 检查。"""

from __future__ import annotations

import csv
import importlib.metadata as metadata
import io
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from app.plugin.errors import PluginError
from app.utils import get_logger

logger = get_logger("插件环境")


def _infer_distribution_name_from_path(dist: metadata.Distribution) -> str:
    """元数据不可读时从 dist-info / egg-info 目录名推断规范化包名。"""
    raw_path = getattr(dist, "_path", None)
    if raw_path is None:
        return "<unknown>"
    dir_name = Path(str(raw_path)).name
    for suffix in (".dist-info", ".egg-info"):
        if dir_name.endswith(suffix):
            stem = dir_name[: -len(suffix)]
            pkg_part = stem.split("-", 1)[0].strip()
            if pkg_part:
                return canonicalize_name(pkg_part)
    return dir_name


def scan_distributions(
    directory: Path,
) -> tuple[dict[str, metadata.Distribution], dict[str, str]]:
    """逐包扫描指定环境中的发行包，统一校验包名与 PEP 440 版本，返回 (有效包映射, 损坏/非法包→原因映射)。"""
    from app.plugin.types import CORE_DISTRIBUTION_NAME

    core_canon = canonicalize_name(CORE_DISTRIBUTION_NAME)
    valid: dict[str, metadata.Distribution] = {}
    unreadable: dict[str, str] = {}
    for dist in metadata.distributions(path=[str(directory)]):
        try:
            raw_name = dist.name
            raw_version = dist.version
            if raw_name is None or raw_version is None:
                raise ValueError("缺少 Name 或 Version")
            canon = canonicalize_name(raw_name)
            Requirement(canon)
            Version(raw_version)
        except (
            OSError,
            UnicodeError,
            ValueError,
            InvalidVersion,
            InvalidRequirement,
        ) as error:
            inferred = _infer_distribution_name_from_path(dist)
            if inferred != core_canon:
                detail = f"{getattr(dist, '_path', '<unknown>')}: {error}"
                unreadable[inferred] = detail
                logger.warning(
                    "跳过元数据损坏或版本非法的发行包 {}：{}", inferred, detail
                )
            continue
        if canon != core_canon:
            valid[canon] = dist
    return valid, unreadable


def distributions(directory: Path) -> dict[str, metadata.Distribution]:
    """读取指定环境中的实际可读发行包，排除宿主合成的 SDK。"""
    valid, _ = scan_distributions(directory)
    return valid


def read_record_files(
    dist: metadata.Distribution,
    root: Path,
    *,
    package_name: str | None = None,
    verify_exists: bool = False,
) -> list[Path]:
    """直接读取并校验发行包的原始 RECORD 文件清单，返回位于 ``root`` 内的相对路径列表。

    不依赖 ``importlib.metadata.Distribution.files``，避免 Python 3.12+ 过滤缺失文件，
    或因大小/列数/编码损坏抛出未受控的 ``ValueError`` / ``TypeError`` / ``csv.Error``。
    """
    label = package_name or _infer_distribution_name_from_path(dist)
    raw_dist_path = getattr(dist, "_path", None)
    if raw_dist_path is None:
        raise PluginError(
            f"发行包 {label} 缺少元数据目录，无法读取文件清单（RECORD）",
            payload={"package": label},
        )
    root_resolved = root.resolve()
    record_path = Path(str(raw_dist_path)) / "RECORD"
    if not record_path.is_file():
        raise PluginError(
            f"发行包 {label} 缺少文件清单（RECORD）",
            payload={"package": label},
        )
    try:
        record_resolved = record_path.resolve()
    except OSError as error:
        raise PluginError(
            f"发行包 {label} 的文件清单（RECORD）路径不可解析：{error}",
            payload={"package": label},
        ) from error
    if not record_resolved.is_relative_to(root_resolved):
        raise PluginError(
            f"发行包 {label} 的文件清单（RECORD）越出插件目录",
            payload={"package": label},
        )
    try:
        raw_text = record_resolved.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as error:
        raise PluginError(
            f"发行包 {label} 的文件清单（RECORD）损坏或不可读：{error}",
            payload={"package": label},
        ) from error
    if "\x00" in raw_text:
        raise PluginError(
            f"发行包 {label} 的文件清单（RECORD）包含非法空字节",
            payload={"package": label},
        )
    try:
        rows = list(
            csv.reader(io.StringIO(raw_text, newline=""), delimiter=",", quotechar='"')
        )
    except csv.Error as error:
        raise PluginError(
            f"发行包 {label} 的文件清单（RECORD）CSV 格式损坏：{error}",
            payload={"package": label},
        ) from error

    files: list[Path] = []
    for line_no, row in enumerate(rows, start=1):
        if not row:
            continue
        if len(row) != 3:
            raise PluginError(
                f"发行包 {label} 的文件清单（RECORD）第 {line_no} 行列数无效（应为 3 列，实际 {len(row)} 列）",
                payload={"package": label, "line": line_no},
            )
        rel_raw, hash_spec, size_str = row
        if not rel_raw.strip() or "\n" in rel_raw or "\r" in rel_raw:
            raise PluginError(
                f"发行包 {label} 的文件清单（RECORD）第 {line_no} 行文件路径无效",
                payload={"package": label, "line": line_no},
            )
        if hash_spec:
            algo, sep, digest = hash_spec.partition("=")
            if (
                not sep
                or not algo
                or not digest
                or any(ch.isspace() for ch in hash_spec)
            ):
                raise PluginError(
                    f"发行包 {label} 的文件清单（RECORD）第 {line_no} 行校验摘要格式无效：{hash_spec!r}",
                    payload={"package": label, "line": line_no},
                )
        if size_str and not (size_str.isascii() and size_str.isdigit()):
            raise PluginError(
                f"发行包 {label} 的文件清单（RECORD）第 {line_no} 行文件大小字段无效：{size_str!r}",
                payload={"package": label, "line": line_no},
            )

        normalized_rel = rel_raw.replace("\\", "/")
        raw_path = Path(rel_raw)
        norm_path = Path(normalized_rel)
        if (
            normalized_rel.startswith("/")
            or normalized_rel.endswith("/")
            or raw_path.is_absolute()
            or norm_path.is_absolute()
            or raw_path.drive != ""
            or norm_path.drive != ""
        ):
            raise PluginError(
                f"发行包 {label} 的文件清单（RECORD）第 {line_no} 行包含非法绝对或目录路径：{rel_raw}",
                payload={"package": label, "line": line_no, "file": rel_raw},
            )
        try:
            resolved = (root_resolved / norm_path).resolve()
        except OSError as error:
            raise PluginError(
                f"发行包 {label} 的文件清单（RECORD）第 {line_no} 行路径不可解析：{error}",
                payload={"package": label, "line": line_no, "file": rel_raw},
            ) from error
        if not resolved.is_relative_to(root_resolved):
            raise PluginError(
                f"发行包 {label} 的文件清单（RECORD）第 {line_no} 行路径越出插件目录：{rel_raw}",
                payload={"package": label, "line": line_no, "file": rel_raw},
            )
        if verify_exists and not resolved.is_file():
            raise PluginError(
                f"发行包 {label} 缺少清单声明文件：{rel_raw}",
                payload={"package": label, "file": rel_raw},
            )
        files.append(resolved.relative_to(root_resolved))

    if not files:
        raise PluginError(
            f"发行包 {label} 的文件清单（RECORD）为空",
            payload={"package": label},
        )
    return files


def distribution_name(dist: metadata.Distribution) -> str | None:
    """规范化的发行名；缺或损坏 METADATA 的 dist-info 记一条警告后跳过。"""
    try:
        name = dist.name
    except (OSError, UnicodeError, ValueError) as error:
        logger.warning(
            "跳过无法读取名称的元数据 {}：{}",
            getattr(dist, "_path", "<unknown>"),
            error,
        )
        return None
    if name is None:
        logger.warning(
            "跳过缺少发行名称的元数据：{}", getattr(dist, "_path", "<unknown>")
        )
        return None
    return canonicalize_name(name)
