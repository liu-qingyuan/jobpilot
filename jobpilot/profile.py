import os
import stat
from datetime import datetime
from pathlib import Path

from . import jobsdb_apply


def file_size(size):
    if size < 1024:
        return f"{size} B"
    for unit in ("KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        size /= 1024
        if size < 1024:
            break
    return f"{size:.1f} {unit}"


def local_resumes(directory):
    folder = directory / "resumes"
    try:
        if not stat.S_ISDIR(folder.lstat().st_mode):
            return []
        entries = sorted(folder.iterdir())
    except OSError:
        return []

    resumes = []
    for entry in entries:
        try:
            info = entry.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            resumes.append({
                "name": os.fsencode(entry.name).decode(errors="replace"),
                "size": file_size(info.st_size),
                "modified_at": datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M"),
            })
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
    path = directory / "delivery.json"
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return {"error": "delivery.json 必须是可读取的常规文件"}
        config = jobsdb_apply.read_json(path)
    except FileNotFoundError:
        return {"error": "找不到 delivery.json"}
    except OSError:
        return {"error": "无法读取 delivery.json"}
    except (ValueError, RecursionError):
        return {"error": "delivery.json 的 JSON 格式无效"}

    if not isinstance(config, dict) or set(config) - {"document"} != {"resume", "answers"}:
        return {"error": "delivery.json 需要 resume 和 answers 字段，document 可选"}
    resume = config["resume"]
    if not isinstance(resume, str) or "\0" in resume or not Path(resume).is_absolute():
        return {"error": "resume 须为有效的绝对路径字符串"}
    try:
        resume.encode("utf-8")
    except UnicodeEncodeError:
        return {"error": "resume 包含无效字符"}
    try:
        document = jobsdb_apply.configured_document(config)
        answers = jobsdb_apply.validate_answers(config["answers"])
    except ValueError as error:
        return {"error": str(error)}
    return {
        "resume": resume,
        "resume_status": resume_status(Path(resume)),
        "document": document,
        "document_missing": document is not None and all(row["id"] != document for row in documents),
        "answer_count": len(answers),
    }
