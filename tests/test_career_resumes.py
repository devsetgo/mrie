# -*- coding: utf-8 -*-
"""
Career résumé library: upload/paste checks, encryption at rest, download
headers, the approve/default/retire/delete lifecycle, the database's
one-default rule, and per-user isolation.

Synthetic data only.
"""

import io
import re
import zipfile

import pytest
from sqlalchemy import Select, update

from src.db_tables import CareerResumes, Users
from src.functions.career.resume_files import safe_filename
from src.functions.encrypt import DecryptionError, decrypt_bytes, encrypt_bytes
from src.functions.resume_text import MAX_RESUME_CHARS, read_resume
from src.resources import db_ops
from src.settings import settings
from tests.helpers import create_user, login_as

CSRF_RE = re.compile(r'name="csrf_token"[^>]*value="([^"]+)"')
JSON = {"Accept": "application/json"}
ACTIONS = ("approve", "default", "retire", "delete")


@pytest.fixture
def career_on(monkeypatch):
    monkeypatch.setattr(settings, "career_enabled", True)


def _rows(client, table, user_id):
    return client.portal.call(
        db_ops.read_query, Select(table).where(table.user_id == user_id)
    )


def _admin_id(client):
    users = client.portal.call(
        db_ops.read_query, Select(Users).where(Users.is_admin.is_(True))
    )
    return users[0].pkid


def _token(client):
    return CSRF_RE.search(client.get("/career/resumes").text).group(1)


def _upload(client, name, data, ctype="text/plain", label="Synthetic v1", **extra):
    return client.post(
        "/career/resumes",
        data={"csrf_token": _token(client), "version_label": label, **extra},
        files={"resume_file": (name, data, ctype)},
        follow_redirects=False,
    )


def _paste(client, text, label="Pasted v1"):
    return client.post(
        "/career/resumes",
        data={
            "csrf_token": _token(client),
            "version_label": label,
            "pasted_text": text,
        },
        follow_redirects=False,
    )


def _id(response):
    assert response.status_code == 303, response.text[:300]
    return re.search(
        r"/career/resumes/([0-9a-f-]{36})\?msg=added", response.headers["location"]
    ).group(1)


def _add_txt(
    client,
    text="Synthetic Person, engineering leader (fictional)",
    label="Synthetic v1",
):
    return _id(_upload(client, "cv.txt", text.encode(), label=label))


def _act(client, pkid, action, token=None):
    return client.post(
        f"/career/resumes/{pkid}/{action}",
        data={"csrf_token": token or _token(client)},
        headers=JSON,
        follow_redirects=False,
    )


def _row(client, pkid):
    rows = client.portal.call(
        db_ops.read_query, Select(CareerResumes).where(CareerResumes.pkid == pkid)
    )
    return rows[0] if rows else None


def _docx(text="Synthetic DOCX text"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


# --- upload and validation -----------------------------------------------------


def test_list_page_has_multipart_form(logged_in_client, career_on):
    response = logged_in_client.get("/career/resumes")
    assert response.status_code == 200
    assert 'enctype="multipart/form-data"' in response.text


def test_upload_txt(logged_in_client, career_on):
    response = _upload(
        logged_in_client, "cv.txt", b"Synthetic Person, engineering leader (fictional)"
    )
    pkid = _id(response)
    assert response.headers["location"] == f"/career/resumes/{pkid}?msg=added"
    page = logged_in_client.get(f"/career/resumes/{pkid}").text
    assert "Synthetic Person, engineering leader (fictional)" in page
    assert "Approve" in page
    assert "not approved" in page


def test_upload_docx(logged_in_client, career_on):
    pkid = _id(
        _upload(logged_in_client, "cv.docx", _docx(), "application/octet-stream")
    )
    assert "Synthetic DOCX text" in logged_in_client.get(f"/career/resumes/{pkid}").text


@pytest.mark.parametrize("truncated", [False, True])
def test_upload_pdf_with_patched_extractor(
    logged_in_client, career_on, monkeypatch, truncated
):
    monkeypatch.setattr(
        "src.functions.resume_text._from_pdf",
        lambda data: ("Synthetic PDF text", truncated),
    )
    pkid = _id(
        _upload(logged_in_client, "cv.pdf", b"%PDF-1.4 synthetic", "application/pdf")
    )
    assert _row(logged_in_client, pkid).text_truncated is truncated
    page = logged_in_client.get(f"/career/resumes/{pkid}").text
    assert "Synthetic PDF text" in page
    assert ("Only part of this file's text was read" in page) is truncated


def test_long_txt_file_is_truncated(logged_in_client, career_on):
    pkid = _id(_upload(logged_in_client, "long.txt", b"a " * 12500))
    assert _row(logged_in_client, pkid).text_truncated is True


def test_read_resume_truncates_by_characters():
    result = read_resume("x.txt", b"a " * 15000)
    assert result.truncated is True
    assert len(result.text) == MAX_RESUME_CHARS


def test_paste_and_download(logged_in_client, career_on):
    pkid = _id(_paste(logged_in_client, "Synthetic pasted text"))
    response = logged_in_client.get(f"/career/resumes/{pkid}/download")
    assert response.content == b"Synthetic pasted text"
    assert response.headers["content-type"] == "text/plain; charset=utf-8"


def test_pasted_text_over_limit_is_refused(logged_in_client, career_on):
    response = _paste(logged_in_client, "a" * (MAX_RESUME_CHARS + 1))
    assert response.status_code == 200
    assert _rows(logged_in_client, CareerResumes, _admin_id(logged_in_client)) == []


def test_neither_file_nor_text(logged_in_client, career_on):
    response = logged_in_client.post(
        "/career/resumes",
        data={"csrf_token": _token(logged_in_client), "version_label": "x"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "one of them" in response.text


def test_both_file_and_text(logged_in_client, career_on):
    response = _upload(
        logged_in_client, "cv.txt", b"Synthetic", pasted_text="Synthetic"
    )
    assert response.status_code == 200
    assert "one of them" in response.text


def test_exe_is_refused_even_with_pdf_content_type(logged_in_client, career_on):
    response = _upload(logged_in_client, "x.exe", b"MZ\x90\x00", "application/pdf")
    assert response.status_code == 200
    assert "is not an accepted file type" in response.text


def test_fake_pdf_is_refused(logged_in_client, career_on):
    response = _upload(logged_in_client, "x.pdf", b"MZ not a pdf", "application/pdf")
    assert response.status_code == 200
    assert "Unsupported file type" in response.text


def test_oversized_upload_is_413_before_parsing(logged_in_client, career_on):
    tok = _token(logged_in_client)
    response = logged_in_client.post(
        "/career/resumes",
        data={"csrf_token": tok, "version_label": "big"},
        files={"resume_file": ("big.txt", b"a" * (6 * 1024 * 1024), "text/plain")},
        headers=JSON,
        follow_redirects=False,
    )
    assert response.status_code == 413
    assert response.json()["detail"] == "That file is over 5 MB."


def test_duplicate_refused_until_retired(logged_in_client, career_on):
    data = b"Synthetic duplicate body"
    pkid = _id(_upload(logged_in_client, "a.txt", data, label="First"))
    again = _upload(logged_in_client, "b.txt", data, label="Second")
    assert again.status_code == 200
    assert "already in your library" in again.text
    assert _act(logged_in_client, pkid, "approve").status_code == 303
    assert _act(logged_in_client, pkid, "retire").status_code == 303
    assert _upload(logged_in_client, "c.txt", data, label="Third").status_code == 303


def test_stored_bytes_are_encrypted_and_mime_is_detected(
    logged_in_client, career_on, monkeypatch
):
    monkeypatch.setattr(
        "src.functions.resume_text._from_pdf",
        lambda data: ("Synthetic secret text", False),
    )
    raw = b"%PDF-1.4 synthetic secret bytes"
    pkid = _id(_upload(logged_in_client, "cv.pdf", raw, "text/plain"))
    row = _row(logged_in_client, pkid)
    assert b"synthetic secret bytes" not in row.encrypted_file_bytes
    assert b"Synthetic secret text" not in row.encrypted_extracted_text
    assert row.key_version == 1
    assert row.user_id == _admin_id(logged_in_client)
    assert row.mime_type == "application/pdf"


def test_filename_is_sanitised(logged_in_client, career_on):
    pkid = _id(_upload(logged_in_client, "../../Jöb Résumé (v2).txt", b"Synthetic"))
    response = logged_in_client.get(f"/career/resumes/{pkid}/download")
    assert (
        response.headers["content-disposition"]
        == 'attachment; filename="Job-Resume-v2.txt"'
    )


def test_safe_filename_unit():
    assert safe_filename(r"C:\Users\x\a.pdf", "pdf") == "a.pdf"
    assert safe_filename("", "pdf") == "resume.pdf"
    assert safe_filename('a"b;c', "docx") == "a-b-c.docx"


# --- download --------------------------------------------------------------------


def test_download_returns_original_bytes_with_safe_headers(logged_in_client, career_on):
    raw = b"Synthetic original bytes"
    pkid = _id(_upload(logged_in_client, "cv.txt", raw))
    response = logged_in_client.get(f"/career/resumes/{pkid}/download")
    assert response.status_code == 200
    assert response.content == raw
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"


# --- lifecycle -------------------------------------------------------------------


def test_first_approval_becomes_default_second_does_not(logged_in_client, career_on):
    one = _add_txt(logged_in_client, "Synthetic one", "One")
    two = _add_txt(logged_in_client, "Synthetic two", "Two")
    assert _act(logged_in_client, one, "approve").status_code == 303
    assert _row(logged_in_client, one).is_default is True
    assert "default" in logged_in_client.get(f"/career/resumes/{one}").text
    assert _act(logged_in_client, two, "approve").status_code == 303
    assert _row(logged_in_client, one).is_default is True
    assert _row(logged_in_client, two).is_default is False


def test_default_moves_and_stays_unique(logged_in_client, career_on):
    one = _add_txt(logged_in_client, "Synthetic one", "One")
    two = _add_txt(logged_in_client, "Synthetic two", "Two")
    _act(logged_in_client, one, "approve")
    _act(logged_in_client, two, "approve")
    response = _act(logged_in_client, two, "default")
    assert response.status_code == 303
    rows = _rows(logged_in_client, CareerResumes, _admin_id(logged_in_client))
    assert [r.pkid for r in rows if r.is_default] == [two]


def test_default_on_unapproved_is_not_allowed(logged_in_client, career_on):
    one = _add_txt(logged_in_client, "Synthetic one", "One")
    two = _add_txt(logged_in_client, "Synthetic two", "Two")
    _act(logged_in_client, one, "approve")
    response = _act(logged_in_client, two, "default")
    assert response.headers["location"].endswith("?msg=not_allowed")
    assert _row(logged_in_client, one).is_default is True
    assert _row(logged_in_client, two).is_default is False


def test_retire_approved_and_unapproved(logged_in_client, career_on):
    one = _add_txt(logged_in_client, "Synthetic one", "One")
    two = _add_txt(logged_in_client, "Synthetic two", "Two")
    _act(logged_in_client, one, "approve")
    assert _act(logged_in_client, one, "retire").status_code == 303
    row = _row(logged_in_client, one)
    assert row.retired_at is not None
    assert row.is_default is False
    response = _act(logged_in_client, two, "retire")
    assert response.headers["location"].endswith("?msg=not_allowed")
    assert _row(logged_in_client, two).retired_at is None


def test_delete_unapproved_and_approved(logged_in_client, career_on):
    one = _add_txt(logged_in_client, "Synthetic one", "One")
    two = _add_txt(logged_in_client, "Synthetic two", "Two")
    response = _act(logged_in_client, one, "delete")
    assert response.headers["location"] == "/career/resumes?msg=deleted"
    assert _row(logged_in_client, one) is None
    _act(logged_in_client, two, "approve")
    response = _act(logged_in_client, two, "delete")
    assert response.headers["location"].endswith("?msg=not_allowed")
    assert _row(logged_in_client, two) is not None


def test_unknown_action_is_404(logged_in_client, career_on):
    pkid = _add_txt(logged_in_client)
    assert _act(logged_in_client, pkid, "explode").status_code == 404


def test_posts_without_csrf_are_403(logged_in_client, career_on):
    pkid = _add_txt(logged_in_client)
    response = logged_in_client.post(
        "/career/resumes",
        data={"version_label": "x", "pasted_text": "Synthetic"},
        headers=JSON,
        follow_redirects=False,
    )
    assert response.status_code == 403
    for action in ACTIONS:
        response = logged_in_client.post(
            f"/career/resumes/{pkid}/{action}", headers=JSON, follow_redirects=False
        )
        assert response.status_code == 403, action
    assert _row(logged_in_client, pkid).approved_at is None


def test_dashboard_shows_approved_count_and_default(logged_in_client, career_on):
    pkid = _add_txt(logged_in_client, label="Dash label")
    _act(logged_in_client, pkid, "approve")
    assert "1 approved; default: Dash label" in logged_in_client.get("/career").text


def test_database_refuses_two_defaults(logged_in_client, career_on):
    one = _add_txt(logged_in_client, "Synthetic one", "One")
    two = _add_txt(logged_in_client, "Synthetic two", "Two")
    _act(logged_in_client, one, "approve")
    _act(logged_in_client, two, "approve")
    logged_in_client.portal.call(
        db_ops.execute_one,
        update(CareerResumes).where(CareerResumes.pkid == two).values(is_default=True),
    )
    rows = _rows(logged_in_client, CareerResumes, _admin_id(logged_in_client))
    assert [r.pkid for r in rows if r.is_default] == [one]


# --- isolation -------------------------------------------------------------------


def test_other_user_cannot_see_or_touch_a_resume(logged_in_client, career_on):
    client = logged_in_client
    pkid = _add_txt(client, label="Admin private label")
    _act(client, pkid, "approve")
    admin = _admin_id(client)

    other = create_user(client, roles={"career": True})
    login_as(client, other, roles={"career": True})
    tok = _token(client)
    assert "Admin private label" not in client.get("/career/resumes").text
    assert client.get(f"/career/resumes/{pkid}", headers=JSON).status_code == 404
    assert (
        client.get(f"/career/resumes/{pkid}/download", headers=JSON).status_code == 404
    )
    for action in ACTIONS:
        assert _act(client, pkid, action, tok).status_code == 404, action

    (row,) = _rows(client, CareerResumes, admin)
    assert row.pkid == pkid
    assert row.approved_at is not None
    assert row.is_default is True
    assert row.retired_at is None
    assert _rows(client, CareerResumes, other) == []


def test_user_without_career_role_gets_404(logged_in_client, career_on):
    client = logged_in_client
    pkid = _add_txt(client)
    plain = create_user(client, roles={})
    login_as(client, plain, roles={})
    for url in (
        "/career/resumes",
        f"/career/resumes/{pkid}",
        f"/career/resumes/{pkid}/download",
    ):
        assert client.get(url, headers=JSON).status_code == 404, url


# --- encryption helpers ----------------------------------------------------------


def test_encrypt_bytes_round_trip_and_tamper():
    data = b"\x00\xffdata"
    token = encrypt_bytes(data)
    assert decrypt_bytes(token) == data
    tampered = bytearray(token)
    tampered[len(tampered) // 2] ^= 0x01
    with pytest.raises(DecryptionError):
        decrypt_bytes(bytes(tampered))
