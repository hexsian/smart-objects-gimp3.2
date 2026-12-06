"""Logic tests for plugins/smart-filter-mask/smart-filter-mask.py without GIMP.
Run:  python3 -m unittest discover -s tests -q
The gi modules are faked, so these only prove the plug-in's own decisions; the
GIMP/GEGL API calls themselves are unverified until tried in GIMP 3.2."""
import importlib.util
import json
import os
import sys
import types
import unittest
from unittest import mock

PLUGIN = os.path.join(os.path.dirname(__file__), "..", "smart-objects",
                      "smart-objects.py")


def load_plugin():
    gi = types.ModuleType("gi")
    gi.require_version = lambda *a, **k: None
    repo = types.ModuleType("gi.repository")

    class PlugIn:
        __gtype__ = object()

    class GroupLayer:
        pass

    gimp = mock.MagicMock()
    gimp.PlugIn = PlugIn
    gimp.GroupLayer = GroupLayer
    gimp.ParasiteFlags.PERSISTENT = 1
    glib = mock.MagicMock()
    glib.get_user_cache_dir.return_value = "/tmp/cache-test"
    repo.Gimp, repo.Gegl, repo.GLib = gimp, mock.MagicMock(), glib
    repo.GObject, repo.Gio = mock.MagicMock(), mock.MagicMock()
    gi.repository = repo
    saved = {k: sys.modules.get(k) for k in ("gi", "gi.repository")}
    sys.modules["gi"], sys.modules["gi.repository"] = gi, repo
    try:
        spec = importlib.util.spec_from_file_location("smart_filter_mask_under_test", PLUGIN)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    return mod, repo


M, REPO = load_plugin()
B, E = M.BEGIN_OP, M.END_OP


def fake_filter(op, props=None):
    f = mock.MagicMock()
    f.get_operation_name.return_value = op
    f.get_name.return_value = op
    cfg = mock.MagicMock()
    cfg.get_property.side_effect = lambda k: (props or {}).get(k)
    f.get_config.return_value = cfg
    return f


def fake_layer(filters, tag="abc123abc123"):
    layer = mock.MagicMock()
    layer.get_filters.return_value = filters
    layer.get_width.return_value = 100
    layer.get_height.return_value = 80
    parasite = mock.MagicMock()
    parasite.get_data.return_value = json.dumps({"tag": tag}).encode() if tag else b"{}"
    layer.get_parasite.return_value = parasite if tag else None
    return layer


class OrderTests(unittest.TestCase):
    def test_bottom_first_list(self):
        self.assertFalse(M.end_needs_move([B, "gegl:blur", E]))
        self.assertTrue(M.end_needs_move([B, E, "gegl:blur"]))

    def test_top_first_list(self):
        self.assertFalse(M.end_needs_move([E, "gegl:blur", B]))
        self.assertTrue(M.end_needs_move(["gegl:blur", E, B]))

    def test_incomplete_pair(self):
        self.assertIsNone(M.end_needs_move([B, "gegl:blur"]))
        self.assertIsNone(M.end_needs_move([]))

    def test_only_pair(self):
        self.assertFalse(M.end_needs_move([B, E]))
        self.assertFalse(M.end_needs_move([E, B]))


class DebounceTests(unittest.TestCase):
    def test_first_sight_syncs_after_two_equal_ticks(self):
        d = M.Debounce()
        self.assertFalse(d.feed("a"))
        self.assertTrue(d.feed("a"))
        self.assertFalse(d.feed("a"))

    def test_stroke_in_progress_does_not_sync(self):
        d = M.Debounce()
        d.mark_synced("a")
        for sig in ("b", "c", "d"):
            self.assertFalse(d.feed(sig))
        self.assertTrue(d.feed("d"))

    def test_returning_to_synced_value_is_quiet(self):
        d = M.Debounce()
        d.mark_synced("a")
        self.assertFalse(d.feed("b"))
        self.assertFalse(d.feed("a"))
        self.assertFalse(d.feed("a"))


class LiveSyncTests(unittest.TestCase):
    def test_immediate_syncs_every_change_once(self):
        d = M.Debounce()
        self.assertTrue(d.feed("a", immediate=True))
        self.assertFalse(d.feed("a", immediate=True))
        self.assertTrue(d.feed("b", immediate=True))
        self.assertFalse(d.feed("b"))


class ReadPolicyTests(unittest.TestCase):
    def test_forced_or_active_reads(self):
        self.assertTrue(M.should_read_mask(True, False, 10, 10))
        self.assertTrue(M.should_read_mask(False, True, 10, 10))

    def test_inactive_never_reads_unforced(self):
        self.assertFalse(M.should_read_mask(False, False, 1000, 0))

    def test_unknown_reads_at_low_rate(self):
        self.assertFalse(M.should_read_mask(False, None, 1.0, 0.0))
        self.assertTrue(M.should_read_mask(False, None, 10.0, 0.0))


class PathTests(unittest.TestCase):
    def test_tags_unique_and_short(self):
        tags = {M.new_tag() for _ in range(200)}
        self.assertEqual(len(tags), 200)
        self.assertTrue(all(len(t) == 12 for t in tags))

    def test_path_uses_tag(self):
        self.assertEqual(M.mask_path_for("abc", "/x"), "/x/abc.hxm")

    def test_signature_changes_with_data(self):
        self.assertNotEqual(M.mask_signature(2, 2, b"\x00\x01\x02\x03"),
                            M.mask_signature(2, 2, b"\x00\x01\x02\x04"))
        self.assertNotEqual(M.mask_signature(2, 2, b"\x00" * 4), M.mask_signature(4, 1, b"\x00" * 4))


class MaskFileTests(unittest.TestCase):
    def test_header_layout_is_little_endian_and_exact(self):
        raw = M.mask_header(3, 2)
        self.assertEqual(len(raw), 40)
        self.assertEqual(raw[:4], b"HXM3")
        self.assertEqual(raw[4:20], bytes([3, 0, 0, 0, 2, 0, 0, 0, 3, 0, 0, 0, 2, 0, 0, 0]))
        self.assertEqual(raw[20:], bytes(20))

    def test_header_generation_and_dirty_rect(self):
        raw = M.mask_header(3, 2, gen=7, dirty=(1, 0, 2, 2))
        self.assertEqual(raw[20:40], bytes([7, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0, 0]))

    def test_file_generation_roundtrip(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.hxm")
            M.write_atomic(p, [M.mask_header(2, 1, gen=99), b"\x01\x02"])
            self.assertEqual(M.file_generation(p), 99)
            self.assertIsNone(M.file_generation(os.path.join(d, "missing.hxm")))
            open(p, "wb").write(b"junk")
            self.assertIsNone(M.file_generation(p))

    def test_diff_rect_is_exact(self):
        import random
        rnd = random.Random(5)
        for _ in range(300):
            w, h = rnd.randint(1, 200), rnd.randint(1, 60)
            a = bytearray(rnd.randrange(256) for _ in range(w * h))
            b = bytearray(a)
            pts = {(rnd.randrange(w), rnd.randrange(h)) for _ in range(rnd.randint(0, 5))}
            for x, y in pts:
                b[y * w + x] ^= 0x55
            want = None
            if pts:
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                want = (min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1)
            self.assertEqual(M.diff_rect(bytes(a), bytes(b), w, h), want)

    def test_window_helpers_roundtrip(self):
        w, h = 10, 6
        data = bytes(range(60))
        rect = (2, 1, 4, 3)
        win = M.extract_window(data, w, rect)
        self.assertEqual(len(win), 12)
        self.assertEqual(win[:4], bytes([12, 13, 14, 15]))
        buf = bytearray(data)
        M.patch_window(buf, w, rect, win)
        self.assertEqual(bytes(buf), data)
        M.patch_window(buf, w, rect, bytes([255] * 12))      # edited in place
        self.assertEqual(M.diff_rect(data, bytes(buf), w, h), rect)

    def test_band_rect_walks_the_whole_mask_in_bounded_pieces(self):
        w, h, y, seen, n = 9746, 3416, 0, 0, 0
        while True:
            (bx, by, bw, bh), nxt = M.band_rect(w, h, y)
            self.assertEqual((bx, bw, by), (0, w, y))
            self.assertLessEqual(bw * bh, 5_000_000)
            seen += bh
            n += 1
            y = nxt
            if y == 0:
                break
        self.assertEqual(seen, h)
        self.assertGreater(n, 5)
        self.assertEqual(M.band_rect(100, 50, 0), ((0, 0, 100, 50), 0))

    def test_fit_window_follows_motion_and_budget(self):
        d = (4000, 1500, 780, 370)
        # slow reads (0.3 ms per 8192 px): the window must shrink to the time budget
        slow = 5e-8
        r, c = M.fit_window(d, (3900, 1500), 9746, 3416, slow)
        self.assertEqual(c, (4390, 1685))
        self.assertLessEqual(r[2] * r[3], M.READ_BUDGET_S / slow + 128 * 64 * 100)
        self.assertEqual(r[0] % 128, 0)
        self.assertEqual(r[1] % 64, 0)
        # always contains the changed rectangle
        self.assertTrue(r[0] <= d[0] and r[1] <= d[1] and r[0] + r[2] >= d[0] + d[2] and r[1] + r[3] >= d[1] + d[3])
        # fast stroke gets more room than a slow one when reads are cheap
        fast, _ = M.fit_window(d, (3000, 1500), 9746, 3416, 1e-9)
        calm, _ = M.fit_window(d, (3990, 1500), 9746, 3416, 1e-9)
        self.assertGreater(fast[2] * fast[3], calm[2] * calm[3])
        # no history: still a window around the change
        r0, _ = M.fit_window(d, None, 9746, 3416, 1e-9)
        self.assertTrue(r0[2] > d[2])

    def test_band_budget_is_clamped(self):
        self.assertEqual(M.band_budget(1e-12), M.BAND_BYTES)
        self.assertEqual(M.band_budget(1e-3), 500_000)
        self.assertEqual(M.band_budget(None), M.BAND_BYTES)

    def test_expand_rect_is_clipped_and_tile_aligned(self):
        self.assertEqual(M.expand_rect((10, 10, 20, 20), 100, 100), (0, 0, 100, 100))
        x, y, w, h = M.expand_rect((1000, 1000, 100, 100), 5000, 5000)
        self.assertEqual((x % 128, y % 64), (0, 0))
        self.assertLessEqual(x, 1000 - 512)
        self.assertGreaterEqual(x + w, 1100 + 512)
        self.assertGreaterEqual(y + h, 1100 + 512)

    def test_atomic_write_replaces_and_leaves_no_temp(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub", "m.hxm")
            self.assertTrue(M.write_atomic(p, b"one"))
            self.assertTrue(M.write_atomic(p, b"two"))
            self.assertEqual(open(p, "rb").read(), b"two")
            self.assertEqual(os.listdir(os.path.dirname(p)), ["m.hxm"])

    def test_atomic_write_retries_on_windows_sharing_violation(self):
        import tempfile
        calls = []

        def flaky(src, dst):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("in use")
            os.replace(src, dst)

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.hxm")
            self.assertTrue(M.write_atomic(p, b"x", replace=flaky, sleep=lambda s: None))
            self.assertEqual(len(calls), 3)

    def test_atomic_write_gives_up_and_cleans_temp(self):
        import tempfile

        def never(src, dst):
            raise PermissionError("in use")

        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.hxm")
            self.assertFalse(M.write_atomic(p, b"x", replace=never, sleep=lambda s: None, tries=3))
            self.assertEqual(os.listdir(d), [])

    def test_prune_removes_only_old_cache_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            for n in ("old.hxm", "new.hxm", "legacy.png", "other.txt"):
                open(os.path.join(d, n), "wb").close()
            now = os.path.getmtime(os.path.join(d, "new.hxm"))
            for n in ("old.hxm", "legacy.png", "other.txt"):
                os.utime(os.path.join(d, n), (now - 100, now - 100))
            self.assertEqual(M.prune_cache(d, now=now, max_age=50), 2)
            self.assertEqual(sorted(os.listdir(d)), ["new.hxm", "other.txt"])

    def test_read_back_off_scales_with_cost(self):
        self.assertEqual(M.next_read_delay(0.2), 0.1)
        self.assertEqual(M.next_read_delay(1.0), 0.5)
        self.assertEqual(M.next_read_delay(1.0, 0), 0.0)


class ExportAndWatchTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "m.hxm")
        M._written.clear()
        self.layer = mock.MagicMock()

    def tearDown(self):
        M._written.clear()
        self.tmp.cleanup()

    def header(self):
        return M.MASK_HEADER.unpack(open(self.path, "rb").read(40))

    def test_generations_increase_and_dirty_needs_same_size(self):
        d1 = (4, 2, bytes(8))
        self.assertTrue(M.export_mask(self.layer, self.path, d1, (0, 0, 1, 1)))
        h1 = self.header()
        self.assertEqual(h1[6:], (0, 0, 0, 0))             # first write: dirty ignored
        self.assertTrue(M.export_mask(self.layer, self.path, d1, (1, 0, 2, 2)))
        h2 = self.header()
        self.assertEqual(h2[5], h1[5] + 1)
        self.assertEqual(h2[6:], (1, 0, 2, 2))
        self.assertTrue(M.export_mask(self.layer, self.path, (2, 2, bytes(4)), (0, 0, 2, 2)))
        self.assertEqual(self.header()[6:], (0, 0, 0, 0))  # size changed: unknown
        self.assertEqual(len(open(self.path, "rb").read()), 40 + 4)

    def state(self, data, win=None):
        st = M.LayerState(self.path)
        st.forced = False
        st.last = (4, 2, data)
        st.win = win
        return st

    def test_full_read_unchanged_does_not_sync(self):
        st = self.state(bytes(8))
        with mock.patch.object(M, "read_mask_signature", return_value=(True, (4, 2, bytes(8)))), \
                mock.patch.object(M, "sync_layer") as sync:
            M._watch_full(st, self.layer, mock.MagicMock(), (4, 2), 10.0)
        sync.assert_not_called()

    def test_full_read_change_syncs_with_exact_dirty_rect(self):
        st = self.state(bytes(8))
        new = bytes([0, 0, 0, 0, 0, 9, 0, 0])
        with mock.patch.object(M, "read_mask_signature", return_value=(True, (4, 2, new))), \
                mock.patch.object(M, "sync_layer") as sync:
            M._watch_full(st, self.layer, mock.MagicMock(), (4, 2), 10.0)
        sync.assert_called_once()
        self.assertEqual(sync.call_args[0][2], (1, 1, 1, 1))
        self.assertIsNotNone(st.win)

    def test_foreign_write_forgets_last_picture(self):
        M.export_mask(self.layer, self.path, (4, 2, bytes(8)))
        M._written[self.path] = (M._written[self.path][0] + 5,) + M._written[self.path][1:]  # file != ours
        st = self.state(bytes(8))
        with mock.patch.object(M, "read_mask_signature", return_value=(True, (4, 2, bytes(8)))), \
                mock.patch.object(M, "sync_layer") as sync:
            M._watch_full(st, self.layer, mock.MagicMock(), (4, 2), 10.0)
        sync.assert_called_once()                           # resent although the bytes are equal
        self.assertIsNone(sync.call_args[0][2])             # with no dirty rectangle: End redraws all

    def test_window_change_patches_in_place_and_reports_dirty(self):
        w, h = 256, 128
        data = bytes(w * h)
        st = self.state(data, win=(0, 0, 128, 64))
        st.last = (w, h, data)
        win = bytearray(128 * 64)
        win[5 * 128 + 7] = 200
        with mock.patch.object(M, "read_mask_window", return_value=bytes(win)), \
                mock.patch.object(M, "sync_layer") as sync:
            self.assertTrue(M._watch_window(st, self.layer, mock.MagicMock(), (w, h), 10.0))
        self.assertEqual(sync.call_args[0][2], (7, 5, 1, 1))
        self.assertIsInstance(st.last[2], bytearray)
        self.assertEqual(st.last[2][5 * w + 7], 200)

    def test_quiet_window_checks_a_band_and_slows_down(self):
        w, h = 256, 128
        st = self.state(bytes(w * h), win=(0, 0, 128, 64))
        st.last = (w, h, bytes(w * h))
        with mock.patch.object(M, "read_mask_window",
                               side_effect=lambda m, r: bytes(r[2] * r[3])) as rd, \
                mock.patch.object(M, "sync_layer") as sync:
            self.assertTrue(M._watch_window(st, self.layer, mock.MagicMock(), (w, h), 10.0))
        self.assertEqual(rd.call_count, 2)               # the window, then one band
        sync.assert_not_called()
        self.assertEqual(st.idle, 1)
        self.assertAlmostEqual(st.next_read, 10.02)

    def test_change_in_a_band_outside_the_window_is_found(self):
        w, h = 256, 128
        st = self.state(bytes(w * h), win=(0, 0, 128, 64))
        st.last = (w, h, bytes(w * h))

        def fake(mask, rect):
            b = bytearray(rect[2] * rect[3])
            if rect[1] == 0 and rect[2] == w:             # the band starting at row 0
                b[100 * 0 + 200] = 9                      # pixel (200, 0)
            return bytes(b)

        with mock.patch.object(M, "read_mask_window", side_effect=fake), \
                mock.patch.object(M, "sync_layer") as sync:
            M._watch_window(st, self.layer, mock.MagicMock(), (w, h), 10.0)
        self.assertEqual(sync.call_args[0][2], (200, 0, 1, 1))
        self.assertEqual(st.idle, 0)

    def test_idle_reads_only_a_band_and_polls_at_a_relaxed_pace(self):
        w, h = 256, 128
        st = self.state(bytes(w * h))
        st.last = (w, h, bytes(w * h))
        with mock.patch.object(M, "read_mask_window",
                               side_effect=lambda m, r: bytes(r[2] * r[3])) as rd, \
                mock.patch.object(M, "read_mask_data") as full, \
                mock.patch.object(M, "sync_layer") as sync:
            self.assertTrue(M._watch_idle(st, self.layer, mock.MagicMock(), (w, h), 10.0))
        self.assertEqual(rd.call_count, 1)
        full.assert_not_called()
        sync.assert_not_called()
        self.assertAlmostEqual(st.next_read, 10.0 + M.IDLE_BAND_S)

    def test_idle_change_starts_painting_mode(self):
        w, h = 256, 128
        st = self.state(bytes(w * h))
        st.last = (w, h, bytes(w * h))

        def fake(mask, rect):
            b = bytearray(rect[2] * rect[3])
            b[3] = 7
            return bytes(b)

        with mock.patch.object(M, "read_mask_window", side_effect=fake), \
                mock.patch.object(M, "sync_layer") as sync:
            M._watch_idle(st, self.layer, mock.MagicMock(), (w, h), 10.0)
        self.assertEqual(sync.call_args[0][2], (3, 0, 1, 1))
        self.assertIsNotNone(st.win)
        self.assertGreater(st.win_until, 10.0)

    def test_first_sight_moves_end_on_top(self):
        st = M.LayerState("p")
        lyr = mock.MagicMock()
        lyr.get_width.return_value, lyr.get_height.return_value = 4, 2
        st.geom = (4, 2)
        st.forced = False
        with mock.patch.object(M, "_reorder") as ro, \
                mock.patch.object(M, "mask_is_active", return_value=False), \
                mock.patch.object(M, "should_read_mask", return_value=False):
            M.watch_layer(st, mock.MagicMock(), lyr, 1.0, [True])
            M.watch_layer(st, mock.MagicMock(), lyr, 2.0, [True])
        self.assertEqual(ro.call_count, 1)

    def test_leaving_the_mask_verifies_without_rewriting_an_unchanged_mask(self):
        w, h = 4, 2
        data = bytes(w * h)
        st = M.LayerState("p")
        st.fresh, st.forced, st.geom = False, False, (w, h)
        st.last, st.was_active = (w, h, data), True
        lyr = mock.MagicMock()
        lyr.get_width.return_value, lyr.get_height.return_value = w, h
        with mock.patch.object(M, "mask_is_active", return_value=False), \
                mock.patch.object(M, "read_mask_signature", return_value=(True, (w, h, data))) as rd, \
                mock.patch.object(M, "sync_layer") as sync:
            M.watch_layer(st, mock.MagicMock(), lyr, 100.0, [False])
        rd.assert_called_once()
        sync.assert_not_called()
        self.assertFalse(st.verify)
        self.assertFalse(st.forced)

    def test_window_failure_falls_back_to_full_read(self):
        st = self.state(bytes(8), win=(0, 0, 4, 2))
        with mock.patch.object(M, "read_mask_window", side_effect=ValueError("boom")):
            self.assertFalse(M._watch_window(st, self.layer, mock.MagicMock(), (4, 2), 10.0))
        self.assertIsNone(st.win)


class OrphanEndTests(unittest.TestCase):
    class _Img:
        def undo_freeze(self): return True
        def undo_thaw(self): return True

    class _Layer:
        def __init__(self): self.img = OrphanEndTests._Img()
        def get_image(self): return self.img

    class _End:
        deleted = False
        def delete(self): self.deleted = True

    def _run(self, begin, tag):
        layer, end = self._Layer(), self._End()
        old = (M.find_filters, M._read_tag)
        M.find_filters = lambda l: (begin, end)
        M._read_tag = lambda l: tag
        try:
            return M.cleanup_orphan_end(layer), end.deleted
        finally:
            M.find_filters, M._read_tag = old

    def test_leftover_end_after_undo_is_removed(self):
        self.assertEqual(self._run(None, None), (True, True))

    def test_working_end_is_kept(self):
        self.assertEqual(self._run(object(), "t"), (False, False))
        self.assertEqual(self._run(object(), None), (False, False))

    def test_tag_left_behind_by_a_failed_parasite_undo_does_not_keep_end(self):
        self.assertEqual(self._run(None, "t"), (True, True))


class GuardedReadTests(unittest.TestCase):
    class _Buf:
        """value at (x, y) = (x + 3 * y) % 251; counts the get() calls"""
        def __init__(self, log, kill_at=None, mask=None):
            self.log, self.kill_at, self.mask = log, kill_at, mask

        def get(self, rect, *a):
            x, y, w, h = rect
            self.log.append(rect)
            if self.kill_at is not None and len(self.log) >= self.kill_at:
                self.mask.attached = False       # Ctrl+Z happens during the read
            return bytes((x + i + 3 * (y + j)) % 251 for j in range(h) for i in range(w))

    class _Mask:
        attached = True

        def __init__(self, log, kill_at=None):
            self.buf = GuardedReadTests._Buf(log, kill_at, self)

        def is_attached(self): return self.attached
        def get_buffer(self): return self.buf

    def setUp(self):
        M.Gegl.Rectangle.new = lambda x, y, w, h: (x, y, w, h)
        M._alive_at[0] = 0.0

    @staticmethod
    def _expect(x, y, w, h):
        return bytes((x + i + 3 * (y + j)) % 251 for j in range(h) for i in range(w))

    def test_narrow_read_is_joined_in_row_chunks(self):
        log = []
        data = M._read_grey(self._Mask(log), 0, 0, 1000, 640)
        self.assertEqual(data, self._expect(0, 0, 1000, 640))
        self.assertGreater(len(log), 1)
        self.assertTrue(all(r[2] * r[3] <= M.CHUNK_PX for r in log))

    def test_wide_read_is_split_in_columns_and_reassembled(self):
        log = []
        data = M._read_grey(self._Mask(log), 100, 64, 5000, 130)
        self.assertEqual(data, self._expect(100, 64, 5000, 130))
        self.assertTrue(all(r[2] <= M.CHUNK_COLS for r in log))
        self.assertGreater(len(log), 3)

    def test_removed_mask_is_never_read(self):
        log = []
        m = self._Mask(log)
        m.attached = False
        with self.assertRaises(M.MaskGone):
            M._read_grey(m, 0, 0, 1000, 640)
        self.assertEqual(log, [])

    def test_mask_removed_during_a_read_stops_it_at_the_next_chunk(self):
        log = []
        m = self._Mask(log, kill_at=2)
        with self.assertRaises(M.MaskGone):
            M._read_grey(m, 0, 0, 1000, 6400)
        self.assertEqual(len(log), 2)       # no chunk is fetched after the removal was seen


class GuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        g = types.ModuleType("gi")
        g.require_version = lambda *a, **k: None
        repo = types.ModuleType("gi.repository")
        gimp = mock.MagicMock()
        gimp.PlugIn = type("PlugIn", (), {"__gtype__": object()})
        glib = mock.MagicMock()
        glib.get_user_cache_dir.return_value = "/tmp/cache-test"
        repo.Gimp, repo.GLib = gimp, glib
        g.repository = repo
        saved = {k: sys.modules.get(k) for k in ("gi", "gi.repository")}
        sys.modules["gi"], sys.modules["gi.repository"] = g, repo
        try:
            path = os.path.join(os.path.dirname(PLUGIN), "..", "smart-filter-mask-guard",
                                "smart-filter-mask-guard.py")
            spec = importlib.util.spec_from_file_location("guard_under_test", path)
            cls.G = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.G)
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

    def test_restart_only_when_the_heartbeat_is_stale_and_grace_is_over(self):
        G = self.G
        t = 1000.0
        self.assertFalse(G.should_restart(None, t + 5, t, 0.0))                  # just started
        self.assertFalse(G.should_restart(t + 30, t + 33, t, 0.0))               # fresh heartbeat
        self.assertTrue(G.should_restart(t + 10, t + 40, t, 0.0))                # stale
        self.assertTrue(G.should_restart(None, t + 40, t, 0.0))                  # never seen
        self.assertFalse(G.should_restart(t + 10, t + 40, t, t + 30))            # tried 10 s ago


class SyncTests(unittest.TestCase):
    def test_repairs_foreign_mask_path_and_exports_to_local_path(self):
        end = fake_filter(E, {"mask-path": "/home/other/old.png"})
        layer = fake_layer([fake_filter(B), end])
        with mock.patch.object(M, "export_mask", return_value=True) as exp, \
                mock.patch.object(M, "refresh_layer"):
            self.assertTrue(M.sync_layer(layer))
        want = M.mask_path_for("abc123abc123")
        exp.assert_called_once_with(layer, want, None, None)
        end.get_config().set_property.assert_called_with("mask-path", want)
        end.update.assert_called()

    def test_no_repair_when_path_matches(self):
        want = M.mask_path_for("abc123abc123")
        end = fake_filter(E, {"mask-path": want})
        layer = fake_layer([fake_filter(B), end])
        with mock.patch.object(M, "export_mask", return_value=True), mock.patch.object(M, "refresh_layer"):
            M.sync_layer(layer)
        end.get_config().set_property.assert_not_called()

    def test_falls_back_to_configured_path_without_tag(self):
        end = fake_filter(E, {"mask-path": "/some/m.png"})
        layer = fake_layer([fake_filter(B), end], tag=None)
        with mock.patch.object(M, "export_mask", return_value=True) as exp, mock.patch.object(M, "refresh_layer"):
            M.sync_layer(layer)
        exp.assert_called_once_with(layer, "/some/m.png", None, None)

    def test_failed_export_does_not_refresh(self):
        layer = fake_layer([fake_filter(B), fake_filter(E, {"mask-path": "/m.png"})])
        with mock.patch.object(M, "export_mask", return_value=False), \
                mock.patch.object(M, "refresh_layer") as ref:
            self.assertFalse(M.sync_layer(layer))
        ref.assert_not_called()


class EnsureEndLastTests(unittest.TestCase):
    def test_noop_when_already_last(self):
        layer = fake_layer([fake_filter(B), fake_filter("gegl:blur"), fake_filter(E)])
        self.assertFalse(M.ensure_end_last(layer))
        layer.append_filter.assert_not_called()

    def test_recreates_end_after_new_filter(self):
        end = fake_filter(E, {"tag": "t", "mask-path": "/m.png", "amount": 0.5})
        layer = fake_layer([fake_filter(B), end, fake_filter("gegl:blur")])
        self.assertTrue(M.ensure_end_last(layer))
        end.delete.assert_called_once()
        layer.append_filter.assert_called_once()


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.proc = mock.MagicMock()
        self.image = mock.MagicMock()

    def test_add_refuses_when_ops_missing_and_touches_nothing(self):
        REPO.Gimp.DrawableFilter.new.return_value = None
        layer = fake_layer([])
        M.add_filter_mask(self.proc, self.image, layer)
        status = self.proc.new_return_values.call_args[0][0]
        self.assertIs(status, REPO.Gimp.PDBStatusType.EXECUTION_ERROR)
        layer.append_filter.assert_not_called()
        layer.add_mask.assert_not_called()
        self.image.undo_group_start.assert_not_called()

    def test_add_refuses_when_already_present(self):
        REPO.Gimp.DrawableFilter.new.return_value = fake_filter(B)
        layer = fake_layer([fake_filter(B), fake_filter(E)])
        M.add_filter_mask(self.proc, self.image, layer)
        layer.append_filter.assert_not_called()

    def test_add_happy_path(self):
        REPO.Gimp.DrawableFilter.new.return_value = fake_filter(B)
        layer = fake_layer([])
        layer.get_mask.return_value = None
        with mock.patch.object(M, "export_mask", return_value=True), mock.patch.object(M, "refresh_layer"):
            M.add_filter_mask(self.proc, self.image, layer)
        self.assertEqual(layer.append_filter.call_count, 2)
        layer.set_apply_mask.assert_called_with(False)
        layer.attach_parasite.assert_called_once()
        self.image.undo_group_start.assert_called_once()
        self.image.undo_group_end.assert_called_once()
        status = self.proc.new_return_values.call_args[0][0]
        self.assertIs(status, REPO.Gimp.PDBStatusType.SUCCESS)

    def test_add_reports_failed_mask_export(self):
        REPO.Gimp.DrawableFilter.new.return_value = fake_filter(B)
        layer = fake_layer([])
        layer.get_mask.return_value = mock.MagicMock()
        with mock.patch.object(M, "export_mask", return_value=False):
            M.add_filter_mask(self.proc, self.image, layer)
        layer.append_filter.assert_not_called()
        self.image.undo_group_end.assert_called_once()

    def test_remove_deletes_everything(self):
        b, e = fake_filter(B), fake_filter(E, {"mask-path": "/nonexistent/m.png"})
        layer = fake_layer([b, e])
        layer.get_mask.return_value = mock.MagicMock()
        M.remove_filter_mask(self.proc, self.image, layer)
        b.delete.assert_called_once()
        e.delete.assert_called_once()
        layer.remove_mask.assert_called_once()
        layer.detach_parasite.assert_called_once()

    def test_remove_without_mask_is_an_error(self):
        layer = fake_layer([])
        M.remove_filter_mask(self.proc, self.image, layer)
        status = self.proc.new_return_values.call_args[0][0]
        self.assertIs(status, REPO.Gimp.PDBStatusType.EXECUTION_ERROR)


class MergedPluginTests(unittest.TestCase):
    def test_no_name_clash_between_features(self):
        self.assertNotEqual(M.SYNC_PROC, M.FM_SYNC_PROC)
        self.assertNotEqual(M.WATCHER_PROC, M.FM_WATCHER_PROC)
        self.assertEqual(M.WATCHER_PROC, "smart-object-watcher")

    def test_filter_mask_procs_are_registered(self):
        class P(M.SmartObjects):
            pass
        names = M.SmartObjects.do_query_procedures(P.__new__(P))
        for n in M.FM_PROCS:
            self.assertIn(n, names)
        self.assertNotIn(M.FM_WATCHER_PROC, names)   # one watcher serves both features

    def test_menu_is_under_smart_object(self):
        self.assertTrue(M.FM_MENU.startswith(M.MENU + "/"))
        self.assertTrue(M.FM_LAYERS_MENU.startswith(M.LAYERS_MENU + "/"))

    def test_mask_gone_is_silent(self):
        with mock.patch("sys.stderr") as err:
            M._log_error("x", M.MaskGone("gone"))
            err.write.assert_not_called()

    def test_run_dispatches_filter_mask(self):
        proc = mock.MagicMock()
        proc.get_name.return_value = M.FM_REMOVE_PROC
        layer = mock.MagicMock()
        with mock.patch.object(M, "remove_filter_mask", return_value="ok") as rm:
            self.assertEqual(M.run(proc, None, mock.MagicMock(), [layer], None, None), "ok")
            rm.assert_called_once()


if __name__ == "__main__":
    unittest.main()
