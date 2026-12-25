"""Screen updates stay raw; one capture encodes one PNG with straight rows."""
import importlib.util
import os
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

NATIVE = Path(__file__).resolve().parents[2] / 'desktop/native/linux'
sys.path.insert(0, str(NATIVE))
from test_linux_idle_polling import gi_modules
import work  # noqa: F401  Stays shared with the other tests.


def load_portal():
    spec = importlib.util.spec_from_file_location('portal_under_test', NATIVE / 'portal.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


try:
    native = load_portal()
    from gi.repository import Gst, GstVideo
    Gst.init(None)
except (ImportError, ValueError):
    native = None

MAGIC = b'\x89PNG\r\n\x1a\n'


def decode_png(data):
    """An independent decoder for eight-bit RGB, so no library checks itself."""
    assert data.startswith(MAGIC)
    offset, packed, header = 8, b'', None
    while offset < len(data):
        size, kind = struct.unpack_from('>I4s', data, offset)
        body = data[offset + 8:offset + 8 + size]
        assert struct.unpack_from('>I', data, offset + 8 + size)[0] == zlib.crc32(kind + body)
        if kind == b'IHDR':
            header = struct.unpack('>IIBBBBB', body)
        elif kind == b'IDAT':
            packed += body
        offset += size + 12
    width, height, *form = header
    assert form == [8, 2, 0, 0, 0], form
    raw, stride, rows, above = zlib.decompress(packed), 3 * width, [], bytearray(3 * width)
    for start in range(0, height * (stride + 1), stride + 1):
        kind, row = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        for i in range(stride):
            left, corner = (row[i - 3], above[i - 3]) if i >= 3 else (0, 0)
            guess = left + above[i] - corner
            paeth = min((abs(guess - left), 0, left), (abs(guess - above[i]), 1, above[i]),
                        (abs(guess - corner), 2, corner))[2]
            row[i] = (row[i] + (0, left, above[i], (left + above[i]) // 2, paeth)[kind]) % 256
        rows.append(bytes(row))
        above = row
    return width, height, rows


class CaptureTests(unittest.TestCase):
    """The contract of capture() itself, with GStreamer replaced."""

    def setUp(self):
        with patch.dict(sys.modules, gi_modules()):
            self.module = load_portal()
        self.module.Gst.SECOND = 10 ** 9
        self.sink = Mock()
        self.portal = self.module.Portal.__new__(self.module.Portal)
        self.portal.state = 'ready'
        self.portal.pipeline = Mock(get_by_name=lambda name: {'frames': self.sink}[name])

    def test_screen_updates_are_not_encoded(self):
        self.assertNotIn('enc', self.module.FRAMES)
        for setting in ('format=RGB', 'name=frames', 'max-buffers=1', 'drop=true', 'sync=false'):
            self.assertIn(setting, self.module.FRAMES)

    def test_each_capture_encodes_the_newest_frame_once(self):
        with patch.object(self.module, 'encode_png', return_value=MAGIC + b'data') as encode:
            self.assertEqual(self.portal.capture(), MAGIC + b'data')
        encode.assert_called_once_with(self.sink.try_pull_sample.return_value)

    def test_capture_needs_sharing_and_a_frame(self):
        self.sink.try_pull_sample.return_value = None
        with self.assertRaisesRegex(RuntimeError, 'Screen stream did not provide a frame'):
            self.portal.capture()
        self.portal.pipeline = None
        with self.assertRaisesRegex(RuntimeError, 'Allow desktop sharing first'):
            self.portal.capture()
        self.portal.state, self.portal.pipeline = 'off', Mock()
        with self.assertRaisesRegex(RuntimeError, 'Allow desktop sharing first'):
            self.portal.capture()

    def test_only_a_bounded_png_is_returned(self):
        limit = 16 * 1024 * 1024
        for data, valid in ((MAGIC.ljust(limit, b'x'), True), (MAGIC.ljust(limit + 1, b'x'), False),
                            (b'GIF89a', False), (b'', False)):
            with patch.object(self.module, 'encode_png', return_value=data):
                if valid:
                    self.assertEqual(self.portal.capture(), data)
                else:
                    with self.assertRaisesRegex(RuntimeError, 'Invalid screen frame'):
                        self.portal.capture()


@unittest.skipIf(native is None, 'Requires PyGObject, GStreamer and GdkPixbuf')
class EncodeTests(unittest.TestCase):
    def rows(self, width, height):
        return [bytes((x * 7 + y * 13 + c * 80) % 256 for x in range(width) for c in range(3))
                for y in range(height)]

    def sample(self, width, height, data, layout=None, form='RGB'):
        buffer = Gst.Buffer.new_wrapped(data)
        if layout:
            stride, offset = layout
            GstVideo.buffer_add_video_meta_full(buffer, GstVideo.VideoFrameFlags.NONE, GstVideo.VideoFormat.RGB,
                                                width, height, 1, [offset, 0, 0, 0], [stride, 0, 0, 0])
        caps = Gst.Caps.from_string(f'video/x-raw,format={form},width={width},height={height},framerate=0/1')
        return Gst.Sample.new(buffer, caps, None, None)

    def test_padded_rows_stay_straight_at_every_alignment(self):
        for width in (1, 2, 3, 4, 5, 641):
            with self.subTest(width=width):
                rows = self.rows(width, 9)
                stride = (3 * width + 3) // 4 * 4
                data = b''.join(row.ljust(stride, b'\xee') for row in rows)
                self.assertEqual(decode_png(native.encode_png(self.sample(width, 9, data))), (width, 9, rows))

    def test_the_last_row_may_end_without_padding(self):
        rows = self.rows(5, 4)
        data = b''.join(row.ljust(16, b'\xee') for row in rows)[:-1]
        self.assertEqual(decode_png(native.encode_png(self.sample(5, 4, data))), (5, 4, rows))

    def test_the_layout_attached_to_a_buffer_wins(self):
        for stride in (15, 64):
            with self.subTest(stride=stride):
                rows = self.rows(5, 6)
                data = b'\xee' * 32 + b''.join(row.ljust(stride, b'\xee') for row in rows)
                self.assertEqual(decode_png(native.encode_png(self.sample(5, 6, data, (stride, 32)))), (5, 6, rows))

    def test_a_short_or_foreign_frame_is_refused(self):
        for sample in (self.sample(5, 4, bytes(16 * 3 + 14)), self.sample(5, 4, bytes(100), (16, 60)),
                       self.sample(5, 4, bytes(100), (12, 0)), self.sample(5, 4, bytes(100), form='BGRx')):
            with self.assertRaisesRegex(RuntimeError, 'Invalid screen frame'):
                native.encode_png(sample)

    def test_the_live_pipeline_delivers_an_odd_sized_frame(self):
        pipeline = Gst.parse_launch('videotestsrc num-buffers=3 pattern=smpte ! '
                                    'video/x-raw,format=BGRx,width=641,height=479 ! ' + native.FRAMES)
        self.addCleanup(pipeline.set_state, Gst.State.NULL)
        pipeline.set_state(Gst.State.PLAYING)
        portal = native.Portal.__new__(native.Portal)
        portal.state, portal.pipeline = 'ready', pipeline
        width, height, rows = decode_png(portal.capture())
        self.assertEqual((width, height, len(rows)), (641, 479, 479))
        # Vertical color bars: a wrong stride would shift each row.
        self.assertEqual(len(set(rows[:300])), 1)
        self.assertGreater(len({rows[0][i:i + 3] for i in range(0, 1923, 3)}), 6)


if __name__ == '__main__':
    unittest.main()
