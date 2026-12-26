"""Screen updates stay raw; one capture encodes one PNG with straight rows.

An unchanged screen sends no frames, and can still be captured repeatedly.
"""
import importlib.util
import os
from pathlib import Path
import queue
import socket
import struct
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch
import zlib

NATIVE = Path(__file__).resolve().parents[2] / 'desktop/native/linux'
sys.path.insert(0, str(NATIVE))
from test_linux_idle_polling import POSIX, gi_modules, wait_for
import work  # Stays shared with the other tests.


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


def connect(test, portal):
    """Give the portal a descriptor as PipeWire would; returns PipeWire's end."""
    near, far = socket.socketpair()
    test.addCleanup(far.close)
    portal.fd = near.detach()

    def close():
        if portal.fd is not None:
            os.close(portal.fd)
    test.addCleanup(close)
    return far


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


@POSIX
class CaptureTests(unittest.TestCase):
    """The contract of capture() itself, with GStreamer replaced."""

    def setUp(self):
        with patch.dict(sys.modules, gi_modules()):
            self.module = load_portal()
        self.module.Gst.MSECOND = 10 ** 6
        self.module.Gst.MessageType.ERROR, self.module.Gst.MessageType.EOS = 2, 1
        self.sink = Mock()
        self.sink.get_last_sample.return_value = None
        self.sink.is_eos.return_value = False
        self.bus = Mock()
        self.bus.pop_filtered.return_value = None
        self.portal = self.module.Portal.__new__(self.module.Portal)
        self.portal.state = 'ready'
        self.portal.pipeline = Mock(get_by_name=lambda name: {'frames': self.sink}[name],
                                    get_bus=lambda: self.bus)
        self.pipewire = connect(self, self.portal)

    def captured(self):
        """The one sample a capture encodes."""
        with patch.object(self.module, 'encode_png', return_value=MAGIC) as encode:
            self.portal.capture()
        encode.assert_called_once()
        return encode.call_args.args[0]

    def test_screen_updates_are_not_encoded(self):
        self.assertNotIn('enc', self.module.FRAMES)
        for setting in ('format=RGB', 'name=frames', 'max-buffers=1', 'drop=true', 'sync=false',
                        'enable-last-sample=true'):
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

    def test_the_first_frame_gets_two_seconds_and_a_later_one_a_moment(self):
        self.captured()
        self.sink.try_pull_sample.assert_called_once_with(2 * 10 ** 9)
        self.sink.try_pull_sample.reset_mock()
        self.sink.get_last_sample.return_value = 'last'
        self.captured()
        self.sink.try_pull_sample.assert_called_once_with(10 ** 8)

    def test_an_unchanged_screen_returns_the_last_frame_and_a_change_the_new_one(self):
        self.sink.get_last_sample.return_value = 'last'
        self.sink.try_pull_sample.side_effect = [None, None, 'new', None]
        self.assertEqual([self.captured() for _ in range(4)], ['last', 'last', 'new', 'last'])

    def test_a_dead_stream_returns_neither_a_queued_nor_the_last_frame(self):
        self.sink.get_last_sample.return_value = 'last'
        for queued in (None, 'queued'):
            self.sink.try_pull_sample.return_value = queued
            for eos, message in ((True, None), (False, 'error')):
                with self.subTest(queued=queued, eos=eos, message=message):
                    self.sink.is_eos.return_value = eos
                    self.bus.pop_filtered.return_value = message
                    with self.assertRaisesRegex(RuntimeError, 'Screen stream ended'):
                        self.portal.capture()
        self.bus.post.assert_called_with('error')

    def test_a_lost_pipewire_connection_returns_no_frame(self):
        self.sink.get_last_sample.return_value = 'last'
        self.pipewire.send(b'unread')  # Traffic is not a hangup.
        self.captured()
        self.pipewire.close()
        with self.assertRaisesRegex(RuntimeError, 'Screen stream ended'):
            self.portal.capture()

    def test_a_stream_closed_or_replaced_during_the_wait_returns_nothing(self):
        self.sink.get_last_sample.return_value = 'last'
        for successor in (None, Mock()):
            def close(_wait, successor=successor):
                self.portal.pipeline = successor
            before = self.portal.pipeline = Mock(get_by_name=lambda _: self.sink, get_bus=lambda: self.bus)
            self.sink.try_pull_sample.side_effect = close
            with self.assertRaisesRegex(RuntimeError, 'Allow desktop sharing first'):
                self.portal.capture()
            self.assertIsNot(self.portal.pipeline, before)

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
        portal = self.portal('videotestsrc num-buffers=3 pattern=smpte ! '
                             'video/x-raw,format=BGRx,width=641,height=479')
        width, height, rows = decode_png(portal.capture())
        self.assertEqual((width, height, len(rows)), (641, 479, 479))
        # Vertical color bars: a wrong stride would shift each row.
        self.assertEqual(len(set(rows[:300])), 1)
        self.assertGreater(len({rows[0][i:i + 3] for i in range(0, 1923, 3)}), 6)

    def portal(self, source, ends=False):
        """A sharing portal on a real pipeline. Unless it `ends`, the stream
        stays open after its last frame, as for a screen that stops changing."""
        pipeline = Gst.parse_launch(f'{source} ! {native.FRAMES}')
        self.addCleanup(pipeline.set_state, Gst.State.NULL)
        self.sink = pipeline.get_by_name('frames')
        if not ends:
            self.sink.get_static_pad('sink').add_probe(
                Gst.PadProbeType.EVENT_DOWNSTREAM,
                lambda _pad, info: Gst.PadProbeReturn.DROP
                if info.get_event().type == Gst.EventType.EOS else Gst.PadProbeReturn.OK)
        self.assertNotEqual(pipeline.set_state(Gst.State.PLAYING), Gst.StateChangeReturn.FAILURE)
        portal = native.Portal.__new__(native.Portal)
        portal.state, portal.pipeline = 'ready', pipeline
        self.pipewire = connect(self, portal)
        return portal

    def pushed(self, ends=False):
        """A portal whose frames the test sends itself."""
        portal = self.portal('appsrc name=screen is-live=true format=time '
                             'caps=video/x-raw,format=BGRx,width=4,height=2,framerate=0/1', ends)
        return portal, portal.pipeline.get_by_name('screen')

    def push(self, source, value, width=4, height=2):
        source.set_property('caps', Gst.Caps.from_string(
            f'video/x-raw,format=BGRx,width={width},height={height},framerate=0/1'))
        source.emit('push-buffer', Gst.Buffer.new_wrapped(bytes([value] * 4 * width * height)))

    def arrived(self, value):
        """Wait until the sink itself holds the frame with this value."""
        def current():
            sample = self.sink.get_last_sample()
            return sample and sample.get_buffer().extract_dup(0, 1) == bytes([value])
        wait_for(current)

    def frame(self, value, width=4, height=2):
        return width, height, [bytes([value] * 3 * width)] * height

    def timed(self, portal):
        started = time.monotonic()
        data = portal.capture()
        return decode_png(data), time.monotonic() - started

    def test_an_unchanged_screen_can_be_captured_again_and_again(self):
        portal = self.portal('videotestsrc num-buffers=1 ! video/x-raw,format=BGRx,width=64,height=48')
        first = portal.capture()
        for _ in range(3):
            image, seconds = self.timed(portal)
            self.assertEqual(image, decode_png(first))
            self.assertLess(seconds, 1)

    def test_a_change_replaces_the_last_frame_also_with_a_new_size(self):
        portal, source = self.pushed()
        self.push(source, 10)
        self.assertEqual([self.timed(portal)[0] for _ in range(2)], [self.frame(10)] * 2)
        for value, width, height in ((20, 4, 2), (30, 4, 2), (40, 7, 3)):
            self.push(source, value, width, height)
        self.arrived(40)
        # Only the newest of the queued frames is returned, then kept.
        self.assertEqual([self.timed(portal)[0] for _ in range(2)], [self.frame(40, 7, 3)] * 2)

    def test_a_frame_on_its_way_is_preferred_to_the_last_one(self):
        portal, source = self.pushed()
        self.push(source, 10)
        portal.capture()
        with patch.object(native, 'NEXT_FRAME_MS', 5000):
            late = threading.Timer(.1, self.push, (source, 20))
            late.start()
            self.addCleanup(late.join)
            image, seconds = self.timed(portal)
        self.assertEqual(image, self.frame(20))
        self.assertLess(seconds, 3)

    def test_the_first_frame_is_awaited_and_its_absence_is_an_error(self):
        portal, source = self.pushed()
        with patch.object(native, 'FIRST_FRAME_MS', 300):
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, 'did not provide a frame'):
                portal.capture()
            self.assertGreaterEqual(time.monotonic() - started, .29)
        late = threading.Timer(.3, self.push, (source, 10))
        late.start()
        self.addCleanup(late.join)
        self.assertEqual(self.timed(portal)[0], self.frame(10))

    def refused(self, portal):
        for _ in range(2):
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, 'Screen stream ended'):
                portal.capture()
            self.assertLess(time.monotonic() - started, 1)

    def test_an_ended_stream_does_not_return_its_last_frame(self):
        portal, source = self.pushed(ends=True)
        self.push(source, 10)
        self.assertEqual(self.timed(portal)[0], self.frame(10))
        source.emit('end-of-stream')
        wait_for(self.sink.is_eos)
        self.assertIsNotNone(self.sink.get_last_sample())
        self.refused(portal)

    def test_an_ended_stream_does_not_return_a_queued_frame(self):
        portal, source = self.pushed(ends=True)
        # Otherwise the sink reports the end only after the frame is taken.
        self.sink.set_property('wait-on-eos', False)
        self.push(source, 10)
        source.emit('end-of-stream')
        bus = portal.pipeline.get_bus()
        ended = bus.timed_pop_filtered(3 * Gst.SECOND, Gst.MessageType.EOS)
        self.assertIsNotNone(ended)
        bus.post(ended)
        self.assertFalse(self.sink.is_eos())
        self.refused(portal)

    def test_a_failed_stream_is_refused(self):
        portal, source = self.pushed()
        self.push(source, 10)
        portal.capture()
        source.message_full(Gst.MessageType.ERROR, Gst.stream_error_quark(), Gst.StreamError.FAILED,
                            'fixture', None, __file__, 'test', 0)
        self.assertFalse(self.sink.is_eos())
        self.refused(portal)

    def test_a_stopped_stream_keeps_no_frame(self):
        portal, source = self.pushed()
        self.push(source, 10)
        portal.capture()
        self.assertIsNotNone(self.sink.get_last_sample())
        portal.pipeline.set_state(Gst.State.NULL)
        self.assertIsNone(self.sink.get_last_sample())
        self.refused(portal)

    def test_close_releases_the_pipeline_and_its_frame(self):
        portal, source = self.pushed()
        self.push(source, 10)
        portal.capture()
        done = queue.Queue()
        portal.media_work = work.Work(done.put)
        self.addCleanup(portal.media_work.stop)
        portal.epoch, portal.changed = 0, Mock()
        portal.deadline = portal.subscription = portal.closed_subscription = None
        portal.request = portal.session = None
        portal.close()
        self.assertIsNone(portal.pipeline)
        with self.assertRaisesRegex(RuntimeError, 'Allow desktop sharing first'):
            portal.capture()
        done.get(timeout=3)()
        self.assertIsNone(self.sink.get_last_sample())
        self.assertIsNone(portal.fd)
        self.assertEqual(self.pipewire.recv(1), b'')  # The other end is closed too.


if __name__ == '__main__':
    unittest.main()
