import json
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest import mock
import wave

import audio_archive as a


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.wav = self.root / 'meeting.wav'
        with wave.open(str(self.wav), 'wb') as f:
            f.setparams((2, 2, 48000, 0, 'NONE', 'not compressed'))
            f.writeframes(b''.join(struct.pack('<hh', i % 2000, -(i % 1700)) for i in range(4800)))

    def test_roundtrip_updates_links_and_preserves_signal(self):
        digest = a.pcm_hash(self.wav)
        folder = self.wav.with_suffix('')
        folder.mkdir()
        notes = folder / 'meeting.meeting.md'
        notes.write_text('[Audio](../meeting.wav)')
        flac = a.archive_wav(self.wav)
        self.assertFalse(self.wav.exists())
        self.assertEqual(a.pcm_hash(flac), digest)
        self.assertIn('meeting.flac', notes.read_text())
        self.assertEqual(json.loads((self.root / 'meeting.audio-archive.json').read_text())['channels'], 2)

    def test_mismatch_never_deletes_wav_or_updates_references(self):
        original = self.wav.read_bytes()
        with mock.patch.object(a, 'pcm_hash', side_effect=['original', 'different']):
            with self.assertRaisesRegex(ValueError, 'differs'):
                a.archive_wav(self.wav)
        self.assertEqual(self.wav.read_bytes(), original)
        self.assertFalse(self.wav.with_suffix('.flac').exists())
        self.assertEqual(list(self.root.glob('.*.flac')), [])

    def test_existing_unrelated_flac_is_not_overwritten(self):
        other = self.root / 'other.wav'
        other.write_bytes(self.wav.read_bytes())
        flac = a.archive_wav(other)
        target = self.wav.with_suffix('.flac')
        target.write_bytes(flac.read_bytes())
        before = target.read_bytes()
        with mock.patch.object(a, 'pcm_hash', side_effect=['different', 'old']):
            with self.assertRaises(ValueError):
                a.archive_wav(self.wav)
        self.assertEqual(target.read_bytes(), before)
        self.assertTrue(self.wav.exists())

    def test_retry_reuses_verified_flac(self):
        with mock.patch.object(a, 'update_references', side_effect=OSError('disk error')):
            with self.assertRaises(OSError):
                a.archive_wav(self.wav)
        self.assertTrue(self.wav.exists())
        self.assertTrue(self.wav.with_suffix('.flac').exists())
        self.assertTrue(a.archive_wav(self.wav).exists())
        self.assertFalse(self.wav.exists())

    def test_changed_source_is_retained(self):
        real_hash = a.pcm_hash
        def changed(path):
            digest = real_hash(path)
            if path == self.wav:
                with path.open('ab') as f:
                    f.write(b'changed')
            return digest
        with mock.patch.object(a, 'pcm_hash', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'changed'):
                a.archive_wav(self.wav)
        self.assertTrue(self.wav.exists())

    def test_nonstandard_three_channel_layout_survives(self):
        self.wav.unlink()
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'aevalsrc=sin(440*2*PI*t)|sin(660*2*PI*t)|sin(120*2*PI*t):s=48000:c=2.1',
                        '-t', '0.1', '-c:a', 'pcm_s16le', str(self.wav)], check=True)
        before = a.pcm_hash(self.wav)
        target = a.archive_wav(self.wav)
        self.assertEqual(a.probe(target)['channel_layout'], '2.1')
        self.assertEqual(a.pcm_hash(target), before)

    def test_capture_parts_are_never_archived(self):
        part = self.root / 'meeting.mic.wav'
        self.wav.rename(part)
        with self.assertRaises(ValueError):
            a.archive_wav(part)
        self.assertTrue(part.exists())

if __name__ == '__main__':
    unittest.main()
