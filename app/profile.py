import logging
from io import BytesIO
from xml.parsers import expat
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from pypdf import PdfReader, apply_configuration
from pypdf.errors import PyPdfError

from app.requirements import internship_profile_skills, profile_evidence
from app.skills import INTERNSHIP_SKILL_LABELS, SKILL_LABELS, mentioned_skills

MAX_PDF_MIB = 5
MAX_PDF_BYTES = MAX_PDF_MIB * 1024**2
MAX_PDF_PAGES = 20
MAX_TEXT_CHARS = 50_000
MAX_STREAM_BYTES = 8 * 1024**2
MAX_DOCX_XML_BYTES = 2 * 1024**2
DOCX_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
DOCX_DOCUMENT_PART = "word/document.xml"
WORD_NAMESPACES = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}

# Parser warnings can include values from the supplied document.
pdf_logger = logging.getLogger("pypdf")
pdf_logger.addHandler(logging.NullHandler())
pdf_logger.propagate = False

router = APIRouter()


class ProfileInputError(ValueError):
    pass


class SkillSuggestion(BaseModel):
    id: str
    label: str


class SkillSuggestions(BaseModel):
    skills: list[SkillSuggestion]


class EvidenceSuggestions(BaseModel):
    fragments: list[str]


class InternshipProfile(SkillSuggestions, EvidenceSuggestions):
    pass


def read_pdf_text(payload: bytearray) -> str:
    if b"%PDF-" not in payload[:1024]:
        raise ProfileInputError("Выберите файл в формате PDF.")

    try:
        with (
            BytesIO(payload) as stream,
            apply_configuration(
                maximum_declared_stream_length=MAX_STREAM_BYTES,
                array_based_stream_maximum_output_length=MAX_STREAM_BYTES,
                zlib_maximum_output_length=MAX_STREAM_BYTES,
                lzw_maximum_output_length=MAX_STREAM_BYTES,
                run_length_maximum_output_length=MAX_STREAM_BYTES,
                brotli_maximum_output_length=MAX_STREAM_BYTES,
                stream_decoding_work_maximum_length=2 * MAX_STREAM_BYTES,
                stream_parsing_work_maximum_count=250_000,
                jbig2dec_binary=None,
                page_tree_maximum_entries=500,
                xform_maximum_invocations_per_extraction=100,
            ),
            PdfReader(
                stream,
                root_object_recovery_limit=200,
                xref_stream_maximum_entries=25_000,
                xref_rebuild_maximum_entries=25_000,
            ) as reader,
        ):
            if reader.is_encrypted:
                raise ProfileInputError("Выберите PDF без пароля или вставьте текст.")
            if len(reader.pages) > MAX_PDF_PAGES:
                raise ProfileInputError(
                    f"Можно загрузить PDF до {MAX_PDF_PAGES} страниц."
                )
            parts = []
            remaining = MAX_TEXT_CHARS
            for page in reader.pages:
                text = page.extract_text()
                remaining -= len(text)
                if remaining < 0:
                    raise ProfileInputError(
                        "В PDF слишком много текста. Вставьте нужный фрагмент."
                    )
                parts.append(text)
    except ProfileInputError:
        raise
    except (
        PyPdfError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        OSError,
        RecursionError,
    ):
        raise ProfileInputError(
            "Не удалось прочитать PDF. Попробуйте вставить текст."
        ) from None

    text = "\n".join(parts).strip()
    if not text:
        raise ProfileInputError(
            "В PDF нет выделяемого текста. Вставьте текст или выберите другой PDF."
        )
    return text


def docx_document_text(xml: bytes) -> str:
    parser = expat.ParserCreate(namespace_separator="|")
    parser.buffer_text = True
    depth = 0
    prefix = ""
    inside_body = False
    paragraphs = 0
    writing_text = False
    remaining = MAX_TEXT_CHARS
    parts = []

    def append(text: str) -> None:
        nonlocal remaining
        remaining -= len(text)
        if remaining < 0:
            raise ProfileInputError(
                "В DOCX слишком много текста. Вставьте нужный фрагмент."
            )
        parts.append(text)

    def start(tag: str, _: dict[str, str]) -> None:
        nonlocal depth, prefix, inside_body, paragraphs, writing_text
        depth += 1
        if depth == 1:
            namespace, _, element = tag.rpartition("|")
            if namespace not in WORD_NAMESPACES or element != "document":
                raise ProfileInputError("Выберите файл в формате DOCX.")
            prefix = namespace + "|"
        elif depth == 2:
            inside_body = tag == prefix + "body"
        if not inside_body or not tag.startswith(prefix):
            return
        element = tag[len(prefix) :]
        if element == "p":
            if paragraphs and parts and parts[-1] != "\n":
                append("\n")
            paragraphs += 1
        elif paragraphs:
            if element == "t":
                writing_text = True
            elif element == "tab":
                append("\t")
            elif element in {"br", "cr"}:
                append("\n")

    def end(tag: str) -> None:
        nonlocal depth, inside_body, paragraphs, writing_text
        if inside_body:
            if tag == prefix + "t":
                writing_text = False
            elif tag == prefix + "p":
                paragraphs -= 1
                append("\n")
            elif depth == 2:
                inside_body = False
        depth -= 1

    def record_text(text: str) -> None:
        if writing_text:
            append(text)

    def reject_doctype(*_) -> None:
        raise ProfileInputError("Не удалось прочитать DOCX. Попробуйте вставить текст.")

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = record_text
    parser.StartDoctypeDeclHandler = reject_doctype
    parser.Parse(xml, True)
    return "".join(parts).strip()


def read_docx_text(payload: bytearray) -> str:
    try:
        with ZipFile(BytesIO(payload)) as archive:
            parts = [
                info
                for info in archive.infolist()
                if info.filename == DOCX_DOCUMENT_PART
            ]
            if len(parts) != 1:
                raise ProfileInputError("Выберите файл в формате DOCX.")
            part = parts[0]
            if part.flag_bits & 1 or part.compress_type not in {
                ZIP_STORED,
                ZIP_DEFLATED,
            }:
                raise ProfileInputError("Выберите DOCX без пароля или вставьте текст.")
            if part.file_size > MAX_DOCX_XML_BYTES:
                raise ProfileInputError(
                    "В DOCX слишком много данных. Вставьте нужный фрагмент."
                )
            with archive.open(part) as stream:
                xml = stream.read(MAX_DOCX_XML_BYTES + 1)
            if len(xml) > MAX_DOCX_XML_BYTES:
                raise ProfileInputError(
                    "В DOCX слишком много данных. Вставьте нужный фрагмент."
                )
            text = docx_document_text(xml)
    except ProfileInputError:
        raise
    except (
        BadZipFile,
        expat.ExpatError,
        LookupError,
        OSError,
        RuntimeError,
        ZlibError,
    ):
        raise ProfileInputError(
            "Не удалось прочитать DOCX. Попробуйте вставить текст."
        ) from None
    if not text:
        raise ProfileInputError(
            "В DOCX нет выделяемого текста. Вставьте текст или выберите другой файл."
        )
    return text


async def read_profile(request: Request, *, allow_docx: bool = False) -> str:
    content_type = (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    )
    is_docx = allow_docx and content_type == DOCX_MEDIA_TYPE
    is_pdf = content_type == "application/pdf"
    if content_type != "text/plain" and not (is_docx or is_pdf):
        formats = "PDF или DOCX" if allow_docx else "PDF"
        raise HTTPException(
            status_code=415, detail=f"Выберите {formats} или вставьте текст."
        )

    limit = MAX_PDF_BYTES if is_pdf or is_docx else MAX_TEXT_CHARS * 4
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            if is_pdf or is_docx:
                format_name = "PDF" if is_pdf else "DOCX"
                detail = f"Размер {format_name} превышает {MAX_PDF_MIB} МБ."
            else:
                detail = "Текст слишком длинный."
            raise HTTPException(status_code=413, detail=detail)
        body.extend(chunk)

    try:
        if is_pdf:
            text = await run_in_threadpool(read_pdf_text, body)
        elif is_docx:
            text = await run_in_threadpool(read_docx_text, body)
        else:
            text = body.decode("utf-8-sig").strip()
            if not text:
                raise ProfileInputError("Вставьте текст, чтобы найти навыки.")
            if len(text) > MAX_TEXT_CHARS:
                raise HTTPException(status_code=413, detail="Текст слишком длинный.")
    except UnicodeDecodeError:
        raise HTTPException(
            status_code=422, detail="Текст должен быть в кодировке UTF-8."
        ) from None
    except ProfileInputError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None

    return text


PROFILE_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "application/pdf": {"schema": {"type": "string", "format": "binary"}},
            "text/plain": {"schema": {"type": "string"}},
        },
    },
}
INTERNSHIP_PROFILE_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            **PROFILE_BODY["requestBody"]["content"],
            DOCX_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}},
        },
    },
}


@router.post("/api/v1/profile/skills", tags=["matching"], openapi_extra=PROFILE_BODY)
async def suggest_profile_skills(
    request: Request, response: Response
) -> SkillSuggestions:
    text = await read_profile(request)
    response.headers["Cache-Control"] = "no-store"
    return SkillSuggestions(
        skills=[
            SkillSuggestion(id=key, label=SKILL_LABELS[key])
            for key in mentioned_skills(text)
        ]
    )


@router.post("/api/v1/profile/evidence", tags=["matching"], openapi_extra=PROFILE_BODY)
async def suggest_profile_evidence(
    request: Request, response: Response
) -> EvidenceSuggestions:
    text = await read_profile(request)
    response.headers["Cache-Control"] = "no-store"
    return EvidenceSuggestions(fragments=profile_evidence(text))


@router.post(
    "/api/v1/profile/internship",
    tags=["matching"],
    openapi_extra=INTERNSHIP_PROFILE_BODY,
)
async def suggest_internship_profile(
    request: Request, response: Response
) -> InternshipProfile:
    text = await read_profile(request, allow_docx=True)
    response.headers["Cache-Control"] = "no-store"
    return await run_in_threadpool(build_internship_profile, text)


def build_internship_profile(text: str) -> InternshipProfile:
    return InternshipProfile(
        skills=[
            SkillSuggestion(id=key, label=INTERNSHIP_SKILL_LABELS[key])
            for key in internship_profile_skills(text)
        ],
        fragments=profile_evidence(text, internship=True),
    )
