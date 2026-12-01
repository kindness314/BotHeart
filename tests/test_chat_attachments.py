import base64
import io
import random
import shutil
import wave
from zipfile import ZipFile

import pytest
from PIL import Image


def _png():
    buffer = io.BytesIO()
    with Image.new('RGB', (120, 80), 'blue') as image:
        image.save(buffer, format='PNG')
    return buffer.getvalue()


def _save(document):
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


async def test_locally_reads_image_when_vision_billing_is_blocked(monkeypatch):
    from botheart.core import chat_attachments
    from botheart.guardrails import GuardrailBlocked

    async def blocked(*args, **kwargs):
        raise GuardrailBlocked('未配置价格')

    monkeypatch.setattr(chat_attachments, 'describe_image', blocked)
    monkeypatch.setattr(chat_attachments, '_ocr_image', lambda _: '截图编号 70789')
    result = await chat_attachments.describe_attachment('screen.png', 'image/png', _png())
    assert '截图编号 70789' in result and '未分析画面' in result


@pytest.mark.parametrize(('name', 'mime', 'data', 'expected'), [
    ('notes.md', 'application/octet-stream', '# 标题\n\n- 事项'.encode(), '# 标题\n\n- 事项'),
    ('textfile', 'text/plain; charset=utf-8', '第一行\n第二行'.encode('utf-16'), '第一行\n第二行'),
    ('contacts.csv', 'text/plain', '姓名,地址\n小张,"一号,二号"\n'.encode('gb18030'), '小张,"一号,二号"'),
])
async def test_reads_text_and_preserves_structure(name, mime, data, expected):
    from botheart.core.chat_attachments import describe_attachment

    result = await describe_attachment(name, mime, data)
    assert expected in result


@pytest.mark.parametrize(('name', 'mime', 'data', 'reason'), [
    ('empty.txt', 'text/plain', b'', '空'),
    ('movie.mp4', 'video/mp4', b'contents', '视频'),
    ('movie.mp4', 'audio/wav', b'contents', '视频'),
    ('setup.exe', 'application/octet-stream', b'MZ', '格式'),
    ('bad.pdf', 'application/pdf', b'not a pdf', 'PDF'),
    ('bad.txt', 'text/plain', b'\x00\x01\x02\x03plain text', '文本'),
])
async def test_reports_unsupported_or_unreadable_attachment(name, mime, data, reason):
    from botheart.core.chat_attachments import describe_attachment

    with pytest.raises(ValueError, match=reason):
        await describe_attachment(name, mime, data)


async def test_rejects_attachment_larger_than_upload_limit():
    from botheart.core.chat_attachments import describe_attachment

    with pytest.raises(ValueError, match='12 MiB'):
        await describe_attachment('huge.txt', 'text/plain', b'x' * (12 * 1024 * 1024 + 1))


async def test_truncated_text_keeps_prefix_and_explains_omission():
    from botheart.core.chat_attachments import describe_attachment

    result = await describe_attachment('long.txt', 'text/plain', b'begin\n' + b'x' * 100_000 + b'end')
    assert result.startswith('begin\n')
    assert 'end' not in result
    assert '截断' in result


@pytest.fixture
def visual_reader(monkeypatch):
    from botheart.core import chat_attachments

    async def vision(url, *, prompt):
        mime, data = url.split(',', 1)
        assert mime in ('data:image/jpeg;base64', 'data:image/png;base64')
        with Image.open(io.BytesIO(base64.b64decode(data, validate=True))) as image:
            image.verify()
        assert '文字' in prompt
        return '图中文字：到站时间 09:35'

    monkeypatch.setattr(chat_attachments, 'describe_image', vision)
    return '到站时间 09:35'


async def test_image_uses_vision_for_text_and_scene(visual_reader):
    from botheart.core.chat_attachments import describe_attachment

    assert visual_reader in await describe_attachment('photo', 'application/octet-stream', _png())


async def test_animated_image_explains_first_frame_limit(visual_reader):
    from botheart.core.chat_attachments import describe_attachment

    output = io.BytesIO()
    with Image.new('RGB', (30, 30), 'blue') as first, Image.new('RGB', (30, 30), 'red') as second:
        first.save(output, 'GIF', save_all=True, append_images=[second], duration=100, loop=0)

    result = await describe_attachment('sticker.gif', 'image/gif', output.getvalue())
    assert visual_reader in result and '第一帧' in result


async def test_dense_image_stays_within_vision_transport_limit(monkeypatch):
    from botheart.core import chat_attachments

    async def vision(url, *, prompt):
        media, encoded = url.split(',', 1)
        decoded = base64.b64decode(encoded, validate=True)
        assert len(decoded) <= 4 * 1024 * 1024
        with Image.open(io.BytesIO(decoded)) as image:
            assert media == f'data:image/{image.format.lower()};base64'
            image.verify()
        return 'Dense image described'

    monkeypatch.setattr(chat_attachments, 'describe_image', vision)
    width, height = 1600, 1600
    with Image.frombytes('RGB', (width, height), random.Random(19).randbytes(width * height * 3)) as image:
        output = io.BytesIO()
        image.save(output, 'PNG')

    assert 'Dense image described' in await chat_attachments.describe_attachment('large.png', 'image/png', output.getvalue())


async def test_image_recovers_text_with_ocr_if_vision_is_unavailable(monkeypatch):
    from botheart.core import chat_attachments

    async def no_vision(*args, **kwargs):
        return ''

    monkeypatch.setattr(chat_attachments, 'describe_image', no_vision)
    monkeypatch.setattr(chat_attachments, '_ocr_image', lambda data: '车票 17:20')
    result = await chat_attachments.describe_attachment('ticket.png', 'image/png', _png())

    assert '车票 17:20' in result
    assert 'OCR' in result


async def test_image_does_not_forward_camera_metadata(monkeypatch):
    from botheart.core import chat_attachments

    async def vision(url, *, prompt):
        with Image.open(io.BytesIO(base64.b64decode(url.split(',', 1)[1]))) as image:
            assert 270 not in image.getexif()
        return 'Image content'

    monkeypatch.setattr(chat_attachments, 'describe_image', vision)
    exif = Image.Exif()
    exif[270] = 'private camera caption'
    output = io.BytesIO()
    with Image.new('RGB', (40, 30), 'blue') as image:
        image.save(output, 'JPEG', exif=exif)

    assert 'Image content' in await chat_attachments.describe_attachment('photo.jpg', 'image/jpeg', output.getvalue())


async def test_docx_preserves_heading_table_order_and_picture(visual_reader):
    from docx import Document
    from botheart.core.chat_attachments import describe_attachment

    document = Document()
    document.add_heading('Meeting minutes', level=1)
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = 'Open issues'
    table.cell(0, 1).text = 'Owner'
    document.add_picture(io.BytesIO(_png()))
    document.add_paragraph('End of minutes')

    result = await describe_attachment('minutes.docx', 'application/octet-stream', _save(document))
    assert '# Meeting minutes' in result
    assert 'Open issues | Owner' in result
    assert result.index('Meeting minutes') < result.index('Open issues')
    assert result.index('Owner') < result.index(visual_reader) < result.index('End of minutes')


async def test_docx_returns_text_when_picture_analysis_fails(monkeypatch):
    from docx import Document
    from botheart.core import chat_attachments

    async def no_vision(*args, **kwargs):
        return ''

    def unavailable_ocr(data):
        raise ValueError('OCR 未安装')

    monkeypatch.setattr(chat_attachments, 'describe_image', no_vision)
    monkeypatch.setattr(chat_attachments, '_ocr_image', unavailable_ocr)
    document = Document()
    document.add_paragraph('Retained paragraph')
    document.add_picture(io.BytesIO(_png()))

    result = await chat_attachments.describe_attachment('report.docx', '', _save(document))
    assert 'Retained paragraph' in result
    assert '部分' in result and 'OCR 未安装' in result


async def test_embedded_picture_propagates_guardrail_block(monkeypatch):
    from docx import Document
    from botheart.core import chat_attachments
    from botheart.guardrails import GuardrailBlocked

    async def blocked(*args, **kwargs):
        raise GuardrailBlocked('vision budget paused')

    monkeypatch.setattr(chat_attachments, 'describe_image', blocked)
    document = Document()
    document.add_paragraph('Useful local text')
    document.add_picture(io.BytesIO(_png()))

    with pytest.raises(GuardrailBlocked, match='vision budget paused'):
        await chat_attachments.describe_attachment('report.docx', '', _save(document))


async def test_xlsx_preserves_sheet_rows_formulas_and_drawing(visual_reader):
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.drawing.image import Image as SheetImage
    from botheart.core.chat_attachments import describe_attachment

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Budget'
    sheet.append(['Income', 'Expenses', 'Balance'])
    sheet.append([1200, 400, '=A2-B2'])
    chart = BarChart()
    chart.title = 'Monthly spending'
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=2), titles_from_data=True)
    sheet.add_chart(chart, 'D5')
    sheet.add_image(SheetImage(io.BytesIO(_png())), 'H2')
    workbook.create_sheet('Notes')['B3'] = 'includes rent'

    result = await describe_attachment('budget.xlsx', '', _save(workbook))
    assert 'Budget' in result and 'Notes' in result
    assert 'Income' in result and '=A2-B2' in result and 'includes rent' in result
    assert 'Monthly spending' in result and visual_reader in result


async def test_xlsx_keeps_cell_text_when_an_embedded_chart_is_damaged():
    from openpyxl import Workbook
    from openpyxl.chart import BarChart
    from botheart.core.chat_attachments import describe_attachment

    workbook = Workbook()
    workbook.active['A1'] = 'Recover this cell'
    workbook.active.add_chart(BarChart(), 'C3')
    damaged = io.BytesIO()
    with ZipFile(io.BytesIO(_save(workbook))) as source, ZipFile(damaged, 'w') as target:
        for name in source.namelist():
            target.writestr(name, b'<invalid><' if name == 'xl/charts/chart1.xml' else source.read(name))

    result = await describe_attachment('budget.xlsx', '', damaged.getvalue())
    assert 'A1=Recover this cell' in result
    assert '部分读取' in result and '绘图' in result


async def test_pptx_preserves_slides_tables_and_grouped_picture(visual_reader):
    from pptx import Presentation
    from pptx.util import Inches
    from botheart.core.chat_attachments import describe_attachment

    presentation = Presentation()
    first = presentation.slides.add_slide(presentation.slide_layouts[6])
    first.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1)).text = 'Departure plan'
    table = first.shapes.add_table(1, 2, Inches(1), Inches(2), Inches(4), Inches(1)).table
    table.cell(0, 0).text = 'Platform'
    table.cell(0, 1).text = 'Three'
    group = first.shapes.add_group_shape()
    group.shapes.add_picture(io.BytesIO(_png()), Inches(1), Inches(3))
    first.notes_slide.notes_text_frame.text = 'Bring photo ID'
    second = presentation.slides.add_slide(presentation.slide_layouts[6])
    second.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(1)).text = 'Arrival plan'

    result = await describe_attachment('trip.pptx', '', _save(presentation))
    assert '第 1 张' in result and '第 2 张' in result
    assert 'Platform | Three' in result and 'Bring photo ID' in result
    assert result.index('Departure plan') < result.index(visual_reader) < result.index('Arrival plan')


def _selectable_pdf():
    stream = b'BT /F1 16 Tf 30 100 Td (Selectable first page text) Tj ET'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] '
        b'/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'\nendstream',
    ]
    data = io.BytesIO(b'%PDF-1.4\n')
    data.seek(0, io.SEEK_END)
    offsets = [b'0000000000 65535 f \n']
    for number, obj in enumerate(objects, 1):
        offsets.append(b'%010d 00000 n \n' % data.tell())
        data.write(b'%d 0 obj\n' % number + obj + b'\nendobj\n')
    xref = data.tell()
    data.write(b'xref\n0 %d\n' % len(offsets) + b''.join(offsets))
    data.write(b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(offsets), xref))
    return data.getvalue()


async def test_pdf_reads_selectable_text_and_scanned_page(visual_reader):
    from pypdfium2 import PdfDocument
    from botheart.core.chat_attachments import describe_attachment

    scanned = io.BytesIO()
    with Image.open(io.BytesIO(_png())) as image:
        image.save(scanned, format='PDF')
    combined = io.BytesIO()
    with PdfDocument(_selectable_pdf()) as document, PdfDocument(scanned.getvalue()) as scan:
        document.import_pages(scan)
        document.save(combined)

    result = await describe_attachment('ticket', 'application/octet-stream', combined.getvalue())
    assert '第 1 页' in result and '第 2 页' in result
    assert result.index('Selectable first page text') < result.index(visual_reader)


async def test_rejects_oversized_expanded_office_files():
    from zipfile import ZIP_DEFLATED
    from botheart.core.chat_attachments import describe_attachment

    data = io.BytesIO()
    with ZipFile(data, 'w', compression=ZIP_DEFLATED) as package:
        package.writestr('word/document.xml', b'0' * (16 * 1024 * 1024 + 1))
    with pytest.raises(ValueError, match='解压'):
        await describe_attachment('archive.docx', '', data.getvalue())


def _wav():
    data = io.BytesIO()
    with wave.open(data, 'wb') as audio:
        audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\x00\x00' * 1600)
    return data.getvalue()


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='voice normalization requires FFmpeg')
@pytest.mark.parametrize('silk', [False, True])
async def test_voice_normalizes_audio_for_existing_transcriber(monkeypatch, silk):
    from botheart.core import asr
    from botheart.core.chat_attachments import describe_attachment

    monkeypatch.setattr(asr.settings, 'asr_enabled', True)
    monkeypatch.setattr(asr.settings, 'asr_model', 'transcription-fixture')

    async def transcribe(data):
        assert data.startswith(b'ID3') or data.startswith(b'\xff')
        return '明天下午三点见'

    monkeypatch.setattr(asr, '_transcribe', transcribe)
    original = _wav()
    if silk:
        import pysilk
        pcm = io.BytesIO(b'\x00\x00' * 4800)
        encoded = io.BytesIO()
        pysilk.encode(pcm, encoded, 24000, 24000)
        original = encoded.getvalue()
    result = await describe_attachment('voice', 'application/octet-stream', original)
    assert '明天下午三点见' in result


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='voice normalization requires FFmpeg')
async def test_voice_uses_configured_local_speech_model(monkeypatch):
    from botheart.core import chat_attachments as reader

    monkeypatch.setattr(reader.asr.settings, 'asr_enabled', False)
    monkeypatch.setattr(reader.asr.settings, 'video_asr_model', 'local-model')

    def recognize(path, model):
        assert model == 'local-model'
        with wave.open(str(path), 'rb') as audio:
            assert (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) == (16000, 1, 2)
        return '确认本地转写'

    monkeypatch.setattr(reader, 'transcribe_local', recognize)
    assert '确认本地转写' in await reader.describe_attachment('voice.wav', 'audio/wav', _wav())
