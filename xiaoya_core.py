from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterable, Iterator, Union
from urllib.parse import urlparse

import requests

BASE_URL = "https://nankai.ai-augmented.com"
APP_NAME = "XiaoyaCourseDownloader"
APP_VERSION = "2.2.1"
CHUNK_SIZE = 1024 * 1024
NODE_TYPE_FOLDER = 1
NODE_TYPE_DISK = 6
MANIFEST_NAME = "manifest.json"

OLE_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
ZIP_MAGIC = b"PK\x03\x04"
PRESENTATION_SUFFIXES = {".ppt", ".pptx", ".pps", ".ppsx", ".pot", ".potx"}

class XiaoyaError(RuntimeError):
    """An expected, user-facing error."""

class AuthExpired(XiaoyaError):
    """The Cookie session is expired, invalid, or lacks access."""

class FileConflictError(XiaoyaError):
    """A different file already occupies the target path."""

class DownloadNotAllowed(XiaoyaError):
    """The resource state is not a supported extractable disk file."""

class DownloadCancelled(Exception):
    """The user asked to stop the current download job."""

def clamp_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

def human_size(value: int | float) -> str:
    number = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if number < 1024 or unit == "TB":
            return f"{int(number)} {unit}" if unit == "B" else f"{number:.1f} {unit}"
        number /= 1024
    return f"{number:.1f} TB"

def parse_cookie_header(raw: str) -> dict[str, str]:
    raw = raw.strip()
    if raw.lower().startswith("cookie:"):
        raw = raw.split(":", 1)[1].strip()
    cookies: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if name:
            cookies[name] = value
    return cookies

def token_from_cookie_header(raw: str) -> tuple[str, str]:
    cookies = parse_cookie_header(raw)
    for preferred in ("NK-prd-access-token", "access-token"):
        if cookies.get(preferred):
            return preferred, cookies[preferred]
    for name, value in cookies.items():
        if value and (name.endswith("-access-token") or name == "access-token"):
            return name, value
    raise XiaoyaError("没有找到 access-token，请复制小雅请求的完整 Cookie 请求头。")

def token_from_input(raw: str) -> tuple[str, str]:
    raw = raw.strip()
    if not raw:
        raise XiaoyaError("Cookie 不能为空。")
    if "=" not in raw:
        if len(raw) >= 16 and re.fullmatch(r"[A-Za-z0-9._~+/=-]+", raw):
            return "access-token", raw
        raise XiaoyaError("输入看起来不是有效的 Cookie 或 access-token。")
    return token_from_cookie_header(raw)

def token_fingerprint(token: str, length: int = 10) -> str:
    """Stable non-reversible short ID used to keep different Cookie sessions apart."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:length]

@dataclass(frozen=True)
class Course:
    id: str
    name: str
    term_name: str = ""
    school_name: str = ""
    time_flag: int = 0
    time_group: str = ""
    role: int = 1
    teacher_names: str = ""

    @property
    def display_name(self) -> str:
        bits = [self.name]
        detail = " · ".join(x for x in (self.term_name, self.school_name) if x)
        if detail:
            bits.append(detail)
        return " ｜ ".join(bits)

@dataclass
class ResourceFile:
    id: str
    parent_id: str
    course_id: str
    name: str
    mimetype: str
    quote_id: str
    download_code: int | None
    path_parts: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        # Both observed disk-resource states can be fetched with this account:
        # 2 = platform-enabled download, 1 = view-only/not enabled in the UI.
        return self.download_code in (1, 2)

    @property
    def platform_enabled(self) -> bool:
        """Whether Xiaoya's own UI marks this as downloadable for students."""
        return self.download_code == 2

    @property
    def suffix(self) -> str:
        return Path(self.name).suffix.lower()

    @property
    def format_label(self) -> str:
        return self.suffix.lstrip(".").upper() if self.suffix else "文件"

    @property
    def safe_name(self) -> str:
        return sanitize_component(self.name)

    @property
    def safe_relative_path(self) -> Path:
        parts = [sanitize_component(p) for p in self.path_parts]
        return Path(*parts, self.safe_name) if parts else Path(self.safe_name)

    @property
    def folder_label(self) -> str:
        return " / ".join(self.path_parts) if self.path_parts else "课程根目录"

@dataclass
class ResourceFolder:
    id: str
    name: str
    path_parts: tuple[str, ...]
    children: list["ResourceNode"] = field(default_factory=list)
    allowed_count: int = 0
    total_count: int = 0

ResourceNode = Union[ResourceFolder, ResourceFile]

def _api_sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
    position = item.get("sort_position")
    try:
        pos_key: tuple[Any, ...] = (0, float(position))
    except (TypeError, ValueError):
        pos_key = (1, 0.0)
    return (*pos_key, str(item.get("name") or ""))

def build_resource_tree(resources: Iterable[dict[str, Any]]) -> list[ResourceNode]:
    """Build the folder/file hierarchy, omitting non-file resource types."""
    active = [
        r for r in resources if isinstance(r, dict) and str(r.get("del")) != "2"
    ]
    by_id = {str(r.get("id")): r for r in active if r.get("id") is not None}
    children: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in active:
        if r.get("id") is not None:
            children[str(r.get("parent_id"))].append(r)
    for siblings in children.values():
        siblings.sort(key=_api_sort_key)

    visited: set[str] = set()

    def convert(r: dict[str, Any], parts: tuple[str, ...]) -> list[ResourceNode]:
        rid = str(r.get("id"))
        if rid in visited:
            return []
        visited.add(rid)
        rtype = clamp_int(r.get("type"))
        if rtype == NODE_TYPE_FOLDER:
            name = str(r.get("name") or "未命名目录")
            is_synthetic_root = str(r.get("parent_id")) == "1" and name.lower() == "root"
            next_parts = parts if is_synthetic_root else (*parts, name)
            folder = ResourceFolder(id=rid, name=name, path_parts=next_parts)
            for child in children.get(rid, []):
                folder.children.extend(convert(child, next_parts))
            _count_folder(folder)
            return folder.children if is_synthetic_root else [folder]
        if rtype == NODE_TYPE_DISK:
            return [
                ResourceFile(
                    id=rid,
                    parent_id=str(r.get("parent_id")),
                    course_id=str(r.get("group_id") or ""),
                    name=str(r.get("name") or "未命名文件"),
                    mimetype=str(r.get("mimetype") or ""),
                    quote_id=str(r.get("quote_id") or ""),
                    download_code=clamp_int(r.get("download")),
                    path_parts=parts,
                )
            ]
        return []

    result: list[ResourceNode] = []
    for top in children.get("1", []):
        result.extend(convert(top, ()))
    return result

def _count_folder(folder: ResourceFolder) -> tuple[int, int]:
    allowed = total = 0
    for child in folder.children:
        if isinstance(child, ResourceFolder):
            a, t = _count_folder(child)
            allowed += a
            total += t
        else:
            total += 1
            allowed += int(child.allowed)
    folder.allowed_count = allowed
    folder.total_count = total
    return allowed, total

def iter_files(nodes: Iterable[ResourceNode]) -> Iterator[ResourceFile]:
    for node in nodes:
        if isinstance(node, ResourceFolder):
            yield from iter_files(node.children)
        else:
            yield node

def course_directory(root: Path, course: Course, make_course_subfolder: bool = True) -> Path:
    return root / sanitize_component(course.name) if make_course_subfolder else root

def sanitize_component(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name)).strip().rstrip(" .")
    if not cleaned or cleaned in {".", ".."}:
        cleaned = "未命名"
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    if cleaned.upper() in reserved:
        cleaned = "_" + cleaned
    return cleaned

class XiaoyaClient:
    def __init__(self, access_token: str) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": "Bearer " + access_token,
                "Accept": "application/json",
                "X-Language": "zh-CN",
                "Origin": BASE_URL,
                "Referer": BASE_URL + "/app/jx-web/",
                "User-Agent": f"XiaoyaCourseDownloader/{APP_VERSION}",
            }
        )

    def close(self) -> None:
        self.session.close()

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not path.startswith("/") or path.startswith("//"):
            raise XiaoyaError("拒绝请求非小雅站内的接口。")
        attempts = 5
        for attempt in range(1, attempts + 1):
            try:
                response = self.session.get(BASE_URL + path, params=params, timeout=(8, 15))
            except requests.RequestException as exc:
                if attempt < attempts:
                    time.sleep(min(0.9 * attempt, 4.0))
                    continue
                raise XiaoyaError(f"连接小雅失败：{type(exc).__name__}") from exc
            if response.status_code in {429, 500, 502, 503, 504} and attempt < attempts:
                time.sleep(min(0.9 * attempt, 4.0))
                continue
            break
        if response.status_code == 401:
            raise AuthExpired("小雅登录状态已过期，请粘贴新的 Cookie。")
        if response.status_code == 403:
            raise XiaoyaError("当前账号没有访问该内容的权限。")
        if response.status_code != 200:
            raise XiaoyaError(f"小雅接口返回 HTTP {response.status_code}。")
        try:
            payload = response.json()
        except ValueError as exc:
            raise XiaoyaError("小雅接口返回的不是 JSON，可能被登录页或网关拦截。") from exc
        if not isinstance(payload, dict):
            raise XiaoyaError("小雅接口返回结构异常。")
        if not payload.get("success"):
            code = payload.get("code")
            message = str(payload.get("message") or payload.get("msg") or "未知错误")
            if str(code) in {"401", "403"}:
                raise AuthExpired("小雅登录状态已失效或没有访问权限，请粘贴新的 Cookie。")
            raise XiaoyaError(f"小雅接口报错（code={code}）：{message}")
        return payload.get("data")

def list_courses(client: XiaoyaClient) -> list[Course]:
    """Return the student's visible current, future, and past courses."""
    courses: list[Course] = []
    seen: set[str] = set()
    for flag, label in ((1, "本学期"), (2, "未开始"), (3, "往期")):
        rows = client.get_json("/api/jx-iresource/group/student/groups", {"time_flag": flag}) or []
        if not isinstance(rows, list):
            continue
        for r in rows:
            if not isinstance(r, dict) or not r.get("id"):
                continue
            cid = str(r["id"])
            if cid in seen:
                continue
            seen.add(cid)
            courses.append(
                Course(
                    id=cid,
                    name=str(r.get("name") or "未命名课程"),
                    term_name=str(r.get("term_name") or ""),
                    school_name=str(r.get("school_name") or ""),
                    time_flag=flag,
                    time_group=label,
                    role=clamp_int(r.get("role")) or 1,
                    teacher_names=str(r.get("teacher_names") or ""),
                )
            )
    return courses

def get_course_resources(client: XiaoyaClient, course_id: str) -> list[dict[str, Any]]:
    rows = client.get_json(
        "/api/jx-iresource/resource/queryCourseResources/v2", {"group_id": course_id}
    )
    if not isinstance(rows, list):
        raise XiaoyaError("课程资料列表结构异常。")
    return [r for r in rows if isinstance(r, dict)]

def get_download_info(client: XiaoyaClient, item: ResourceFile) -> tuple[str, int]:
    """Resolve the server-approved original file to a short-lived HTTPS URL."""
    if not item.allowed:
        raise DownloadNotAllowed("该文件状态不是小雅可提取的磁盘资料。")
    if not item.quote_id:
        raise XiaoyaError("资源缺少文件标识。")
    status = client.get_json(
        "/api/jx-iresource/resource/queryStatus",
        {"quote_id": item.quote_id, "type": NODE_TYPE_DISK},
    )
    if not isinstance(status, dict) or status.get("disk_status") != 1:
        raise XiaoyaError("文件尚未就绪（可能仍在转码），请稍后再试。")
    info = client.get_json(
        f"/api/jx-oresource/cloud/file_down/{item.quote_id}/v2", {"filename": item.name}
    )
    if not isinstance(info, dict):
        raise XiaoyaError("取下载地址时返回结构异常。")
    url = str(info.get("download_url") or "")
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise XiaoyaError("接口没有返回有效的 HTTPS 下载地址。")
    size = clamp_int(info.get("size"))
    if not size or size <= 0:
        raise XiaoyaError("下载接口没有返回有效的文件大小。")
    return url, size

def has_valid_signature(head: bytes, suffix: str) -> bool:
    """Reject obvious error pages while supporting common course file formats."""
    suffix = suffix.lower()
    if not head:
        return False
    if suffix in {".ppt", ".pps", ".pot", ".doc", ".xls", ".msg"}:
        return head.startswith(OLE_MAGIC)
    if suffix in {".pptx", ".ppsx", ".potx", ".docx", ".xlsx", ".zip", ".odt", ".ods", ".odp"}:
        return head.startswith(ZIP_MAGIC)
    if suffix == ".pdf":
        return head.startswith(b"%PDF-")
    if suffix == ".png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if suffix in {".jpg", ".jpeg"}:
        return head.startswith(b"\xff\xd8\xff")
    if suffix == ".gif":
        return head.startswith((b"GIF87a", b"GIF89a"))
    if suffix == ".bmp":
        return head.startswith(b"BM")
    if suffix == ".webp":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if suffix == ".wav":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if suffix == ".avi":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"AVI "
    if suffix in {".rar"}:
        return head.startswith(b"Rar!\x1a\x07")
    if suffix == ".7z":
        return head.startswith(b"7z\xbc\xaf\x27\x1c")
    if suffix in {".gz", ".tgz"}:
        return head.startswith(b"\x1f\x8b")
    if suffix in {".mp4", ".m4v", ".mov", ".3gp"}:
        return len(head) >= 8 and head[4:8] == b"ftyp"
    if suffix in {".mkv", ".webm"}:
        return head.startswith(b"\x1aE\xdf\xa3")
    if suffix == ".mp3":
        return head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"))
    # Text-like/unknown formats: accept normal content, reject obvious HTML error pages.
    stripped = head.lstrip().lower()
    return not stripped.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()

def existing_file_ok(path: Path, expected_size: int, suffix: str) -> bool:
    try:
        if not path.is_file() or path.stat().st_size != expected_size:
            return False
        with path.open("rb") as fh:
            head = fh.read(32)
        return has_valid_signature(head, suffix)
    except OSError:
        return False

def safe_error(exc: BaseException) -> str:
    if isinstance(exc, requests.HTTPError):
        response = exc.response
        return f"下载服务器返回 HTTP {response.status_code}" if response is not None else "HTTP 错误"
    text = str(exc).split("?", 1)[0]
    return text[:260] or type(exc).__name__

@dataclass
class DownloadResult:
    record: dict[str, Any]
    skipped: bool

def download_file(
    client: XiaoyaClient,
    item: ResourceFile,
    course_dir: Path,
    *,
    force: bool = False,
    retries: int = 3,
    on_bytes: Callable[[int, int], None] | None = None,
    notify: Callable[[str], None] | None = None,
    cancel_event: Any = None,
) -> DownloadResult:
    """Download one approved file atomically, with retry and size/type checks."""
    if not item.allowed:
        raise DownloadNotAllowed("该文件状态不是小雅可提取的磁盘资料。")
    suffix = item.suffix
    relative = item.safe_relative_path
    target = course_dir / relative
    part = target.with_name(target.name + ".part")
    target.parent.mkdir(parents=True, exist_ok=True)

    def is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    for attempt in range(1, retries + 1):
        try:
            if is_cancelled():
                raise DownloadCancelled()
            url, expected_size = get_download_info(client, item)
            if target.exists():
                if existing_file_ok(target, expected_size, suffix) and not force:
                    return DownloadResult(
                        record={
                            "name": item.safe_name,
                            "relative_path": relative.as_posix(),
                            "node_id": item.id,
                            "quote_id": item.quote_id,
                            "mimetype": item.mimetype,
                            "size": expected_size,
                            "sha256": sha256_file(target),
                            "status": "skipped",
                        },
                        skipped=True,
                    )
                if not force:
                    raise FileConflictError(
                        "目标位置已有同名文件，但大小或格式与服务器不一致；"
                        "为避免覆盖已停止，可勾选“强制重新下载”后再试。"
                    )
            if is_cancelled():
                raise DownloadCancelled()
            digest = hashlib.sha256()
            received = 0
            head = b""
            # Bare request to the signed storage host: never attach Xiaoya's bearer token.
            with requests.get(
                url,
                stream=True,
                timeout=(15, 120),
                headers={"User-Agent": f"XiaoyaCourseDownloader/{APP_VERSION}"},
            ) as response:
                if response.status_code != 200:
                    raise requests.HTTPError(response=response)
                if on_bytes:
                    on_bytes(0, expected_size)
                with part.open("wb") as fh:
                    for chunk in response.iter_content(CHUNK_SIZE):
                        if is_cancelled():
                            raise DownloadCancelled()
                        if not chunk:
                            continue
                        if len(head) < 32:
                            head += chunk[: 32 - len(head)]
                        fh.write(chunk)
                        digest.update(chunk)
                        received += len(chunk)
                        if on_bytes:
                            on_bytes(received, expected_size)
            if is_cancelled():
                raise DownloadCancelled()
            if received != expected_size:
                raise XiaoyaError(
                    f"大小校验失败：收到 {received} 字节，服务器声明 {expected_size} 字节。"
                )
            if not has_valid_signature(head, suffix):
                raise XiaoyaError("文件头校验失败：收到的内容与扩展名不符，可能不是原文件。")
            os.replace(part, target)
            return DownloadResult(
                record={
                    "name": item.safe_name,
                    "relative_path": relative.as_posix(),
                    "node_id": item.id,
                    "quote_id": item.quote_id,
                    "mimetype": item.mimetype,
                    "size": received,
                    "sha256": digest.hexdigest(),
                    "status": "downloaded",
                },
                skipped=False,
            )
        except DownloadCancelled:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except (AuthExpired, FileConflictError, DownloadNotAllowed):
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except (requests.RequestException, OSError, XiaoyaError) as exc:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt >= retries:
                raise XiaoyaError(safe_error(exc)) from exc
            delay = min(2 ** attempt, 8)
            if notify:
                notify(f"第 {attempt} 次失败（{safe_error(exc)}），{delay} 秒后重试…")
            # Short sleeps in slices keep cancellation responsive.
            for _ in range(delay * 5):
                if is_cancelled():
                    raise DownloadCancelled()
                time.sleep(0.2)
    raise AssertionError("unreachable")

def read_manifest_records(course_dir: Path, course: Course) -> dict[str, dict[str, Any]]:
    path = course_dir / MANIFEST_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if str(data.get("course_id")) != str(course.id) or not isinstance(data.get("files"), list):
        return {}
    records: dict[str, dict[str, Any]] = {}
    for rec in data["files"]:
        if isinstance(rec, dict) and rec.get("node_id"):
            records[str(rec["node_id"])] = rec
    return records

def write_manifest(course_dir: Path, course: Course, records: Iterable[dict[str, Any]]) -> Path:
    files = sorted(
        (dict(r) for r in records if r.get("node_id")),
        key=lambda r: str(r.get("relative_path") or r.get("name") or ""),
    )
    payload = {
        "tool": f"小雅课程下载器 {APP_VERSION}",
        "course_id": course.id,
        "course_name": course.name,
        "term_name": course.term_name,
        "school_name": course.school_name,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "file_count": len(files),
        "total_bytes": sum(int(r.get("size") or 0) for r in files),
        "files": files,
    }
    target = course_dir / MANIFEST_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, target)
    return target
