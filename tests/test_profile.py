from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi.testclient import TestClient

from app import profile
from app.main import app

URL = "/api/v1/profile/skills"
INTERNSHIP_URL = "/api/v1/profile/internship"
WORD_NAMESPACE = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def docx_bytes(xml: bytes) -> bytes:
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", xml)
    return output.getvalue()


def one_page_pdf(content: bytes) -> bytes:
    """Build a generic one-page test document entirely in memory."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, item in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(b"%d 0 obj\n" % index + item + b"\nendobj\n")
    xref = len(output)
    output.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        output.extend(b"%010d 00000 n \n" % offset)
    output.extend(
        b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref
    )
    return bytes(output)


def test_text_returns_only_recognized_skill_names():
    with TestClient(app) as client:
        result = client.post(
            URL,
            content="SQL, PowerBI, SQL, А/В-тесты. PrivateMarker.",
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )

    assert result.status_code == 200
    assert result.headers["Cache-Control"] == "no-store"
    assert result.json() == {
        "skills": [
            {"id": "sql", "label": "SQL"},
            {"id": "power_bi", "label": "Power BI"},
            {"id": "a_b_testing", "label": "A/B-тесты"},
        ]
    }


def test_text_layer_is_detected_and_blank_pdf_can_use_pasted_text():
    headers = {"Content-Type": "application/pdf"}
    with TestClient(app) as client:
        result = client.post(
            URL,
            content=one_page_pdf(b"BT /F1 14 Tf 12 150 Td (SQL Python) Tj ET"),
            headers=headers,
        )
        blank = client.post(URL, content=one_page_pdf(b""), headers=headers)

    assert result.status_code == 200
    assert [skill["id"] for skill in result.json()["skills"]] == ["sql", "python"]
    assert blank.status_code == 422
    assert "Вставьте текст" in blank.json()["detail"]


def test_stream_limit_rejects_oversized_pdf_before_parsing(monkeypatch):
    monkeypatch.setattr(profile, "MAX_PDF_BYTES", 16)
    with TestClient(app) as client:
        oversized = client.post(
            URL,
            content=iter([b"%PDF-1.4", b" padded payload"]),
            headers={"Content-Type": "application/pdf"},
        )
        malformed = client.post(
            URL, content=b"bad file", headers={"Content-Type": "application/pdf"}
        )

    assert oversized.status_code == 413
    assert malformed.status_code == 422


def test_internship_profile_suggests_skills_and_explicit_fragments():
    url = "/api/v1/profile/internship"
    with TestClient(app) as client:
        go = client.post(
            url,
            content=one_page_pdf(
                b"BT /F1 14 Tf 12 150 Td (Built a Go API with PostgreSQL) Tj ET"
            ),
            headers={"Content-Type": "application/pdf"},
        )
        ml = client.post(
            url,
            content="Учебный проект: Python, PyTorch, CatBoost.\nКонтакт: test@example.com",
            headers={"Content-Type": "text/plain"},
        )
        brand = client.post(
            url,
            content="Продукт Яндекс Go",
            headers={"Content-Type": "text/plain"},
        )

    assert {skill["id"] for skill in go.json()["skills"]} == {"go", "postgresql"}
    assert go.json()["fragments"] == ["Built a Go API with PostgreSQL"]
    assert {skill["id"] for skill in ml.json()["skills"]} == {
        "python",
        "pytorch",
        "catboost",
    }
    assert "test@example.com" not in ml.text
    assert brand.json() == {"skills": [], "fragments": []}


def test_internship_profile_uses_positive_claims_instead_of_mentions():
    text = (
        "Нет коммерческого опыта, зато сделал учебный проект на Go.\n"
        "С Docker не работал.\n"
        "Планирую изучить PyTorch.\n"
        "Built an API with PostgreSQL, but never used Kubernetes.\n"
        "No experience with Python.\n"
        "Контакт: sql@example.com"
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/profile/internship",
            content=text,
            headers={"Content-Type": "text/plain"},
        )

    assert response.status_code == 200
    data = response.json()
    assert {skill["id"] for skill in data["skills"]} == {"go", "postgresql"}
    assert data["fragments"] == [
        "Нет коммерческого опыта, зато сделал учебный проект на Go.",
        "Built an API with PostgreSQL, but never used Kubernetes.",
    ]


def test_internship_profile_accepts_docx_and_preserves_paragraphs_and_breaks():
    xml = f"""<w:document xmlns:w="{WORD_NAMESPACE}"><w:body>
        <w:p><w:r><w:t>Built a Py</w:t></w:r>
        <w:r><w:t>thon prototype.</w:t><w:br/>
        <w:t>Tracked experiments with PyTorch.</w:t></w:r></w:p>
        <w:tbl><w:tr><w:tc><w:p><w:r>
        <w:t>Measured accuracy with CatBoost.</w:t>
        </w:r></w:p></w:tc></w:tr></w:tbl>
        </w:body></w:document>""".encode()
    headers = {"Content-Type": profile.DOCX_MEDIA_TYPE}
    with TestClient(app) as client:
        result = client.post(INTERNSHIP_URL, content=docx_bytes(xml), headers=headers)
        unsupported = client.post(URL, content=docx_bytes(xml), headers=headers)
        openapi = client.get("/openapi.json").json()["paths"]

    assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
    assert unsupported.status_code == 415
    content = openapi[INTERNSHIP_URL]["post"]["requestBody"]["content"]
    assert profile.DOCX_MEDIA_TYPE in content
    assert {skill["id"] for skill in result.json()["skills"]} == {
        "python",
        "pytorch",
        "catboost",
    }
    assert result.json()["fragments"] == [
        "Built a Python prototype.",
        "Tracked experiments with PyTorch.",
        "Measured accuracy with CatBoost.",
    ]


def test_internship_profile_rejects_malformed_and_oversized_docx(monkeypatch):
    headers = {"Content-Type": profile.DOCX_MEDIA_TYPE}
    xml = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<!DOCTYPE w:document [<!ENTITY value "Python">]>'
        f'<w:document xmlns:w="{WORD_NAMESPACE}"><w:body>'
        "<w:p><w:r><w:t>&value;</w:t></w:r></w:p></w:body></w:document>"
    ).encode("utf-16")
    with TestClient(app) as client:
        invalid = client.post(INTERNSHIP_URL, content=b"bad", headers=headers)
        doctype = client.post(INTERNSHIP_URL, content=docx_bytes(xml), headers=headers)
        monkeypatch.setattr(profile, "MAX_DOCX_XML_BYTES", 100)
        oversized = client.post(
            INTERNSHIP_URL, content=docx_bytes(b"x" * 101), headers=headers
        )

    assert invalid.status_code == 422
    assert doctype.status_code == 422
    assert oversized.status_code == 422 and "много данных" in oversized.json()["detail"]
