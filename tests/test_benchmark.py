"""Test the oracle and reader independently of the ShipReady modules."""

import json
import struct
import unittest
import zlib

from qa.benchmark import CheckFailure, load_truth, parse_events, png_dimensions, summarize


def chunk(name: bytes, body: bytes) -> bytes:
    return struct.pack('>I', len(body)) + name + body + struct.pack('>I', zlib.crc32(name + body))


def small_png() -> bytes:
    hdr = struct.pack('>IIBBBBB', 2, 1, 8, 2, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', hdr) + chunk(b'IDAT', zlib.compress(b'\x00\x03\x02\x01\xf0\xe0\xd0')) + chunk(b'IEND', b'')


class IndependentBenchmarkTests(unittest.TestCase):
    def test_truth_covers_both_fixtures_and_distinguishes_control(self):
        oracle = load_truth()
        self.assertEqual(oracle.keys(), {'good', 'faulty'})
        self.assertEqual(set(oracle['good']), set(oracle['faulty']))
        self.assertEqual(set(oracle['good'].values()), {'PASS'})
        self.assertEqual(sum(s == 'FAIL' for s in oracle['faulty'].values()), 6)

    def test_metrics_keep_unresolved_out_of_pass_and_recall_denominator(self):
        truth = {'a': 'PASS', 'b': 'FAIL', 'c': 'PASS', 'd': 'FAIL', 'e': 'PASS', 'f': 'FAIL'}
        actual = {'a': 'FAIL', 'b': 'FAIL', 'c': 'PASS', 'd': 'PASS', 'e': 'BLOCKED'}
        out = summarize(truth, actual)
        self.assertEqual(tuple(out[key] for key in ('tp', 'tn', 'fp', 'fn', 'unresolved')), (1, 1, 1, 1, 2))
        self.assertAlmostEqual(out['completion_rate'], 4 / 6)
        self.assertAlmostEqual(out['precision'], .5)
        self.assertAlmostEqual(out['recall'], 1 / 3)
        self.assertAlmostEqual(out['f1'], .4)

    def test_undefined_precision_is_not_replaced_with_full_score(self):
        metrics = summarize({'a': 'FAIL'}, {'a': 'UNVERIFIED'})
        self.assertIsNone(metrics['precision'])
        self.assertIsNone(metrics['f1'])
        self.assertEqual(metrics['recall'], 0.0)

    def test_complete_and_corrupt_screenshot(self):
        png = small_png()
        self.assertEqual(png_dimensions(png), (2, 1))
        for candidate in (png[:-6], png[:-1] + b'\xff', b'\x89PNG\r\n\x1a\n', b'bad'):
            with self.subTest(candidate=candidate[:8]), self.assertRaises(CheckFailure):
                png_dimensions(candidate)

    def test_event_replay_parser(self):
        event = {'type': 'stage', 'message': '浏览器已启动', 'ts': '2026-12-21T01:23:45Z'}
        encoded = b': waiting\r\n\r\nid: 1\r\ndata: ' + json.dumps(event).encode() + b'\r\n\r\n'
        self.assertEqual(parse_events(encoded), [event])
        with self.assertRaises(CheckFailure):
            parse_events(b'data: {"status": "PASS"}\n\n')


if __name__ == '__main__':
    unittest.main()
