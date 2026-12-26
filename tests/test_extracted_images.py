import base64
import io
import random

import pytest
from PIL import Image

from deck import core
from deck.tools import docs


def nested_jpeg():
    def jpeg(side):
        data = io.BytesIO()
        pixels = random.Random(31).randbytes(side * side * 3)
        Image.frombytes('RGB', (side, side), pixels).save(data, 'JPEG')
        return data.getvalue()

    thumbnail = jpeg(160)
    full = jpeg(627)
    app = b'\xff\xe1' + (len(thumbnail) + 2).to_bytes(2, 'big') + thumbnail
    return full[:2] + app + full[2:]


@pytest.mark.parametrize('direct', [True, False])
def test_script_cut_at_thumbnail(monkeypatch, tmp_path, direct):
    jpeg = nested_jpeg()
    path = tmp_path / 'piece.jpg'
    path.write_bytes(jpeg[:jpeg.index(b'\xff\xd9')+2])
    monkeypatch.setattr(docs, 'safe_path', lambda p: str(path))
    monkeypatch.setattr(docs.settings, 'chat_supports_image', lambda: direct)
    monkeypatch.setattr(docs, '_describe_image', lambda *a: pytest.fail('sent broken image'))
    result = docs.read_img('piece.jpg')
    assert '脚本' in result and '缩略图' in result and '原文档' in result
    assert '主图尚未开始' in result
    assert not docs.consume_image_result(result)
    if direct:
        path.write_bytes(jpeg)
        assert docs.consume_image_result(docs.read_img('piece.jpg'))[2:] == (627, 627)


def test_history_restores_without_altering_saved_images():
    jpeg = nested_jpeg()
    def msg(data):
        url = 'data:image/jpeg;base64,' + base64.b64encode(data).decode()
        return {'role':'user', 'internal':True, 'content':[
            {'type':'text', 'text':'[系统自动附加图片] piece.jpg。'},
            {'type':'image_url', 'image_url':{'url': url}}]}
    old = [msg(jpeg[:jpeg.index(b'\xff\xd9')+2]), msg(jpeg), msg(jpeg[:-500])]
    projected = core._sendable(old)
    assert projected[1] == old[1]
    assert '主图尚未开始' in str(projected[0])
    assert '主图尚未开始' not in str(projected[2])
    for n in (0, 2):
        assert '脚本' in str(projected[n]) and 'image_url' not in str(projected[n])
        assert old[n]['content'][1]['type'] == 'image_url'


def test_small_valid_png(monkeypatch, tmp_path):
    p = tmp_path / 'small.png'
    Image.new('RGB', (300, 84)).save(p)
    monkeypatch.setattr(docs, 'safe_path', lambda path: str(p))
    monkeypatch.setattr(docs.settings, 'chat_supports_image', lambda: True)
    assert docs.consume_image_result(docs.read_img('small.png'))[2:] == (300, 84)
