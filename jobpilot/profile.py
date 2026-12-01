import fcntl
import json
import os
import stat
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from unicodedata import category

from . import jobsdb_apply


RESUME_EXTENSIONS = (".pdf", ".doc", ".docx", ".txt", ".rtf")
MAX_RESUME_BYTES = 5 * 1024 * 1024
MAX_RESUME_NAME = 120
READ_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
DELIVERY_LOCK = "run.lock"


def prepare_delivery_lock(directory):
    # Use the same lock file as both delivery commands, even before the first run.
    try:
        fd = os.open(directory / DELIVERY_LOCK, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return
    os.close(fd)


def _validate_resume_name(name):
    if not name or name.startswith(".") or any(
        char in "/\\" or category(char) in {"Cc", "Cs"} for char in name
    ):
        raise ValueError("文件名必须是有效的本机文件名，不能使用路径或隐藏文件")


@contextmanager
def _resume_folder(directory, *, create=False, write=False):
    path = directory / "resumes"
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # All local resume writes share this lock, including config changes.
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)


def _validate_resume_upload_name(name):
    _validate_resume_name(name)
    if len(name) > MAX_RESUME_NAME:
        raise ValueError(f"文件名最多 {MAX_RESUME_NAME} 个字符")
    if Path(name).suffix.lower() not in RESUME_EXTENSIONS:
        raise ValueError("仅支持 PDF、DOC、DOCX、TXT、RTF 简历")


def upload_local_resume(directory, name, stream):
    _validate_resume_upload_name(name)
    contents = stream.read(MAX_RESUME_BYTES + 1)
    if len(contents) > MAX_RESUME_BYTES:
        raise ValueError("单份简历不能超过 5 MiB")

    with _resume_folder(directory, create=True, write=True) as folder:
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
        except FileExistsError as error:
            raise ValueError("已有同名文件") from error
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(contents)
        except BaseException:
            os.unlink(name, dir_fd=folder)
            raise


def read_local_resume(directory, name):
    _validate_resume_upload_name(name)
    with _resume_folder(directory) as folder:
        fd = os.open(name, READ_FILE_FLAGS, dir_fd=folder)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("简历必须是本机目录中的常规文件")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                contents = stream.read(MAX_RESUME_BYTES + 1)
        finally:
            os.close(fd)
    if len(contents) > MAX_RESUME_BYTES:
        raise ValueError("单份简历不能超过 5 MiB")
    return contents


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 含重复字段")
    return result


def _read_delivery_config(directory):
    path = directory / "delivery.json"
    with open(path, encoding="utf-8", opener=lambda path, _: os.open(path, READ_FILE_FLAGS)) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("delivery.json 必须是可读取的常规文件")
        return json.load(stream, object_pairs_hook=_unique_fields)


def validate_delivery_resume(resume):
    if not isinstance(resume, str) or "\0" in resume or not Path(resume).is_absolute():
        raise ValueError("resume 须为有效的绝对路径字符串")
    try:
        resume.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("resume 包含无效字符") from error
    return Path(resume)


def validate_delivery_config(config):
    if not isinstance(config, dict) or not {"resume", "answers"} <= config.keys():
        raise ValueError("delivery.json 需要 resume 和 answers 字段，document 可选")
    resume = validate_delivery_resume(config["resume"])
    document = jobsdb_apply.configured_document(config)
    answers = jobsdb_apply.validate_answers(config["answers"])
    return resume, answers, document


def _current_resume_info(folder, resume):
    if not isinstance(resume, str) or not Path(resume).is_absolute():
        return None
    path = Path(resume)
    try:
        if os.path.samestat(path.parent.stat(), os.fstat(folder)):
            return os.stat(path.name, dir_fd=folder, follow_symlinks=False)
    except (OSError, ValueError):
        pass
    return None


@contextmanager
def _guard_resume_removal(directory):
    fd = os.open(directory / DELIVERY_LOCK, READ_FILE_FLAGS)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("run.lock 必须是常规文件")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise jobsdb_apply.RunLocked("正在投递，请等投递结束后再删除简历") from error
        yield
    finally:
        os.close(fd)


def delete_local_resume(directory, name):
    _validate_resume_name(name)
    with _resume_folder(directory, write=True) as folder:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("简历必须是本机目录中的常规文件，不能使用符号链接")
        try:
            config = _read_delivery_config(directory)
        except (FileNotFoundError, ValueError, RecursionError):
            config = None
        if isinstance(config, dict):
            current = _current_resume_info(folder, config.get("resume"))
            if current and os.path.samestat(info, current):
                raise ValueError("先更换投递简历")
        with _guard_resume_removal(directory):
            os.unlink(name, dir_fd=folder)


def set_local_delivery(directory, name):
    _validate_resume_name(name)
    with _resume_folder(directory, write=True) as folder:
        fd = os.open(name, READ_FILE_FLAGS, dir_fd=folder)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("投递简历必须是可读取的本机常规文件")
        finally:
            os.close(fd)

        warning = None
        try:
            config = _read_delivery_config(directory)
            validate_delivery_config(config)
        except FileNotFoundError:
            config = {"answers": {}}
        except (ValueError, RecursionError):
            config = {"answers": {}}
            warning = "原 delivery.json 无效，已用所选简历重建配置，问卷答案已清空。"

        config["resume"] = str(directory / "resumes" / name)
        config.pop("document", None)
        validate_delivery_config(config)
        _replace_delivery_config(directory, config)
        return warning


def _replace_delivery_config(directory, config):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, prefix=".delivery-", delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(config, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / "delivery.json")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def file_size(size):
    if size < 1024:
        return f"{size} B"
    for unit in ("KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        size /= 1024
        if size < 1024:
            break
    return f"{size:.1f} {unit}"


def local_resumes(directory, current_resume):
    resumes = []
    try:
        with _resume_folder(directory) as folder:
            current = _current_resume_info(folder, current_resume)
            for name in sorted(os.listdir(folder)):
                try:
                    _validate_resume_name(name)
                    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
                except (OSError, ValueError):
                    continue
                if stat.S_ISREG(info.st_mode):
                    resumes.append({
                        "name": name,
                        "size": file_size(info.st_size),
                        "modified_at": datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "current": current is not None and os.path.samestat(info, current),
                    })
    except OSError:
        return []
    return resumes


def resume_status(path):
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "不存在"
    except OSError:
        return "无法检查路径，文件不可用"
    if stat.S_ISLNK(mode):
        return "存在，不可用（符号链接）"
    if not stat.S_ISREG(mode):
        return "存在，不可用（非常规文件）"
    if not os.access(path, os.R_OK, follow_symlinks=False):
        return "存在，不可用（文件不可读）"
    return "存在，可读取的常规文件"


def delivery_summary(directory, documents):
    try:
        config = _read_delivery_config(directory)
    except FileNotFoundError:
        return {"error": "找不到 delivery.json"}
    except OSError:
        return {"error": "无法读取 delivery.json"}
    except (ValueError, RecursionError):
        return {"error": "delivery.json 的 JSON 格式无效"}

    try:
        resume, answers, document = validate_delivery_config(config)
    except ValueError as error:
        return {"error": str(error)}
    return {
        "resume": config["resume"],
        "resume_status": resume_status(resume),
        "document": document,
        "document_missing": document is not None and all(row["id"] != document for row in documents),
        "answer_count": len(answers),
    }
