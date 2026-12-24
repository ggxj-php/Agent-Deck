import os
import random
import shutil

from PIL import Image, ImageDraw
from reportlab.pdfgen import canvas

from deck.tools import docs


def _png(path, w=320, h=240):
    img = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(img)
    rnd = random.Random(4)
    for i in range(80):
        x, y = rnd.randrange(w), rnd.randrange(h)
        d.rectangle([x, y, min(w, x + 40), min(h, y + 40)],
                    fill=(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)))
    img.save(path, "PNG")


def _pdf(path, image_path):
    c = canvas.Canvas(path, pagesize=(600, 400))
    c.drawString(30, 370, "hello pdf")
    c.drawImage(image_path, 40, 80, width=320, height=240)
    c.showPage()
    c.save()


def _docx(path, image_path):
    import docx
    doc = docx.Document()
    doc.add_paragraph("hello docx")
    doc.add_picture(image_path)
    doc.save(path)


def _base():
    base = os.path.abspath("workspace/test_extract_images")
    shutil.rmtree(base, ignore_errors=True)
    os.makedirs(base, exist_ok=True)
    return base


def test_pdf_placeholders_and_extract():
    base = _base()
    img = os.path.join(base, "src.png")
    pdf = os.path.join(base, "test.pdf")
    _png(img)
    _pdf(pdf, img)
    rel = "test_extract_images/test.pdf"
    out = docs.read_pdf(rel)
    assert "extract_images" in out
    assert "图片 #1" in out
    extracted = docs.extract_images(rel, images="1", out_dir="test_extract_images/extract")
    assert "图片 #1" in extracted
    assert "read_img" in extracted
    assert any(f.endswith(".png") for f in os.listdir(os.path.join(base, "extract")))


def test_docx_placeholders_and_extract():
    base = _base()
    img = os.path.join(base, "src.png")
    docx_path = os.path.join(base, "test.docx")
    _png(img)
    _docx(docx_path, img)
    rel = "test_extract_images/test.docx"
    out = docs.read_doc(rel)
    assert "extract_images" in out
    assert "图片 #1" in out
    extracted = docs.extract_images(rel, images="1", out_dir="test_extract_images/extract")
    assert "图片 #1" in extracted
    assert any(f.endswith(".png") or f.endswith(".jpg")
               for f in os.listdir(os.path.join(base, "extract")))
    shutil.rmtree(base, ignore_errors=True)


def test_pdf_page_filter_keeps_global_image_numbers(tmp_path, monkeypatch):
    from deck import sandbox

    monkeypatch.setattr(sandbox, "WORKSPACE", str(tmp_path))
    monkeypatch.setattr(sandbox, "current_owner", lambda: None)
    monkeypatch.setattr(sandbox, "current_session", lambda: None)
    img = tmp_path / "src.png"
    pdf = tmp_path / "multi.pdf"
    _png(str(img))
    c = canvas.Canvas(str(pdf), pagesize=(600, 400))
    for page in range(1, 4):
        c.drawString(30, 370, f"page {page}")
        c.drawImage(str(img), 40, 80, width=320, height=240)
        c.showPage()
    c.save()

    out = docs.read_pdf("multi.pdf", pages="1,3")
    assert "图片 #1" in out
    assert "图片 #3" in out
    assert "图片 #2" not in out
    extracted = docs.extract_images(
        "multi.pdf", images="3", pages="1,3", out_dir="extract"
    )
    assert "图片 #3" in extracted
    assert "没有匹配的图片" not in extracted
    assert (tmp_path / "extract" / "pdf_p3_img3.png").is_file()
