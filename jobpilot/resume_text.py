"""Extract text from the local résumé bytes already read for delivery."""

from io import BytesIO
from lzma import LZMAError
from pathlib import Path
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile
from zlib import error as DeflateError


_MAX_RESUME_TEXT = 12_000
_WORD_NAMESPACES = (
    "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}",
    "{http://purl.oclc.org/ooxml/wordprocessingml/main}",
)


def truncate_resume_text(text: str) -> tuple[str, bool]:
    """Return the first 12,000 characters and whether any text was omitted."""
    return text[:_MAX_RESUME_TEXT], len(text) > _MAX_RESUME_TEXT


def _docx_text(content: bytes) -> str:
    with ZipFile(BytesIO(content)) as archive:
        document = ElementTree.fromstring(archive.read("word/document.xml"))
    namespace, _, name = document.tag.rpartition("}")
    prefix = namespace + "}"
    if name != "document" or prefix not in _WORD_NAMESPACES:
        raise ValueError("缺少 Word 文档")
    body = document.find(prefix + "body")
    if body is None:
        raise ValueError("缺少 Word 正文")

    pieces = []
    paragraph, text, tab, line_break = (prefix + tag for tag in ("p", "t", "tab", "br"))
    for node in body.iter():
        if node.tag == text:
            pieces.append(node.text or "")
        elif node.tag in (paragraph, line_break):
            pieces.append("\n")
        elif node.tag == tab:
            pieces.append("\t")
    return "".join(pieces).lstrip("\n")


def extract_resume_text(filename: str, content: bytes) -> tuple[str, str | None]:
    """Return (text, None) on success or ("", a diagnostic) if no text is available."""
    suffix = Path(filename).suffix.lower()
    if suffix == ".docx":
        try:
            text = _docx_text(content)
        except (BadZipFile, DeflateError, LZMAError, ElementTree.ParseError, EOFError,
                LookupError, OSError, RuntimeError, ValueError):
            return "", "DOCX 简历正文无法抽取，文件损坏或格式不受支持"
    elif suffix in (".txt", ".md"):
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            return "", "TXT/MD 简历正文无法抽取，文件须为 UTF-8"
    elif suffix == ".pdf":
        return "", "PDF 简历正文无法抽取"
    else:
        return "", "此简历格式的正文无法抽取"

    if not text.strip():
        return "", "简历正文没有可用文本"
    return text, None
