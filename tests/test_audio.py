"""Audio plumbing with a fake sounddevice module: the macOS player and microphone, the resampler, and the voice
service's Mic and Speaker on top of the platform layer. Needs numpy (and scipy for the resampler): run with the
voice environment's Python. No real audio device is opened."""
import sys, threading, time, types, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolate  # noqa: F401,E402

try:
    import numpy as np
except ImportError:                      # the system Python may not have numpy
    np = None
try:
    import scipy  # noqa: F401
except ImportError:
    scipy = None

import jarvis_platform as PL  # noqa: E402


def fake_sounddevice(refuse_16k=False):
    sd = types.ModuleType("sounddevice")

    class CallbackStop(Exception):
        pass

    class Stream:
        instances = []

        def __init__(self, samplerate, channels, dtype, callback, finished_callback=None, **kw):
            if refuse_16k and samplerate == 16000 and type(self).__name__ == "InputStream":
                raise RuntimeError("Invalid sample rate")
            self.samplerate, self.dtype, self.callback, self.finished = samplerate, dtype, callback, finished_callback
            self.kw, self.active, self.aborted, self.closed = kw, False, False, False
            Stream.instances.append(self)

        def start(self):
            self.active = True

        def abort(self):
            self.active, self.aborted = False, True
            if self.finished:
                self.finished()

        def close(self):
            self.closed = True

        def pull(self, frames):
            """What PortAudio does: ask the callback for `frames` samples. False once it stopped."""
            out = np.zeros((frames, 1), np.float32)
            try:
                self.callback(out, frames, None, None)
            except CallbackStop:
                self.active = False
                if self.finished:
                    self.finished()
                return out, False
            return out, True

    class OutputStream(Stream):
        pass

    class InputStream(Stream):
        pass

    sd.CallbackStop, sd.OutputStream, sd.InputStream, sd.Stream = CallbackStop, OutputStream, InputStream, Stream
    sd.query_devices = lambda kind=None: {"default_samplerate": 48000.0}
    return sd


@unittest.skipIf(np is None, "needs numpy (use the voice environment's Python)")
class QueueFrames(unittest.TestCase):
    def test_fixed_frames(self):
        got = []
        q = PL._QueueFrames(1280, got.append)
        q.feed(np.arange(1000, dtype=np.int16))
        self.assertEqual(got, [])
        q.feed(np.arange(2000, dtype=np.int16))
        self.assertEqual([len(f) for f in got], [1280, 1280])
        self.assertEqual(len(q.buf), 440)
        self.assertEqual(int(got[0][999]), 999)
        self.assertEqual(int(got[0][1000]), 0)          # second block starts right after the first


@unittest.skipIf(np is None or scipy is None, "needs numpy and scipy")
class Resample(unittest.TestCase):
    def check(self, src, f=1000.0, block_ms=80):
        r = PL.Resampler(src, 16000)
        t = np.arange(int(src * 2)) / src
        x = (0.5 * np.sin(2 * np.pi * f * t)).astype(np.float32)
        n = int(src * block_ms / 1000)
        y = np.concatenate([r(x[i:i + n]) for i in range(0, len(x), n)])
        self.assertLess(abs(len(y) - 32000), 3)                          # two seconds at 16 kHz
        spec = np.abs(np.fft.rfft(y[4000:20000] * np.hanning(16000)))
        peak = np.argmax(spec) * 16000 / 16000
        self.assertLess(abs(peak - f), 2)
        # no clicks at block edges: the signal stays a smooth sine (small sample-to-sample steps)
        self.assertLess(float(np.max(np.abs(np.diff(y[4000:])))), 2 * np.pi * f / 16000 * 0.5 * 1.2)

    def test_48k(self):
        self.check(48000)

    def test_44k1(self):
        self.check(44100, f=440.0, block_ms=23)

    def test_aliasing_removed(self):
        r = PL.Resampler(48000, 16000)
        t = np.arange(48000) / 48000
        y = r((0.5 * np.sin(2 * np.pi * 12000 * t)).astype(np.float32))   # above 8 kHz: must not fold back
        self.assertLess(float(np.sqrt(np.mean(y[2000:] ** 2))), 0.01)


@unittest.skipIf(np is None, "needs numpy")
class MacPlayer(unittest.TestCase):
    def setUp(self):
        self.sd = fake_sounddevice()
        self.p = isolate.modules(sounddevice=self.sd)
        self.p.__enter__()

    def tearDown(self):
        self.p.__exit__()

    def test_plays_everything_then_finishes(self):
        pl = PL.MacOS().player(24000)
        self.assertIsNone(pl.pid)                        # nothing for another process to kill
        pl.write(np.linspace(-1, 1, 1000, dtype=np.float32))
        s = self.sd.Stream.instances[-1]
        self.assertEqual((s.samplerate, s.dtype), (24000, "float32"))
        self.assertTrue(pl.alive())
        a, more = s.pull(600)
        self.assertTrue(more)
        b, more = s.pull(600)
        self.assertFalse(more)
        played = np.concatenate([a[:, 0], b[:400, 0]])
        self.assertTrue(np.allclose(played, np.linspace(-1, 1, 1000)))
        self.assertTrue(np.all(b[400:] == 0))
        pl.wait()
        self.assertFalse(pl.alive())
        self.assertTrue(s.closed)

    def test_stop_cuts_off(self):
        pl = PL.MacOS().player(24000)
        pl.write(np.ones(48000, np.float32))
        s = self.sd.Stream.instances[-1]
        s.pull(512)
        pl.stop()
        self.assertTrue(s.aborted)
        self.assertFalse(pl.alive())
        t = threading.Thread(target=pl.wait)
        t.start()
        t.join(1)
        self.assertFalse(t.is_alive())

    def test_stop_before_write_never_starts(self):
        n = len(self.sd.Stream.instances)
        pl = PL.MacOS().player(24000)
        pl.stop()
        pl.write(np.ones(100, np.float32))
        self.assertEqual(len(self.sd.Stream.instances), n)
        pl.wait()

    def test_play_once(self):
        n = len(self.sd.Stream.instances)
        PL.MacOS().play_once(np.zeros(10, np.float32))
        self.assertEqual(len(self.sd.Stream.instances), n + 1)
        self.sd.Stream.instances[-1].pull(64)


@unittest.skipIf(np is None, "needs numpy")
class MacMic(unittest.TestCase):
    def test_direct_16k(self):
        sd = fake_sounddevice()
        got = []
        with isolate.modules(sounddevice=sd):
            src = PL.MacOS().open_mic(16000, 1280, got.append)
        s = sd.Stream.instances[-1]
        self.assertEqual((s.samplerate, s.dtype, s.kw["blocksize"]), (16000, "int16", 1280))
        self.assertTrue(src.alive())
        s.callback(np.arange(1280, dtype=np.int16).reshape(-1, 1), 1280, None, None)
        s.callback(np.arange(640, dtype=np.int16).reshape(-1, 1), 640, None, None)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0].dtype, np.int16)
        src.close()
        self.assertFalse(src.alive())

    @unittest.skipIf(scipy is None, "needs scipy")
    def test_resampled_when_16k_refused(self):
        sd = fake_sounddevice(refuse_16k=True)
        got = []
        with isolate.modules(sounddevice=sd):
            PL.MacOS().open_mic(16000, 1280, got.append)
        s = sd.Stream.instances[-1]
        self.assertEqual((s.samplerate, s.dtype), (48000, "float32"))
        t = np.arange(48000) / 48000
        x = (0.3 * np.sin(2 * np.pi * 500 * t)).astype(np.float32)
        for i in range(0, len(x), 3840):
            s.callback(x[i:i + 3840].reshape(-1, 1), 3840, None, None)
        self.assertGreaterEqual(len(got), 12)            # one second at 16 kHz = 12.5 frames
        self.assertTrue(all(len(f) == 1280 and f.dtype == np.int16 for f in got))
        self.assertGreater(int(np.abs(np.concatenate(got[2:])).max()), 8000)


@unittest.skipIf(np is None, "needs numpy (use the voice environment's Python)")
class VoiceClasses(unittest.TestCase):
    """jarvis_voice's Mic and Speaker on a fake platform: the same code runs on Linux and macOS."""

    @classmethod
    def setUpClass(cls):
        import jarvis_voice
        cls.V = jarvis_voice

    def test_mic_queue(self):
        V = self.V

        class Src:
            def __init__(self, rate, frame, on_frame):
                self.on_frame, self.closed = on_frame, False
                self.args = (rate, frame)

            def alive(self):
                return not self.closed

            def close(self):
                self.closed = True

        made = []
        fake = types.SimpleNamespace(open_mic=lambda *a: made.append(Src(*a)) or made[-1])
        with mock.patch.object(V, "OS", fake):
            m = V.Mic()
            self.assertFalse(m.open_)
            m.open()
            self.assertTrue(m.open_)
            self.assertEqual(made[0].args, (V.RATE, V.FRAME))
            m.open()                                     # already open: no second source
            self.assertEqual(len(made), 1)
            f = np.ones(V.FRAME, np.int16)
            made[0].on_frame(f)
            self.assertIs(m.read(0.1), f)
            for _ in range(300):                         # overflow drops the oldest, never blocks
                made[0].on_frame(f)
            self.assertEqual(m.q.qsize(), 250)
            m.close()
            self.assertTrue(made[0].closed)
            self.assertFalse(m.open_)
            self.assertEqual(m.q.qsize(), 0)
            self.assertRaises(RuntimeError, m.read, 0.05)

    def test_mic_clipping_lowers_gain(self):
        V = self.V
        fake = types.SimpleNamespace(input_gain=lambda: 60, set_input_gain=mock.Mock())
        with mock.patch.object(V, "OS", fake):
            m = V.Mic()
            for _ in range(100):
                m.watch_level(np.full(V.FRAME, 32767, np.int16))
            fake.set_input_gain.assert_called_once_with(50)

    def test_speaker_pipeline(self):
        V = self.V
        import jarvis as J

        class Player:
            made = []

            def __init__(self, rate, pid=None):
                self.rate, self.pid, self.data, self.stopped = rate, pid, None, False
                self.finished = threading.Event()
                Player.made.append(self)

            def write(self, s):
                self.data = s

            def wait(self):
                self.finished.wait(5)

            def alive(self):
                return not self.finished.is_set()

            def stop(self):
                self.stopped = True
                self.finished.set()

        cfg = J.load_config()
        cfg["voice"] = dict(cfg["voice"], engine="piper")      # no Kokoro model needed
        started = []
        fake = types.SimpleNamespace(player=lambda rate: Player(rate))
        with mock.patch.object(V, "OS", fake):
            sp = V.Speaker(cfg, on_start=lambda text, dur: started.append((text, round(dur, 2))))
            self.assertIsNone(sp.kokoro)
            with sp.lock:
                sp.pending += 1
            sp.play_q.put((sp.gen, "Hello there.", np.zeros(24000, np.float32), 24000))
            for _ in range(100):
                if Player.made:
                    break
                time.sleep(0.02)
            p = Player.made[-1]
            for _ in range(100):
                if p.data is not None:
                    break
                time.sleep(0.02)
            self.assertEqual(started, [("Hello there.", 1.0)])
            self.assertEqual(p.rate, 24000)
            self.assertTrue(sp.busy())
            self.assertFalse((J.STATE / "speech.json").exists())     # no pid: nothing written for `jarvis shush`
            sp.stop()                                                 # cuts it off
            self.assertTrue(p.stopped)
            for _ in range(100):
                if not sp.busy():
                    break
                time.sleep(0.02)
            self.assertFalse(sp.busy())

    def test_play_once_goes_through_platform(self):
        V = self.V
        fake = types.SimpleNamespace(play_once=mock.Mock())
        with mock.patch.object(V, "OS", fake):
            V.play_once(V.CHIME_DONE)
        fake.play_once.assert_called_once()
        self.assertEqual(fake.play_once.call_args[0][1], 24000)


if __name__ == "__main__":
    unittest.main()
