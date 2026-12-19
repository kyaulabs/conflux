#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Stdlib contracts only: no learned inference, third-party imports or audio."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("conflux_analyze_bpm", Path(__file__).resolve().parents[1] / "tools/timing/analyze_bpm.py")
bpm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bpm)


class AnalyzeBpmTest(unittest.TestCase):
    def test_doubled_subdivision_preserves_the_confirmed_original_bar_clock(self):
        period = .275
        initial = [round(index * period * bpm.FPS) for index in range(13)]
        dense = [round((12 + index / 2) * period * bpm.FPS) for index in range(1, 49)]
        ticks = initial + dense
        original_bars = initial[::4] + dense[7::8]
        beats = [tick / bpm.FPS for tick in ticks]
        bars = [tick / bpm.FPS for tick in original_bars]
        beat_logits = [-9.] * (ticks[-1] + 1)
        downbeat_logits = beat_logits.copy()
        for tick in ticks:
            beat_logits[tick] = 4.
        for tick in original_bars:
            downbeat_logits[tick] = 4.
        span = [(0, len(beat_logits))]

        primary = [tick / bpm.FPS for tick in initial + dense[1::2]]
        self.assertEqual(bpm.remove_fast_subdivisions(beats, bars, beat_logits, downbeat_logits, span),
                         (primary, bars))

        # A genuine doubling creates the missing half-bar downbeat evidence.
        true_bars = initial[::4] + dense[3::4]
        for tick in true_bars:
            downbeat_logits[tick] = 4.
        true_bars = [tick / bpm.FPS for tick in true_bars]
        self.assertEqual(bpm.remove_fast_subdivisions(beats, true_bars, beat_logits, downbeat_logits, span),
                         (beats, true_bars))

    def test_doubling_can_start_on_a_new_bar_phase(self):
        period = .275
        anchor_beats = 13
        start = 2 * (anchor_beats - 1)
        end = start + 48
        slots = [round(slot * period / 2 * bpm.FPS) for slot in range(end + 1)]
        primary = slots[::2]
        dense = primary[:anchor_beats] + slots[start + 1:]
        old_bars = slots[::8]
        beat_logits = [-9.] * (dense[-1] + 1)
        for tick in dense:
            beat_logits[tick] = 4.
        span = [(0, len(beat_logits))]
        beats = [tick / bpm.FPS for tick in dense]

        # The older bar phase still has model support. New bars can land on
        # either a primary beat or a subdivision, including near the window end.
        for offset in (1, 2, 3, 15):
            with self.subTest(offset=offset):
                bar_ticks = sorted(set(old_bars + slots[start + offset:end:4]))
                bar_logits = [-9.] * len(beat_logits)
                for tick in bar_ticks:
                    bar_logits[tick] = 4.
                bars = [tick / bpm.FPS for tick in bar_ticks]
                self.assertEqual(bpm.remove_fast_subdivisions(beats, bars, beat_logits, bar_logits, span),
                                 (beats, bars))

        # A single unexpected downbeat does not establish another bar clock.
        bar_ticks = sorted(old_bars + [slots[start + 1]])
        bar_logits = [-9.] * len(beat_logits)
        for tick in bar_ticks:
            bar_logits[tick] = 4.
        self.assertEqual(bpm.remove_fast_subdivisions(
            beats, [tick / bpm.FPS for tick in bar_ticks], beat_logits, bar_logits, span),
            ([tick / bpm.FPS for tick in primary], [tick / bpm.FPS for tick in old_bars]))

    def test_excluded_downbeat_peak_cannot_confirm_a_new_bar_phase(self):
        ticks = list(range(0, 169, 14)) + list(range(175, 302, 7))
        bar_ticks = [0, 56, 112, 168, 224, 273, 301]
        for start in (0, 17):
            with self.subTest(start=start):
                def times(values):
                    return [(start + tick) / bpm.FPS for tick in values]

                beats, bars = times(ticks), times(bar_ticks)
                beat_logits = [-9.] * (start + 303)
                bar_logits = beat_logits.copy()
                for tick in ticks:
                    beat_logits[start + tick] = 4.
                # The final peak snaps to beat 301 but is two ticks away.
                for tick in bar_ticks[:-1] + [299]:
                    bar_logits[start + tick] = 4.
                spans = [(start, start + 302)]
                expected = (times([t for t in ticks if t not in range(175, 280, 14)]),
                            times([t for t in bar_ticks if t != 273]))
                for excluded in (-9., 4.):
                    bar_logits[start + 302] = excluded
                    self.assertEqual(bpm.remove_fast_subdivisions(beats, bars, beat_logits, bar_logits, spans),
                                     expected)
                # Support one tick before the final beat is inside the passage.
                bar_logits[start + 300] = 4.
                self.assertEqual(bpm.remove_fast_subdivisions(beats, bars, beat_logits, bar_logits, spans),
                                 (beats, bars))

    def test_long_subdivision_passage_rechecks_each_window(self):
        period = .275
        anchor_beats = 13
        subdivisions = 24 * 8
        primary_count = anchor_beats + subdivisions
        primary_ticks = [round(index * period * bpm.FPS) for index in range(primary_count)]
        after_anchor = [(2 * (anchor_beats - 1) + step) / 2
                        for step in range(1, 2 * subdivisions + 1)]
        dense = [round(beat * period * bpm.FPS) for beat in after_anchor]
        ticks = primary_ticks[:anchor_beats] + dense
        beat_logits = [-9.] * (ticks[-1] + 1)
        for tick in ticks:
            beat_logits[tick] = 4.
        beats = [tick / bpm.FPS for tick in ticks]

        # After more than 16 supported windows, either keep correcting the
        # subdivisions or keep the doubled beat rate if its own bars appear.
        for change_at in (None, 172):
            with self.subTest(change_at=change_at):
                bar_ticks = [tick for index, tick in enumerate(primary_ticks)
                             if index % (2 if change_at is not None and index >= change_at else 4) == 0]
                bar_logits = [-9.] * len(beat_logits)
                for tick in bar_ticks:
                    bar_logits[tick] = 4.
                bars = [tick / bpm.FPS for tick in bar_ticks]
                if change_at is None:
                    expected_ticks = primary_ticks
                else:
                    expected_ticks = primary_ticks[:change_at] + [
                        tick for beat, tick in zip(after_anchor, dense, strict=True) if beat >= change_at
                    ]
                expected = [tick / bpm.FPS for tick in expected_ticks]
                span = [(0, len(beat_logits))]
                self.assertEqual(bpm.remove_fast_subdivisions(beats, bars, beat_logits, bar_logits, span),
                                 (expected, bars))

    def test_disjoint_subdivision_passages_each_require_a_confirmed_bar_clock(self):
        ticks, expected_ticks, bar_ticks = [], [], []
        for origin, period, genuine in ((0, .275, False), (520, .280, True), (1030, .270, False)):
            anchor = [origin + round(index * period * bpm.FPS) for index in range(13)]
            dense = [origin + round((12 + index / 2) * period * bpm.FPS) for index in range(1, 49)]
            ticks.extend(anchor + dense)
            expected_ticks.extend(anchor + (dense if genuine else dense[1::2]))
            bar_ticks.extend(anchor[::4] + (dense[3::4] if genuine else dense[7::8]))

        beat_logits = [-9.] * (ticks[-1] + 1)
        downbeat_logits = beat_logits.copy()
        for tick in ticks:
            beat_logits[tick] = 4.
        for tick in bar_ticks:
            downbeat_logits[tick] = 4.
        beats, bars = [tick / bpm.FPS for tick in ticks], [tick / bpm.FPS for tick in bar_ticks]
        expected = [tick / bpm.FPS for tick in expected_ticks]
        spans = [(0, len(beat_logits))]
        self.assertEqual(bpm.remove_fast_subdivisions(beats, bars, beat_logits, downbeat_logits, spans),
                         (expected, bars))

    def test_fast_quantized_clock_is_fitted_before_short_intervals_are_discarded(self):
        for count in (24, 65, 180):
            for target in (395, 400, 415):
                for phase in (0., .31):
                    with self.subTest(count=count, target=target, phase=phase):
                        beats = [round(phase + i * 60 * bpm.FPS / target) / bpm.FPS for i in range(count)]
                        frames = round((beats[-1] + 1.) * bpm.RATE)
                        found, observed = bpm.summarize_beats(beats, frames)
                        self.assertEqual(observed, count)
                        if target > 400:
                            self.assertIsNone(found)
                        else:
                            self.assertLessEqual(abs(found - target), 1.)

        # The same clock must not be fitted across a withheld timing interval.
        beats = [round(i * 7.5) / bpm.FPS for i in range(24)]
        frames = round((beats[-1] + 1.) * bpm.RATE)
        self.assertEqual(bpm.summarize_beats(beats, frames, (round(beats[12] * bpm.RATE),))[0], 375.)

    def test_fast_passages_survive_an_unmeasured_interval_or_different_tempo(self):
        def clock(count, target=399, start_tick=50):
            return [round(start_tick + i * 60 * bpm.FPS / target) / bpm.FPS for i in range(count)]

        fast = clock(90)
        intro = [1. + i / 2 for i in range(10)]
        first = clock(48)
        second = clock(48, start_tick=800)
        for name, beats, gaps, silence in (
                ("missed prediction", fast[:43] + fast[44:], (), ()),
                ("decoder gap", first + second, (12 * bpm.RATE,), ()),
                ("silent core", first + second, (), ((9 * bpm.RATE, 15 * bpm.RATE),)),
                ("slower intro", intro + clock(100, start_tick=350), (), ())):
            with self.subTest(name=name):
                summary, count = bpm.summarize_beats(beats, 30 * bpm.RATE, gaps, silent_cores=silence)
                self.assertEqual(count, len(beats))
                self.assertAlmostEqual(summary, 399., delta=.6)

        # Neither supported flank should borrow the other tempo. An excessive
        # inferred tempo is discarded even when another passage is admissible.
        different = clock(48, target=395) + clock(48, target=400, start_tick=800)
        summary, _ = bpm.summarize_beats(different, 30 * bpm.RATE, (12 * bpm.RATE,))
        self.assertAlmostEqual(summary, 397.5, delta=.6)
        excessive = clock(48, target=415, start_tick=350)
        self.assertEqual(bpm.summarize_beats(intro + excessive, 30 * bpm.RATE, (6 * bpm.RATE,)),
                         (120., len(intro) + len(excessive)))

    def test_fast_limit_next_to_a_steady_375_bpm_passage(self):
        # At 50 Hz both passages use eight-tick gaps. A failed shared
        # fit must not discard the seven-tick half of the faster clock.
        for target, expected in ((400, 400.), (395, 395.), (415, 375.)):
            fast = [round(.31 + i * 60 * bpm.FPS / target) for i in range(97)]
            ticks = fast + [fast[-1] + 8 * n for n in range(1, 25)]
            for reverse in (False, True):
                with self.subTest(target=target, reverse=reverse):
                    sequence = [ticks[-1] - tick for tick in reversed(ticks)] if reverse else ticks
                    beats = [tick / bpm.FPS for tick in sequence]
                    summary, count = bpm.summarize_beats(beats, 30 * bpm.RATE)
                    self.assertEqual(count, len(beats))
                    self.assertAlmostEqual(summary, expected, delta=.5)

    def test_quantized_slow_clocks_respect_the_supported_range(self):
        def clock(count, target, phase):
            return [round(phase + i * 60 * bpm.FPS / target) / bpm.FPS for i in range(count)]

        for count in (29, 97, 181):
            for target in (19.9, 19.95, 20., 20.1, 21.):
                for phase in (0., .31, .875):
                    with self.subTest(count=count, target=target, phase=phase):
                        beats = clock(count, target, phase)
                        frames = round((beats[-1] + 1.) * bpm.RATE)
                        found, observed = bpm.summarize_beats(beats, frames)
                        self.assertEqual(observed, count)
                        if target < 20.:
                            self.assertIsNone(found)
                        else:
                            self.assertAlmostEqual(found, target, delta=.1)

        # The out-of-range passage must not outweigh the supported intro.
        intro = [i / 2 for i in range(10)]
        beats = intro + clock(54, 19.9, 500.)
        frames = round((beats[-1] + 1.) * bpm.RATE)
        self.assertEqual(bpm.summarize_beats(beats, frames, (6 * bpm.RATE,)), (120., len(beats)))

    def test_summary_averages_quantized_intervals_on_a_steady_track(self):
        # The 122 BPM positions alternate between 480 ms and 500 ms gaps at
        # the detector's 50 Hz resolution. The old single-gap median is 120.
        beats = [round(index * 60 / 122 * bpm.FPS) / bpm.FPS for index in range(169)]
        frames = int(beats[-1] * bpm.RATE) + bpm.RATE
        self.assertEqual(bpm.summarize_beats(beats, frames), (122., 169))
        self.assertEqual(bpm.summarize_beats(beats[:24], frames), (122., 24))
        self.assertEqual(bpm.summarize_beats(beats[:7], frames), (120., 7))

    def test_steady_tempo_keeps_rounded_beats_across_track_lengths(self):
        # At 174 BPM an occasional extra tick in an eight-interval
        # group is required to keep the clock in phase over the track.
        for tempo in (138, 174, 175):
            for count in (96, 97, 768):
                with self.subTest(tempo=tempo, count=count):
                    beats = [round(i * 60 * bpm.FPS / tempo) / bpm.FPS for i in range(count)]
                    frames = round(beats[-1] * bpm.RATE) + 1
                    self.assertEqual(bpm.summarize_beats(beats, frames), (tempo, count))

    def test_unsampled_beats_can_resolve_the_displayed_tempo(self):
        # The 96 sampled positions allow a neighboring tenth. The full
        # grids constrain the tempos to 217.371–217.412 and 295.082–295.120.
        for tempo, count, phase in ((217.4, 160, 0), (295.1, 191, .75)):
            with self.subTest(tempo=tempo):
                beats = [round(phase + i * 60 * bpm.FPS / tempo) / bpm.FPS for i in range(count)]
                frames = round(beats[-1] * bpm.RATE) + 1
                self.assertEqual(bpm.summarize_beats(beats, frames), (tempo, count))

    def test_long_clock_keeps_group_estimate_for_ambiguous_tempo_or_break(self):
        # The rounded 97-beat sequence supports both 122.4 and 122.5.
        beats = [round(i * 60 * bpm.FPS / 122.5) / bpm.FPS for i in range(97)]
        self.assertEqual(bpm.summarize_beats(beats, 50 * bpm.RATE), (122.4, 97))
        beats = [round(i * 60 * bpm.FPS / 174) / bpm.FPS for i in range(180)]
        gap = round(beats[90] * bpm.RATE)
        self.assertEqual(bpm.summarize_beats(beats, 63 * bpm.RATE, (gap,)), (173.9, 180))

    def test_long_passages_need_the_same_unambiguous_tempo_across_a_rest(self):
        def split(count, tempo=175, *, confirmed=True):
            left = [round(i * 60 * bpm.FPS / 175) for i in range(count)]
            resume = left[-1] + 215
            right = [resume + round(.67 + i * 60 * bpm.FPS / tempo) for i in range(count)]
            beats = [tick / bpm.FPS for tick in left + right]
            begin = round(beats[count - 1] * bpm.RATE) + 8000
            end = round(beats[count] * bpm.RATE) - 8000
            rests = ((begin, end),) if confirmed else ()
            return bpm.summarize_beats(beats, round(beats[-1] * bpm.RATE) + 1,
                                       (begin,), silent_cores=rests)

        # With 49 beats on each side, the first twelve groups of eight
        # intervals qualify. Trimming those groups loses a required tick.
        for count in (48, 49, 97):
            with self.subTest(count=count):
                self.assertEqual(split(count), (175., count * 2))
        self.assertEqual(split(97, confirmed=False), (175.2, 194))
        self.assertEqual(split(97, 175.1), (175.2, 194))
        self.assertEqual(split(97, 128), (148.6, 194))

    def test_independent_jittered_clocks_over_a_rest_can_correct_the_group_estimate(self):
        # Move one detection by a tick, keeping the two adjacent interval
        # lengths but making an exact 50 Hz rounding fit impossible.
        ticks = [round(.5 + i * 60 * bpm.FPS / 123) for i in range(49)]
        ticks[1] -= 1
        resume = ticks[-1] + 215
        beats = [tick / bpm.FPS for tick in ticks + [resume + t for t in ticks]]
        begin = round(beats[48] * bpm.RATE) + 8000
        end = round(beats[49] * bpm.RATE) - 8000
        frames = round(beats[-1] * bpm.RATE) + 1
        self.assertEqual(bpm.summarize_beats(beats, frames, (begin,)), (123.1, 98))
        self.assertEqual(bpm.summarize_beats(beats, frames, (begin,), silent_cores=((begin, end),)),
                         (123., 98))

    def test_short_passages_need_independent_agreement_across_silence(self):
        def split(tempo, count=32):
            first = [round(.43 + i * 60 * bpm.FPS / 128) for i in range(32)]
            second = [round(first[-1] + 211.12 + i * 60 * bpm.FPS / tempo) for i in range(count)]
            beats = [tick / bpm.FPS for tick in first + second]
            begin = round(beats[31] * bpm.RATE) + 8000
            end = round(beats[32] * bpm.RATE) - 8000
            frames = round(beats[-1] * bpm.RATE) + 1
            return bpm.summarize_beats(beats, frames, (begin,), silent_cores=((begin, end),))

        # The detector rounds the 128 BPM pulse to 23 and 24 ticks.
        # Its single-interval median would be 130.4 BPM.
        self.assertEqual(split(128), (128., 64))
        self.assertEqual(split(128.1), (130.4, 64))
        self.assertEqual(split(122), (125., 64))
        self.assertEqual(split(128, 7), (130.4, 39))

    def test_jittered_passages_require_a_confirmed_rest_and_two_clocks(self):
        # Beat This detections for two 128 BPM kick patterns separated by silence.
        ticks = [25, 49, 73, 96, 119, 143, 166, 189, 213, 236, 260, 283, 307, 330, 354, 377,
                 401, 424, 448, 471, 494, 518, 541, 564, 588, 611, 635, 658, 682, 705, 728, 752,
                 976, 1000, 1024, 1047, 1070, 1094, 1117, 1141, 1164, 1187, 1211, 1234, 1258,
                 1281, 1305, 1328, 1351, 1375, 1398, 1422, 1445, 1468, 1492, 1516, 1539, 1562,
                 1586, 1609, 1633, 1656, 1680, 1703]
        beats = [tick / bpm.FPS for tick in ticks]
        frames = 35 * bpm.RATE
        begin, end = 16 * bpm.RATE, 19 * bpm.RATE
        rest = ((begin, end),)
        self.assertEqual(bpm.summarize_beats(beats, frames, (begin,)), (130.4, 64))
        for side in (beats[:33], beats[31:]):
            self.assertEqual(bpm.summarize_beats(side, frames, (begin,), silent_cores=rest), (130.4, 33))
        self.assertEqual(bpm.summarize_beats(beats, frames, (begin,), silent_cores=rest), (128., 64))

    def test_jittered_passages_disagree_on_midpoint_but_fit_the_same_tempo(self):
        # Two 90 BPM kick patterns. Tick rounding with a displaced attack
        # puts the period midpoints on opposite sides of a displayed tenth.
        ticks = [25, 59, 92, 126, 159, 193, 226, 259, 293, 326, 359, 393, 426, 459, 493, 526,
                 559, 593, 626, 659, 693, 726, 759, 793, 826, 859, 893, 926, 959, 993, 1026, 1060,
                 1293, 1326, 1360, 1394, 1427, 1461, 1494, 1527, 1560, 1594, 1627, 1660, 1694,
                 1727, 1760, 1794, 1827, 1860, 1894, 1927, 1960, 1994, 2027, 2060, 2094, 2127,
                 2160, 2194, 2227, 2260, 2294, 2327]
        beats = [tick / bpm.FPS for tick in ticks]
        frames = 48 * bpm.RATE
        begin, end = 22 * bpm.RATE, 25 * bpm.RATE
        rest = ((begin, end),)
        self.assertEqual(bpm.summarize_beats(beats, frames, (begin,)), (90.9, 64))
        self.assertEqual(bpm.summarize_beats(beats, frames, (begin,), silent_cores=rest), (90., 64))
        # A missing beat invalidates the second passage.
        del beats[48]
        self.assertEqual(bpm.summarize_beats(beats, frames, (begin,), silent_cores=rest), (90.9, 63))

    def test_matching_passages_keep_the_existing_tempo_after_jitter(self):
        def passage(phase, displaced):
            ticks = [round(phase + i * 60 * bpm.FPS / 194.1) for i in range(26)]
            ticks[displaced] = ticks[displaced - 1] + ticks[displaced + 1] - ticks[displaced]
            return ticks

        # Both passages already agree to a tenth. Replacing those estimates
        # with separate slopes would lose agreement and fall back to 200 BPM.
        ticks = passage(.7, 1) + [602 + tick for tick in passage(.55, 15)]
        beats = [tick / bpm.FPS for tick in ticks]
        begin, end = 8 * bpm.RATE, 11 * bpm.RATE
        self.assertEqual(bpm.summarize_beats(beats, 20 * bpm.RATE, (begin,), silent_cores=((begin, end),)),
                         (194.2, 52))

    def test_short_tempo_survives_detector_jitter_on_a_steady_clock(self):
        # A 123 BPM drum machine produces two adjacent tick counts, but
        # these detector timestamps exceed the half-tick rounding error.
        ticks = [25, 50, 74, 98, 122, 147, 171, 196, 220, 244, 269, 293,
                 317, 342, 366, 391, 415, 439, 464, 488, 513, 537, 561, 586]
        beats = [tick / bpm.FPS for tick in ticks]
        frames = 13 * bpm.RATE
        tempo, count = bpm.summarize_beats(beats, frames)
        self.assertEqual(count, len(beats))
        self.assertAlmostEqual(tempo, 123., delta=.2)
        # A missing beat or a known break makes that fit inapplicable.
        self.assertEqual(bpm.summarize_beats(beats[:4] + beats[5:], frames), (125., 23))
        self.assertEqual(bpm.summarize_beats(beats, frames, (6 * bpm.RATE,)), (125., 24))

    def test_short_tempo_keeps_a_sustained_one_tick_change(self):
        # The same two interval lengths can represent two actual tempos.
        ticks = [24 * i for i in range(11)]
        ticks.extend(240 + 25 * i for i in range(1, 14))
        beat = [tick / bpm.FPS for tick in ticks]
        self.assertEqual(bpm.summarize_beats(beat, 13 * bpm.RATE), (120., 24))

    def test_short_quantized_bpm_rejects_a_change_or_unmeasured_interval(self):
        rate = bpm.RATE
        beat = [round(index * 60 / 122 * bpm.FPS) / bpm.FPS for index in range(24)]
        exact, _ = bpm.summarize_beats(beat, 20 * rate)
        stock, _ = bpm.summarize_beats(beat, 20 * rate, (10 * rate,))
        self.assertEqual(exact, 122.)
        self.assertEqual(stock, 120.)
        beat[12:] = [beat[11] + index * .6 for index in range(1, 13)]
        changed, _ = bpm.summarize_beats(beat, 20 * rate)
        self.assertEqual(changed, 100.)


    def test_summary_preserves_per_beat_median_on_tempo_changes(self):
        beats = [index * .5 for index in range(105)]
        end_of_first_section = beats[-1]
        beats.extend(end_of_first_section + index * .625 for index in range(1, 97))
        frames = int(beats[-1] * bpm.RATE) + bpm.RATE
        self.assertEqual(bpm.summarize_beats(beats, frames), (120., 201))

    def test_pcm_geometry_and_exact_stream_extent(self):
        raw = struct.pack("<ffff", .25, -.5, .75, -1)
        self.assertEqual(bpm.read_pcm(io.BytesIO(raw), 2), raw)
        for invalid in (raw[:-1], raw + b"\0", b"", raw + raw):
            with self.subTest(size=len(invalid)), self.assertRaises(ValueError):
                bpm.read_pcm(io.BytesIO(invalid), 2)
        for frames in (True, 0, -1, 1.5, "1", bpm.MAX_FRAMES + 1):
            with self.subTest(frames=frames), self.assertRaises(ValueError):
                bpm.validate_frames(frames)
        self.assertEqual(bpm.validate_frames(bpm.MAX_FRAMES) * 8, 268435456)

    def test_nonfinite_pcm_in_either_channel_is_rejected(self):
        for value in (float("nan"), float("inf"), -float("inf")):
            for pair in ((value, .25), (.25, value)):
                with self.subTest(pair=pair), self.assertRaises(ValueError):
                    bpm.validate_pcm(struct.pack("<ff", *pair), 1)

    def test_nonfinite_pcm_at_end_of_long_input_is_rejected(self):
        frames = 600_000
        raw = bytearray(frames * 8)
        bpm.validate_pcm(raw, frames)
        struct.pack_into("<I", raw, len(raw) - 4, 0x7f800001)  # Signaling NaN in the final channel.
        with self.assertRaisesRegex(ValueError, "nonfinite input PCM"):
            bpm.validate_pcm(raw, frames)

    def test_short_reads_are_accumulated_without_accepting_truncation(self):
        class ShortReads(io.BytesIO):
            def read(self, count=-1):
                return super().read(min(count, 3))
        raw = struct.pack("<ffffff", 0, 1, 2, 3, 4, 5)
        self.assertEqual(bpm.read_pcm(ShortReads(raw), 3), raw)
        with self.assertRaises(ValueError):
            bpm.read_pcm(ShortReads(raw[:-1]), 3)

    def test_valid_input_too_short_for_centered_mel_is_unknown(self):
        with (patch.object(bpm, "verified_sources", return_value={}),
              patch("importlib.metadata.version", side_effect=bpm.DEPENDENCIES.__getitem__),
              patch.object(bpm, "load_upstream", side_effect=AssertionError("must not infer"))):
            for frames in (1, 1115):
                with self.subTest(frames=frames):
                    raw = struct.pack("<ff", .25, -.5) * frames
                    output = bpm.run("/unused", "/unused", frames, io.BytesIO(raw))
                    [header] = [json.loads(line) for line in output.splitlines()]
                    self.assertEqual(header["frames"], frames)
                    self.assertEqual(header["pcm_sha256"], hashlib.sha256(raw).hexdigest())
                    self.assertIsNone(header["bpm"])
                    self.assertEqual(header["beat_count"], 0)
            for invalid in (b"", struct.pack("<ff", float("nan"), 0)):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    bpm.run("/unused", "/unused", 1, io.BytesIO(invalid))

    def test_digital_silence_is_unknown_without_inference(self):
        with (patch.object(bpm, "verified_sources", return_value={}),
              patch("importlib.metadata.version", side_effect=bpm.DEPENDENCIES.__getitem__),
              patch.object(bpm, "load_upstream", side_effect=AssertionError("must not infer"))):
            frames = 70_000
            raw = struct.pack("<ff", -0., 0.) * frames
            output = bpm.run("/unused", "/unused", frames, io.BytesIO(raw))
            [header] = [json.loads(line) for line in output.splitlines()]
            self.assertIsNone(header["bpm"])
            self.assertEqual(header["beat_count"], 0)
            self.assertEqual(header["pcm_sha256"], hashlib.sha256(raw).hexdigest())

    def test_activity_edges_preserve_channel_and_source_frame(self):
        import numpy as np

        stereo = np.zeros((140_000, 2), dtype="<f4")
        stereo[:, 0] = -0.
        # The left and right channels start and end at different offsets.
        # Even a quiet nonzero sample belongs to the source.
        stereo[65_545, 1] = 1e-12
        stereo[71_999, 0] = -0.01
        self.assertEqual(bpm.first_nonzero_frame(stereo), 65_545)
        self.assertEqual(len(stereo) - 1 - bpm.first_nonzero_frame(stereo[::-1]), 71_999)

    def test_long_stereo_break_suppresses_only_interior_events(self):
        import numpy as np

        left_end = 65_531
        minimum = bpm.MIN_INTERIOR_SILENCE
        margin = bpm.SILENCE_MARGIN_FRAMES
        frames = left_end + minimum + 70_000
        stereo = np.zeros((frames, 2), dtype="<f4")
        stereo[:left_end, 0] = .01
        stereo[left_end + minimum:, 1] = 1e-12
        begin, end = left_end + margin, left_end + minimum - margin
        gaps = bpm.interior_silence_cores(stereo, 0, frames - 1)
        self.assertEqual(gaps, [(begin, end)])
        times = [frame / bpm.RATE for frame in (begin - 1, begin, end - 1, end)]
        tick = bpm.RATE // bpm.FPS
        mask = (True,) * ((frames + tick - 1) // tick) + (False,)
        ranges = list(bpm.supported_logit_ranges(mask, 0, frames - 1, gaps))
        kept = [index for first, last in ranges for index in range(first, last)]
        self.assertEqual(kept, [i for i in range(sum(mask)) if not begin <= i * tick < end])
        keep = [times[0], times[3]]
        self.assertEqual(bpm.summarize_beats(keep, frames, (begin,)), (None, 2))
        self.assertEqual(bpm.summarize_beats([0., .5, times[3]], frames, (begin,)), (120., 3))
        with self.assertRaisesRegex(ValueError, "distinct increasing"):
            bpm.source_beat_frames([times[1], times[1]], frames)

        # Even one quiet nonzero sample breaks exact digital silence; the
        # revised gap is now one frame shorter than the supported cutoff.
        stereo[left_end, 1] = 1e-12
        self.assertEqual(bpm.interior_silence_cores(stereo, 0, frames - 1), [])

    def test_silence_separates_decoder_regions_without_shifting_their_source_clock(self):
        frames = 12 * bpm.RATE
        tick = bpm.RATE // bpm.FPS
        indices = list(range(601))
        surfaces = [(150 * tick, 300 * tick), (350 * tick, 450 * tick)]
        responses = iter([
            ([.5, 1.], [1.]), ([1.02], [1.02]), ([], [.2]),
            ([.5], [.5]), ([.48], [.48]),
        ])
        slices = []

        def postprocessor(beat_scores, downbeat_scores):
            self.assertEqual(beat_scores, downbeat_scores)
            slices.append((beat_scores[0], beat_scores[-1]))
            return next(responses)

        times, downbeats = bpm.decode_source_events(postprocessor, indices, indices,
            (True,) * 600 + (False,), 0, frames - 1, surfaces)
        self.assertEqual(slices, [(0, 149), (0, 149), (300, 349), (450, 599), (450, 599)])
        self.assertEqual(bpm.source_beat_frames(times, frames), [24000, 48000, 456000])
        self.assertEqual(bpm.source_beat_frames(downbeats, frames), [48000, 456000])

    def test_downbeat_needs_nearby_positive_or_corroborating_peak(self):
        import numpy as np

        frames = 2 * bpm.RATE
        beat = np.zeros(100)
        downbeat = np.full(100, -8.)
        mask = (True,) * 100
        arms = (
            ("no nearby support", [.84], [.84], []),
            ("strong nearby peak", [.24, 1.72], [.24, 1.72], [.14, 1.8]),
            ("weaker corroboration only", [.84], [.16, .84], [.14]),
            ("two corroborated labels", [.84], [.16, .84, 1.74], [.14, 1.8]),
        )
        for label, positive, weaker, expected in arms:
            with self.subTest(case=label):
                def postprocessor(beat_scores, downbeat_scores):
                    if beat_scores is not downbeat_scores:
                        return [.14, 1.8], [.14, 1.8]
                    return (positive if beat_scores[0] == -8. else weaker), []

                times, bars = bpm.decode_source_events(postprocessor, beat, downbeat, mask,
                                                       0, frames - 1, [])
                self.assertEqual(times, [.14, 1.8])
                self.assertEqual(bars, expected)

    def test_midpoint_peak_cannot_choose_a_bar_or_seed_weak_support(self):
        import numpy as np

        def corroborate(beats, proposed, strong, weak):
            logits = np.full(100, -8.)

            def peaks(scores, _):
                return (strong if scores is logits else weak), []

            return bpm.supported_downbeats(peaks, beats, proposed, logits)

        # A one-tick shift can flip the sign of the floating-point distance
        # difference. Neither possible snap is evidence for that beat.
        for offset in (0, 1):
            left, middle, right = [(tick + offset) / bpm.FPS for tick in (3, 10, 17)]
            beats = [left, right]
            for proposed in beats:
                self.assertEqual(corroborate(beats, [proposed], [middle], [middle, proposed]), [])
            self.assertEqual(corroborate(beats, beats, [left, middle], [left, middle, right]), [left])

        # A distant midpoint cannot seed a label even with a weaker peak
        # directly on it. Independent, unambiguous support remains eligible.
        beats = [.48, .96]
        self.assertEqual(corroborate(beats, [.48], [.72], [.48, .72]), [])
        self.assertEqual(corroborate(beats, [.48], [.20, .72], [.20, .48, .72]), [.48])
        self.assertEqual(corroborate([.40, .52], [.40], [.16], [.16, .46]), [])

    def test_repeated_pulse_labels_stop_at_padding_and_do_not_cross_confirmed_breaks(self):
        import numpy as np

        rate = bpm.RATE
        period = rate // 2
        pulse = np.zeros((period, 2), dtype="<f4")
        pulse[32:36, 0] = [.2, -.4, .35, -.1]
        pulse[35:39, 1] = [.12, -.3, .24, -.08]
        flat = np.tile(pulse, (16, 1))
        accented = flat.copy()
        for start in range(0, len(accented), 4 * period):
            accented[start:start + period] *= 1.5
        padding = np.zeros((rate, 2), dtype="<f4")
        rest = np.zeros((4 * rate, 2), dtype="<f4")
        first_beats = [index * .5 for index in range(16)]

        for label, pieces, rest_start, expected in (
            ("padded", (padding, flat, padding), None, []),
            ("repeat first", (flat, rest, accented), 8, [12., 14., 16., 18.]),
            ("accent first", (accented, rest, flat), 8, [0., 2., 4., 6.]),
            ("continuous with accents", (flat, accented), None, [0., 2., 4., 6., 8., 10., 12., 14.]),
        ):
            with self.subTest(label=label):
                stereo = np.concatenate(pieces)
                offset = 1 if label == "padded" else 0
                beats = [time + offset for time in first_beats]
                if label != "padded":
                    beats.extend([time + (12 if rest_start is not None else 8) for time in first_beats])
                downbeats = beats[::4]
                first = bpm.first_nonzero_frame(stereo)
                last = len(stereo) - 1 - bpm.first_nonzero_frame(stereo[::-1])
                cores = bpm.interior_silence_cores(stereo, first, last)
                if rest_start is None:
                    self.assertEqual(cores, [])
                else:
                    self.assertEqual(len(cores), 1)
                self.assertEqual(bpm.filter_repeated_pulse_downbeats(stereo, beats, downbeats, cores), expected)

    def test_dither_padding_does_not_supply_bar_evidence(self):
        import numpy as np

        period = bpm.RATE // 2
        pulse = np.zeros((period, 2), dtype="<f4")
        pulse[:4000, 0] = .15
        pulse[-4000:, 1] = -.15
        flat = np.tile(pulse, (16, 1))
        accented = flat.copy()
        for start in range(0, len(accented), 4 * period):
            accented[start:start + period] *= 1.5

        rng = np.random.default_rng(441)
        shape = (4 * bpm.RATE + 131, 2)
        pad = (bpm.DITHER_FLOOR * (rng.random(shape) - rng.random(shape))).astype("<f4")
        rest = np.zeros((4 * bpm.RATE, 2), dtype="<f4")
        for label, leading, music, trailing, expected in (
            ("leading", pad, flat, pad[:0], []),
            ("trailing", pad[:0], flat, pad[71:], []),
            ("both", pad, flat, pad[71:], []),
            ("accented", pad, accented, pad[71:], [0, 4, 8, 12]),
            ("after rest", pad, np.concatenate((flat, rest, accented)), pad[71:], [24, 28, 32, 36]),
        ):
            with self.subTest(label=label):
                stereo = np.concatenate((leading, music, trailing))
                first = bpm.dither_edge_length(stereo)
                last = len(stereo) - 1 - bpm.dither_edge_length(stereo[::-1])
                self.assertEqual((first, last + 1), (len(leading), len(leading) + len(music)))
                gaps = bpm.interior_silence_cores(stereo, 0, len(stereo) - 1)
                ticks = list(range(16))
                if gaps:
                    ticks.extend(range(24, 40))
                # Keep the model clock on its original grid despite off-grid padding.
                offset = round(first * bpm.FPS / bpm.RATE) / bpm.FPS
                beats = [offset + index * .5 for index in ticks]
                bars = bpm.filter_repeated_pulse_downbeats(stereo, beats, beats[::4], gaps,
                                                            signal_bounds=(first, last))
                self.assertEqual(bars, [offset + index * .5 for index in expected])

    def test_dithered_break_is_not_a_bar_accent_but_quiet_tails_are_preserved(self):
        import numpy as np

        period = bpm.RATE // 2
        pulse = np.zeros((period, 2), dtype="<f4")
        pulse[:4000, 0] = .15
        pulse[-4000:, 1] = -.15
        flat = np.tile(pulse, (16, 1))
        accented = flat.copy()
        accented.reshape(16, period, 2)[::4] *= 1.5
        rng = np.random.default_rng(449)
        shape = (4 * bpm.RATE + 131, 2)
        rest = (bpm.DITHER_FLOOR * (rng.random(shape) - rng.random(shape))).astype("<f4")
        tail = rest.copy()
        tail[:1200, 0] = .8 * bpm.DITHER_FLOOR * np.sin(np.arange(1200) * .06)
        beats = [index * .5 for index in (*range(16), *range(24, 40))]
        bars = beats[::4]
        for label, left, gap, right, expected in (
            ("flat", flat, rest, flat, []),
            ("second accented", flat, rest, accented, bars[4:]),
            ("first accented", accented, rest, flat, bars[:4]),
            ("both accented", accented, rest, accented, bars),
            ("quiet release", flat, tail, flat, bars[:4]),
            ("quiet pickup", flat, tail[::-1], flat, bars[4:]),
        ):
            with self.subTest(label=label):
                stereo = np.concatenate((left, gap, right))
                gaps = bpm.interior_silence_cores(stereo, 0, len(stereo) - 1)
                self.assertEqual(len(gaps), 1)
                self.assertEqual(bpm.filter_repeated_pulse_downbeats(stereo, beats, bars, gaps), expected)

    def test_identical_hits_on_a_fractional_sample_clock_have_no_bar_phase(self):
        import numpy as np

        for tempo, skip in ((101, 0), (123, 0), (137, 0), (123, 1)):
            with self.subTest(tempo=tempo, skip=skip):
                # Trimming the first hit keeps the original rounding phase.
                marks = [round(i * 60 * bpm.RATE / tempo) for i in range(skip, skip + 24)]
                marks = [24000 + frame - marks[0] for frame in marks]
                beats = [round(frame * bpm.FPS / bpm.RATE) / bpm.FPS for frame in marks]
                bars = beats[::4]
                pcm = np.zeros((marks[-1] + 24000, 2), dtype="<f4")
                for start in marks:
                    pcm[start:start + 1200] = [.2, -.3]
                    pcm[start + 2400, 1] = .1
                self.assertEqual(bpm.filter_repeated_pulse_downbeats(pcm, beats, bars, []), [])
                for index in (0, 8, 23):
                    accented = pcm.copy()
                    accented[marks[index] + 2400, 1] *= 1.01
                    self.assertEqual(bpm.filter_repeated_pulse_downbeats(accented, beats, bars, []), bars)
                for extra in (marks[3] + 5000, marks[-1] + 2401):
                    pickup = pcm.copy()
                    pickup[extra, 0] = .05
                    self.assertEqual(bpm.filter_repeated_pulse_downbeats(pickup, beats, bars, []), bars)
                # Identical waveforms with a displaced last hit no longer
                # share a single rounded period.
                tail = pcm[marks[-1]:]
                tail[:] = np.roll(tail, 2, axis=0)
                self.assertEqual(bpm.filter_repeated_pulse_downbeats(pcm, beats, bars, []), bars)

    def test_excess_bar_labels_on_identical_hits_follow_the_repeated_accent(self):
        import numpy as np

        # The model can propose a downbeat at every hit, even on a drum
        # machine with one strong click per bar. Start partway through a bar.
        marks = [round(i * 60 * bpm.RATE / 127) for i in range(1, 25)]
        beats = [round(frame * bpm.FPS / bpm.RATE) / bpm.FPS for frame in marks]
        for meter, phase in ((3, 1), (4, 2), (5, 0)):
            with self.subTest(meter=meter):
                pcm = np.zeros((marks[-1] + 5000, 2), dtype="<f4")
                for i, start in enumerate(marks):
                    pcm[start:start + 400] = [.2, -.3]
                    pcm[start + 900, 1] = .1
                    if i % meter == phase:
                        pcm[start:start + 901] *= 1.8
                bars = beats[phase::meter]
                self.assertEqual(bpm.filter_repeated_pulse_downbeats(pcm, beats, beats, []), bars)
                # Never create a missing downbeat or replace an alternative clock.
                for offered in (beats[::2], [t for t in beats if t != bars[-1]]):
                    self.assertEqual(bpm.filter_repeated_pulse_downbeats(pcm, beats, offered, []), offered)
                if meter == 4:
                    # One stray label cannot invalidate a coherent duple clock.
                    duple = sorted(beats[::2] + [beats[1]])
                    self.assertEqual(bpm.filter_repeated_pulse_downbeats(pcm, beats, duple, []), duple)
                # A late change on just one channel contradicts the repeating hit.
                pcm[marks[-1] + 900, 1] *= .8
                self.assertEqual(bpm.filter_repeated_pulse_downbeats(pcm, beats, beats, []), beats)

    def test_changing_accents_and_independent_stereo_parts_keep_their_labels(self):
        import numpy as np

        beats = [i / 2 for i in range(24)]
        for case in ("change", "backbeat", "stereo", "pickup"):
            with self.subTest(case=case):
                pcm = np.zeros((12 * bpm.RATE, 2), dtype="<f4")
                for i in range(len(beats)):
                    start = i * bpm.RATE // 2
                    strong = i % (3 if case == "change" and i >= 12 else 4) == 0
                    if case == "backbeat" and i % 4 == 1:
                        strong = True
                    pcm[start:start + 200] = [.4, -.6] if strong else [.2, -.3]
                    if case == "stereo":
                        pcm[start:start + 200, 0] = .2
                if case == "pickup":
                    pcm[5 * bpm.RATE - 3000, 0] = .1
                self.assertEqual(bpm.filter_repeated_pulse_downbeats(pcm, beats, beats, []), beats)

    def test_short_identical_pulses_withhold_bars_only_with_an_exact_clock(self):
        import numpy as np

        period = bpm.RATE // 2
        pulse = np.zeros((period, 2), dtype="<f4")
        pulse[:4000] = [.25, -.375]
        source = np.tile(pulse, (12, 1))
        # The decoder can put its first marker just before the audible edge.
        pad = np.zeros((bpm.RATE + 131, 2), dtype="<f4")
        beats = [1.0, 1.48] + [1.98 + i * .5 for i in range(10)]

        def bars(pcm, times):
            stereo = np.concatenate((pad, pcm, pad))
            return bpm.filter_repeated_pulse_downbeats(stereo, times, times[::4], [])

        self.assertEqual(bars(source, beats), [])
        # Delaying one interior hit by a frame makes the adjacent gaps
        # differ by two frames, impossible on one unambiguous clock.
        shifted = source.copy()
        shifted[4 * period:5 * period] = np.roll(pulse, 1, axis=0)
        self.assertEqual(bars(shifted, beats), beats[::4])
        displaced = [.94] + [1. + i * .5 for i in range(1, 12)]
        for times in (displaced, beats[:4] + beats[5:]):
            self.assertEqual(bars(source, times), times[::4])
        late = [1. + i * .5 for i in range(11)] + [6.56]
        self.assertEqual(bars(source[:11 * period + 131], late), late[::4])
        for frame in (0, 4 * period, len(source) - period + 3999):
            accent = source.copy()
            accent[frame, 1] *= 1.01
            self.assertEqual(bars(accent, beats), beats[::4])

        # Eight audible anchors and a ninth in the decoder margin are insufficient.
        self.assertEqual(bars(source[:9 * period], beats[:9]), beats[:9:4])
        faded = source.reshape(12, period, 2).copy()
        faded *= (.97 ** np.arange(12))[:, None, None]
        self.assertEqual(bars(faded.reshape(-1, 2), beats), beats[::4])

    def test_short_unaccented_passage_does_not_hide_the_neighboring_bar_clock(self):
        import numpy as np

        period = 23606
        pulse = np.random.default_rng(51).uniform(-.25, .25, size=(period, 2)).astype("<f4")
        flat = np.tile(pulse, (9, 1))
        accented = flat.copy()
        accented.reshape(9, period, 2)[::3] *= 1.5
        # Round the second passage's initial beat into the audio, so each
        # passage supplies nine in-bounds anchors on the detector grid.
        rest = np.zeros((4 * bpm.RATE + 420, 2), dtype="<f4")
        start = len(flat) + len(rest)
        beats = [round((offset + i * period) / 960) / bpm.FPS for offset in (0, start) for i in range(9)]
        for first, second, expected in ((flat, accented, beats[9::3]), (accented, flat, beats[:9:3])):
            stereo = np.concatenate((first, rest, second))
            gaps = bpm.interior_silence_cores(stereo, 0, len(stereo) - 1)
            self.assertEqual(len(gaps), 1)
            self.assertEqual(bpm.filter_repeated_pulse_downbeats(stereo, beats, beats[::3], gaps), expected)

    def test_exact_pulse_repetition_searches_past_clipped_peak_ambiguity(self):
        import numpy as np

        period = 23606
        one_beat = np.zeros((period, 2), dtype="<f4")
        one_beat[100:1000] = [.5, .5]
        one_beat[1000:1100] = [.125, -.25]
        source = np.tile(one_beat, (24, 1))
        beat_times = [round(index * period / 960) / 50 for index in range(24)]
        source[22000:23000, 1] = -0.0
        self.assertTrue(bpm.exact_pulse_repetition(source, beat_times))
        beat_times[:4] = [.02, .52, 1.02, 1.48]
        self.assertTrue(bpm.exact_pulse_repetition(source, beat_times))
        wrong_phase = beat_times.copy()
        wrong_phase[11] += .12
        self.assertFalse(bpm.exact_pulse_repetition(source, wrong_phase))

        # Both changes preserve enough initial repetitions to find a lag.
        # Neither makes the whole source an unaccented repeated pulse.
        accent = source.copy()
        accent[-period + 1050, 0] *= .5
        self.assertFalse(bpm.exact_pulse_repetition(accent, beat_times))
        staggered = source.copy()
        staggered[period + 1040, 1] -= .05
        self.assertFalse(bpm.exact_pulse_repetition(staggered, beat_times))

    def test_exact_pulse_repetition_requires_matching_audio_through_both_edges(self):
        import numpy as np

        for period in (23606, 24000):
            with self.subTest(period=period):
                cycle = np.random.default_rng(905).uniform(-.2, .2, size=(period, 2)).astype("<f4")
                source = np.tile(cycle, (16, 1))
                tick = bpm.RATE // bpm.FPS
                beats = [round(index * period / tick) * tick / bpm.RATE for index in range(16)]
                self.assertTrue(bpm.exact_pulse_repetition(source, beats))
                self.assertTrue(bpm.exact_pulse_repetition(source[100:len(source)-100], beats[:-1]))
                for index in (15, len(source)//2, len(source)-15):
                    altered = source.copy()
                    altered[index,1] += .001
                    self.assertFalse(bpm.exact_pulse_repetition(altered, beats))
                invalid_clock = beats[:4] + beats[5:]
                self.assertFalse(bpm.exact_pulse_repetition(source, invalid_clock))

    def test_smooth_repeat_gain_cannot_explain_a_bar_accent(self):
        import numpy as np

        period, count = 23606, 24
        pulse = np.zeros((period, 2), dtype="<f4")
        pulse[100:1000] = [.45, -.325]
        pulse[1000:1300] = [.125, .252]
        beat_times = [round(index * period / 960) / bpm.FPS for index in range(count)]
        for ratio in (.96, 1.021):
            base = np.tile(pulse.astype(np.float64), (count, 1))
            envelope = ratio ** (np.arange(len(base)) / period)
            source = (base * envelope[:, None]).astype("<f4")
            self.assertTrue(bpm.exact_pulse_repetition(source, beat_times))
            self.assertTrue(bpm.exact_pulse_repetition(source[370:-800], beat_times[:-1]))

            accented = source.copy()
            for start in range(0, len(source), 4 * period):
                accented[start:start + period] *= 1.6
            self.assertFalse(bpm.exact_pulse_repetition(accented, beat_times))
            for position in (120, 5 * period + 122, len(source) - period + 125):
                modified = source.copy()
                modified[position, 1] *= .995
                self.assertFalse(bpm.exact_pulse_repetition(modified, beat_times))

    def test_gain_repeat_checks_later_lags_with_identical_signs(self):
        import numpy as np

        period, count = 23606, 24
        pulse = np.full((period, 2), .004, dtype=np.float64)
        pulse[100:520] = [.45, .325]
        pulse[520:860] = [.125, .252]
        beat_times = [round(index * period / 960) / bpm.FPS for index in range(count)]
        for ratio in (.96, 1.021):
            envelope = ratio ** (np.arange(period * count) / period)
            source = (np.tile(pulse, (count, 1)) * envelope[:, None]).astype("<f4")
            self.assertTrue(bpm.exact_pulse_repetition(source, beat_times))
            self.assertTrue(bpm.exact_pulse_repetition(source[370:-800], beat_times[:-1]))

            accented = source.copy()
            accented[-period:] *= 1.2
            self.assertFalse(bpm.exact_pulse_repetition(accented, beat_times))
            changed = source.copy()
            changed[-period + 501, 1] *= .94
            self.assertFalse(bpm.exact_pulse_repetition(changed, beat_times))

    def test_dither_between_active_passages_leaves_quiet_music_supported(self):
        import numpy as np

        begin, end = bpm.RATE, 5 * bpm.RATE + 131
        stereo = np.zeros((end + bpm.RATE, 2), dtype="<f4")
        stereo[:begin, 0] = .03
        stereo[end:, 1] = -.03
        gap = stereo[begin:end]
        floor = 2 ** -15
        rng = np.random.default_rng(4619)
        gap[:] = floor * (rng.random(gap.shape) - rng.random(gap.shape))
        margin = bpm.SILENCE_MARGIN_FRAMES

        def cores():
            return bpm.interior_silence_cores(stereo, 0, len(stereo) - 1)

        self.assertEqual(cores(), [(begin + margin, end - margin)])

        # Quiet rhythmic attacks can have an uncorrelated waveform.
        stationary = gap.copy()
        pulse = np.arange(len(gap)) % (bpm.RATE // 2) < bpm.RATE // 20
        gap[~pulse, 1] *= .12
        self.assertEqual(cores(), [])
        gap[:] = stationary

        # Add a coherent, near-floor signal only in the last partial window
        # of the timing gap. The opposite channel continues to carry dither.
        count = 131
        tail = gap[len(gap) - margin - count:len(gap) - margin]
        tail[:, 1] = floor * .9 * (-1.) ** np.arange(count)
        tail[:, 0] = 0.
        self.assertEqual(cores(), [])

    def test_dither_padding_at_either_edge_preserves_quiet_music(self):
        import numpy as np

        edge = bpm.MIN_INTERIOR_SILENCE + 131
        rng = np.random.default_rng(882149)
        signal = np.zeros((2 * edge + bpm.RATE, 2), dtype="<f4")
        for padding in (signal[:edge], signal[-edge:]):
            padding[:] = bpm.DITHER_FLOOR * (rng.random(padding.shape) - rng.random(padding.shape))
        # Activity begins in different channels on the two sides.
        signal[edge, 0] = .035
        signal[edge + 1:-edge - 1, :] = .035
        signal[-edge - 1, 1] = -.035
        self.assertEqual(bpm.dither_edge_length(signal), edge)
        self.assertEqual(bpm.dither_edge_length(signal[::-1]), edge)

        # A sub-floor but coherent stereo fade is still music.
        t = np.arange(edge) / bpm.RATE
        fade = .7 * bpm.DITHER_FLOOR * np.sin(2 * np.pi * 73 * t) * ((t + .25) / (t[-1] + .25))
        signal[:edge, 0] = fade
        self.assertEqual(bpm.dither_edge_length(signal), 0)
        self.assertEqual(bpm.dither_edge_length(signal[::-1]), edge)

        # Sparse spikes cannot validate an adjacent dither-like prefix.
        candidate = np.zeros((edge + bpm.RATE, 2), dtype="<f4")
        candidate[:edge] = signal[-edge:]
        candidate[edge, 0] = .8
        self.assertEqual(bpm.dither_edge_length(candidate), 0)
        self.assertEqual(bpm.dither_edge_length(candidate[:edge]), 0)

    def test_unknown_and_median_of_adjacent_bpms(self):
        self.assertEqual(bpm.summarize_beats([], 144000), (None, 0))
        self.assertEqual(bpm.summarize_beats([.5], 144000), (None, 1))
        self.assertEqual(bpm.summarize_beats([0, .5, 1, 1.5], 144000), (120.0, 4))
        # Median(120,240)=180, not 60 divided by the median time delta (160).
        self.assertEqual(bpm.summarize_beats([0, .5, .75], 144000), (180.0, 3))
        self.assertEqual(bpm.summarize_beats([0, 23990 / 48000], 144000), (120.1, 2))

    def test_summary_range_is_checked_before_rounding(self):
        self.assertEqual(bpm.summarize_beats([0, 3], 192000), (20.0, 2))
        self.assertEqual(bpm.summarize_beats([0, .15], 192000), (400.0, 2))
        self.assertEqual(bpm.summarize_beats([0, 3.01], 192000), (None, 2))
        self.assertEqual(bpm.summarize_beats([0, 7199 / 48000], 192000), (None, 2))

    def test_summary_excludes_unsupported_intervals_only(self):
        frames = 240000
        digest = hashlib.sha256(b"fixture").hexdigest()
        cases = (
            ([0, .12, 4.12], None),
            ([0, .5, 4.5], 120.0),
            ([0, .12, .62], 120.0),
        )
        for seconds, expected in cases:
            with self.subTest(seconds=seconds):
                estimate, count = bpm.summarize_beats(seconds, frames)
                self.assertEqual((estimate, count), (expected, len(seconds)))
                wire = bpm.encode_result(frames, digest, estimate, seconds, [seconds[-1]])
                header, *events = [json.loads(line) for line in wire.splitlines()]
                self.assertEqual(header["bpm"], expected)
                self.assertEqual(events, [
                    {"frame": round(time * 48000), "downbeat": index == len(seconds) - 1, "unmeasured_before": False}
                    for index, time in enumerate(seconds)
                ])

    def test_invalid_events_are_errors_not_filtered_beats(self):
        invalid = ([float("nan")], [float("inf")], [True], ["0.5"], [-.1],
                   [1], [.999999], [0, 0], [.5, .25], [0, 1 / 96000], [10**1000])
        for stream in invalid:
            with self.subTest(stream=stream), self.assertRaises(ValueError):
                bpm.summarize_beats(stream, 48000)
        # .999999 rounds to EOF and is rejected even though raw seconds <1.
        self.assertEqual(bpm.source_beat_frames([0, .99998], 48000), [0, 47999])

    def test_centered_eof_mask_keeps_source_indices(self):
        exact = bpm.source_mask(48000, [22050, 22050], 51)
        self.assertEqual(exact, (True,) * 50 + (False,))
        # At 1s+one source frame, model position 1s is actually inside source.
        for resampled in (22050, 22051):
            self.assertEqual(bpm.source_mask(48001, [resampled, resampled], 51), (True,) * 51)
        for lengths, count in (([22050, 22051], 51), ([22049, 22049], 51),
                               ([22050, 22050], 50), ([True, True], 1), ([22050], 51)):
            with self.subTest(lengths=lengths, count=count), self.assertRaises(ValueError):
                bpm.source_mask(48000, lengths, count)
        # Product geometry has no private 48-second fixture ceiling.
        frames = 120 * 48000
        self.assertEqual(len(bpm.source_mask(frames, [120 * 22050] * 2, 6001)), 6001)

    def test_schema3_keeps_summary_and_exact_source_frame_events(self):
        digest = hashlib.sha256(b"fixture").hexdigest()
        seconds = [0, .5, .75, 1.25]
        estimate, count = bpm.summarize_beats(seconds, 96000)
        raw = bpm.encode_result(96000, digest, estimate, seconds, [0, .75])
        self.assertTrue(raw.endswith(b"\n"))
        self.assertLessEqual(len(raw), bpm.MAX_OUTPUT_BYTES)
        lines = raw.splitlines()
        header, *events = [json.loads(line) for line in lines]
        self.assertEqual(header, {"schema": 3, "recipe": "beat-this-final0-linear-mel-v1",
                         "frames": 96000, "pcm_sha256": digest, "bpm": 120.0, "beat_count": count})
        self.assertEqual(set(header), {"schema", "recipe", "frames", "pcm_sha256", "bpm", "beat_count"})
        self.assertEqual(len(events), header["beat_count"])
        self.assertEqual(events, [{"frame": 0, "downbeat": True, "unmeasured_before": False},
                                 {"frame": 24000, "downbeat": False, "unmeasured_before": False},
                                 {"frame": 36000, "downbeat": True, "unmeasured_before": False},
                                 {"frame": 60000, "downbeat": False, "unmeasured_before": False}])
        self.assertTrue(all(type(event["frame"]) is int and type(event["downbeat"]) is bool for event in events))
        self.assertTrue(all(len(line) + 1 <= 64 for line in lines[1:]))

    def test_only_detected_pair_spanning_confirmed_silence_has_no_tempo(self):
        import numpy as np

        rate = bpm.RATE
        stereo = np.full((4 * rate, 2), .1, dtype="<f4")
        stereo[rate // 5: rate * 27 // 10] = 0
        cores = bpm.interior_silence_cores(stereo, 0, len(stereo) - 1, bpm.MIN_LOCAL_SILENCE)
        self.assertEqual(cores, [(rate // 5 + bpm.SILENCE_MARGIN_FRAMES,
                                  rate * 27 // 10 - bpm.SILENCE_MARGIN_FRAMES)])
        beats = [.14, 2.8]
        for label, times, gaps, expected, withheld in (
            ("confirmed break", beats, cores, None, [False, True]),
            ("one detection inside", [.14, 1.46, 2.8], cores, None, [False, True, True]),
            ("several detections inside", [.14, .78, 1.46, 2.12, 2.8], cores,
             None, [False, True, True, True, True]),
            ("same three beats on audible samples", [.14, 1.46, 2.8], [], 45.1, [False] * 3),
            ("same timestamps without a confirmed break", beats, [], 22.6, [False, False]),
            ("break begins at the second beat", [0., .27], cores, 222.2, [False, False]),
            ("supported slow pulse train", [index * 2.5 for index in range(8)],
             [(int((index * 2.5 + .27) * rate), int(((index + 1) * 2.5 - .07) * rate))
              for index in range(7)], 24., [False] * 8),
        ):
            with self.subTest(label=label):
                frames = max(len(stereo), round((times[-1] + .1) * rate))
                tempo, count = bpm.summarize_beats(times, frames, silent_cores=gaps)
                self.assertEqual((tempo, count), (expected, len(times)))
                wire = bpm.encode_result(frames, "a" * 64, tempo, times, [times[0]], gaps)
                header, *events = map(json.loads, wire.splitlines())
                self.assertEqual(header["bpm"], expected)
                self.assertEqual([row["frame"] for row in events], bpm.source_beat_frames(times, frames))
                self.assertEqual([row["downbeat"] for row in events], [True] + [False] * (len(times) - 1))
                self.assertEqual([row["unmeasured_before"] for row in events], withheld)

    def test_isolated_pairs_do_not_gain_tempo_across_decoder_breaks(self):
        import numpy as np

        rate = bpm.RATE
        for label, second, rest, expected, withheld in (
            ("two unsupported pairs", [7.14, 9.8], True, None, [False, True, True, True]),
            ("audible second pair", [7.14, 7.64], False, 120., [False, True, True, False]),
        ):
            with self.subTest(label=label):
                stereo = np.full((11 * rate, 2), .1, dtype="<f4")
                stereo[rate // 5:27 * rate // 10] = 0
                stereo[33 * rate // 10:68 * rate // 10] = 0
                if rest:
                    stereo[72 * rate // 10:97 * rate // 10] = 0
                gaps = bpm.interior_silence_cores(stereo, 0, len(stereo) - 1)
                self.assertEqual(len(gaps), 1)
                cores = bpm.interior_silence_cores(stereo, 0, len(stereo) - 1, bpm.MIN_LOCAL_SILENCE)
                beats = [.14, 2.8] + second
                tempo, count = bpm.summarize_beats(beats, len(stereo), (gaps[0][0],), silent_cores=cores)
                self.assertEqual((tempo, count), (expected, 4))
                raw = bpm.encode_result(len(stereo), "a" * 64, tempo, beats, beats[::2], cores)
                header, *events = map(json.loads, raw.splitlines())
                self.assertEqual(header["bpm"], expected)
                self.assertEqual([event["frame"] for event in events], bpm.source_beat_frames(beats, len(stereo)))
                self.assertEqual([event["downbeat"] for event in events], [True, False, True, False])
                self.assertEqual([event["unmeasured_before"] for event in events], withheld)

    def test_wholly_silent_interval_ending_at_out_is_unmeasured(self):
        import numpy as np

        rate = bpm.RATE
        stereo = np.full((6 * rate, 2), .1, dtype="<f4")
        inside, beyond = 48480, 192480
        stereo[inside:beyond] = 0
        cores = bpm.interior_silence_cores(stereo, 0, len(stereo) - 1, bpm.MIN_LOCAL_SILENCE)
        self.assertEqual(cores, [(51840, 189120)])
        pcm_sha = hashlib.sha256(stereo.tobytes()).hexdigest()
        cases = (
            ("wholly silent up to OUT", [1.14, 3.94], None, [False, True]),
            ("audible interval starting at OUT", [3.94, 4.44], 120., [False, False]),
            ("interval ending at IN", [.58, 1.08], 120., [False, False]),
            ("two sparse flanks", [.58, 1.08, 1.14, 3.94, 4.44], 120.,
             [False, False, True, True, False]),
        )
        for name, beats, expected_bpm, missing in cases:
            with self.subTest(case=name):
                summary, count = bpm.summarize_beats(beats, len(stereo), silent_cores=cores)
                self.assertEqual((summary, count), (expected_bpm, len(beats)))
                wire = bpm.encode_result(len(stereo), pcm_sha, summary, beats, beats[:1], cores)
                header, *events = map(json.loads, wire.splitlines())
                self.assertEqual(header["bpm"], expected_bpm)
                self.assertEqual([event["frame"] for event in events], bpm.source_beat_frames(beats, len(stereo)))
                self.assertEqual([event["unmeasured_before"] for event in events], missing)

    def test_confirmed_short_silence_withholds_intervals_and_keeps_beats(self):
        import numpy as np

        rate = bpm.RATE
        stereo = np.zeros((10 * rate, 2), dtype="<f4")
        stereo[:3 * rate, 0] = .1
        stereo[11 * rate // 2:, 0] = .1
        beats = [i / 2 for i in range(19)]
        core = [(3 * rate + bpm.SILENCE_MARGIN_FRAMES,
                 11 * rate // 2 - bpm.SILENCE_MARGIN_FRAMES)]
        self.assertEqual(bpm.interior_silence_cores(stereo, 0, len(stereo) - 1), [])
        self.assertEqual(bpm.interior_silence_cores(stereo, 0, len(stereo) - 1,
                                                    bpm.MIN_LOCAL_SILENCE), core)
        raw = bpm.encode_result(len(stereo), "a" * 64, 120., beats, [0, 4, 8], core)
        header, *events = map(json.loads, raw.splitlines())
        self.assertEqual(header["bpm"], 120.)
        self.assertEqual([row["frame"] for row in events], [int(beat * rate) for beat in beats])
        self.assertEqual([row["frame"] for row in events if row["downbeat"]], [0, 4*rate, 8*rate])
        self.assertEqual([row["frame"] for row in events if row["unmeasured_before"]],
                         [i*rate//2 for i in range(7, 12)])
        # The same geometry is not a missing interval at 24 BPM.
        slow = [i*120000 for i in range(10)]
        self.assertFalse(any(bpm.unmeasured_intervals(slow, [(390000,508000)])))

    def test_silent_gap_with_one_short_flank_does_not_report_bpm(self):
        import numpy as np

        rate = bpm.RATE
        stereo = np.full((7 * rate, 2), .1, dtype="<f4")
        stereo[2 * rate:9 * rate // 2] = 0
        cores = bpm.interior_silence_cores(stereo, 0, len(stereo) - 1, bpm.MIN_LOCAL_SILENCE)
        self.assertEqual(cores, [(2 * rate + bpm.SILENCE_MARGIN_FRAMES,
                                  9 * rate // 2 - bpm.SILENCE_MARGIN_FRAMES)])
        left, right = [.2, .7, 1.2, 1.7], [4.7, 5.2, 5.7, 6.2]
        cases = (
            ("short tail", left, right[:1], True),
            ("short lead", left[-1:], right, True),
            ("matching partial clock", left, right[:2], True),
            ("slower partial clock", left, [4.7, 6.7], False),
            ("two undersampled clocks", left[-2:], right[:2], False),
            ("irregular clock", [.2, 1.1, 1.7], right[:1], False),
        )
        for name, before, after, unsupported in cases:
            with self.subTest(case=name):
                seconds = before + after
                downbeats = [before[0], after[0]]
                digest = hashlib.sha256(stereo.tobytes()).hexdigest()
                tempo, count = bpm.summarize_beats(seconds, len(stereo), silent_cores=cores)
                self.assertEqual(count, len(seconds))
                if unsupported:
                    self.assertEqual(tempo, 120.)
                output = bpm.encode_result(len(stereo), digest, tempo, seconds, downbeats, cores)
                header, *events = map(json.loads, output.splitlines())
                self.assertEqual(header["pcm_sha256"], digest)
                self.assertEqual(events, [
                    {"frame": round(t * rate), "downbeat": t in downbeats,
                     "unmeasured_before": unsupported and index == len(before)}
                    for index, t in enumerate(seconds)
                ])

    def test_beat_at_rest_entry_supplies_the_preceding_audible_clock(self):
        import numpy as np

        cases = (
            ("rest after a short audible clock", 5, [(1.01, 3.71)],
             [(1.08, 3.64)], [.08, .58, 1.08, 3.84], [3.84], 120.),
            ("audible clock between two rests", 9, [(1.01, 3.35), (5.51, 7.85)],
             [(1.08, 3.28), (5.58, 7.78)], [1.06, 3.58, 4.58, 5.58, 7.9], [3.58, 7.9], 60.),
        )
        for name, duration, spans, expected_cores, beats, withheld, expected_bpm in cases:
            with self.subTest(case=name):
                rate = bpm.RATE
                pcm = np.full((duration * rate, 2), .1, dtype="<f4")
                for begin, end in spans:
                    pcm[round(begin * rate):round(end * rate)] = 0
                cores = bpm.interior_silence_cores(pcm, 0, len(pcm) - 1, bpm.MIN_LOCAL_SILENCE)
                self.assertEqual(cores, [(round(a * rate), round(b * rate)) for a, b in expected_cores])
                estimate, count = bpm.summarize_beats(beats, len(pcm), silent_cores=cores)
                self.assertEqual((estimate, count), (expected_bpm, len(beats)))
                anchors = beats[::2]
                wire = bpm.encode_result(len(pcm), hashlib.sha256(pcm.tobytes()).hexdigest(),
                                         estimate, beats, anchors, cores)
                header, *events = map(json.loads, wire.splitlines())
                self.assertEqual(header["bpm"], expected_bpm)
                self.assertEqual([row["frame"] for row in events], [round(t * rate) for t in beats])
                self.assertEqual([row["frame"] for row in events if row["downbeat"]],
                                 [round(t * rate) for t in anchors])
                self.assertEqual([row["frame"] for row in events if row["unmeasured_before"]],
                                 [round(t * rate) for t in withheld])

    def test_detected_beats_inside_rest_with_one_stable_audible_flank(self):
        rate = bpm.RATE
        frames = 7 * rate
        core = [(int(2.07 * rate), int(4.43 * rate))]
        for seconds, withheld in (
            ([.2, .7, 1.2, 1.7, 2.32, 2.82], [4, 5]),
            ([3.64, 4.14, 4.7, 5.2, 5.7, 6.2], [1, 2]),
            ([.2, .7, 1.2, 1.7], []),
            ([4.7, 5.2, 5.7, 6.2], []),
        ):
            with self.subTest(beats=seconds):
                summary, count = bpm.summarize_beats(seconds, frames, silent_cores=core)
                self.assertEqual((summary, count), (120., len(seconds)))
                output = bpm.encode_result(frames, "a" * 64, summary, seconds, seconds[:1], core)
                _, *events = map(json.loads, output.splitlines())
                self.assertEqual([event["frame"] for event in events],
                                 bpm.source_beat_frames(seconds, frames))
                self.assertEqual([i for i, event in enumerate(events) if event["unmeasured_before"]], withheld)

    def test_neighbouring_silence_cores_bound_audible_flank_clocks(self):
        import numpy as np

        rate, duration = bpm.RATE, 14
        stereo = np.full((duration * rate, 2), .1, dtype="<f4")
        for begin, end in ((2., 4.58), (4.8, 7.3)):
            stereo[round(begin * rate):round(end * rate)] = 0
        beats = [.2, .7, 1.2, 1.7, 4.6, 7.4, 8.9, 10.4, 11.9]
        downbeats = [beats[0], beats[4], beats[5]]
        # The middle audible passage has one beat. Its flank must not use
        # intervals from across the next gap to claim a 40 BPM clock.
        for name, pcm, events, anchors, withheld in (
            ("fast to slow", stereo, beats, downbeats, 4.6),
            ("slow to fast", stereo[::-1], [duration - b for b in reversed(beats)],
             [duration - b for b in reversed(downbeats)], duration - 1.7),
        ):
            with self.subTest(direction=name):
                cores = bpm.interior_silence_cores(pcm, 0, len(pcm) - 1, bpm.MIN_LOCAL_SILENCE)
                self.assertEqual(len(cores), 2)
                tempo, count = bpm.summarize_beats(events, len(pcm), silent_cores=cores)
                digest = hashlib.sha256(pcm.tobytes()).hexdigest()
                header, *rows = map(json.loads, bpm.encode_result(
                    len(pcm), digest, tempo, events, anchors, cores).splitlines())
                self.assertEqual(header["beat_count"], count)
                self.assertEqual([row["frame"] for row in rows], bpm.source_beat_frames(events, len(pcm)))
                self.assertEqual([row["frame"] for row in rows if row["downbeat"]],
                                 bpm.source_beat_frames(anchors, len(pcm)))
                self.assertEqual([row["frame"] for row in rows if row["unmeasured_before"]],
                                 [round(withheld * rate)])

    def test_sparse_passages_do_not_report_tempo_across_bracketed_rests(self):
        breaks = [(round(begin * bpm.RATE), round(end * bpm.RATE)) for begin, end in
                  ((1.05, 3.25), (4.15, 6.35), (7.25, 9.45), (10.35, 12.55))]
        beats = [.24, .60, 3.40, 6.46, 9.68, 10.24, 12.66, 13.46]
        anchors = [beats[1], beats[-2]]
        frames = 14 * bpm.RATE
        for name, cores, expected in (
            ("clustered rests", breaks, {3.40, 12.66}),
            ("isolated rest control", breaks[-1:], set()),
            ("uninterrupted control", [], set()),
        ):
            with self.subTest(case=name):
                summary, count = bpm.summarize_beats(beats, frames, silent_cores=cores)
                header, *rows = map(json.loads, bpm.encode_result(
                    frames, "a" * 64, summary, beats, anchors, cores).splitlines())
                self.assertEqual(header["beat_count"], count)
                self.assertEqual([event["frame"] for event in rows], bpm.source_beat_frames(beats, frames))
                self.assertEqual([event["frame"] for event in rows if event["downbeat"]],
                                 bpm.source_beat_frames(anchors, frames))
                self.assertEqual({event["frame"] for event in rows if event["unmeasured_before"]},
                                 {round(time * bpm.RATE) for time in expected})

    def test_wholly_silent_intervals_need_no_flank_clock(self):
        import numpy as np

        rate = bpm.RATE
        begin, end = 33600, 158400
        beats = [.15, .65, 1.05, 1.35, 1.65, 1.95, 2.25, 2.55, 2.85, 3.15, 3.5, 4., 4.5]
        crossing = [round(beat * rate) for beat in beats[2:11]]
        for gap in ("exact", "dither", "quiet"):
            with self.subTest(gap=gap):
                stereo = np.full((5 * rate, 2), .1, dtype="<f4")
                center = stereo[begin:end]
                center[:] = 0
                if gap == "dither":
                    random = np.random.default_rng(153)
                    center[:] = bpm.DITHER_FLOOR * (random.random(center.shape) - random.random(center.shape))
                if gap == "quiet":
                    center[:, 0] = .6 * bpm.DITHER_FLOOR * np.sin(2 * np.pi * 83 * np.arange(len(center)) / rate)
                    center[:, 1] = -center[:, 0]
                cores = bpm.interior_silence_cores(stereo, 0, len(stereo)-1, bpm.MIN_LOCAL_SILENCE)
                expected_cores = [(begin + bpm.SILENCE_MARGIN_FRAMES, end - bpm.SILENCE_MARGIN_FRAMES)]
                self.assertEqual(cores, [] if gap == "quiet" else expected_cores)
                tempo, count = bpm.summarize_beats(beats, len(stereo), silent_cores=cores)
                self.assertEqual((tempo, count), (200.0 if gap == "quiet" else 120.0, len(beats)))
                digest = hashlib.sha256(stereo.tobytes()).hexdigest()
                wire = bpm.encode_result(len(stereo), digest, tempo, beats, [.15, 3.5], cores)
                header, *events = map(json.loads, wire.splitlines())
                self.assertEqual(header["pcm_sha256"], digest)
                self.assertEqual([e["frame"] for e in events], bpm.source_beat_frames(beats, len(stereo)))
                self.assertEqual([e["frame"] for e in events if e["downbeat"]], [7200, 168000])
                self.assertEqual([e["frame"] for e in events if e["unmeasured_before"]],
                                 [] if gap == "quiet" else crossing)

    def test_only_intervals_overlapping_the_silent_core_are_withheld(self):
        rate = bpm.RATE
        beats = [i / 2 for i in range(13)]
        # The first beat inside the core is exactly at IN. Its preceding
        # interval ends at IN, so that interval still has audible support.
        cores = [(2 * rate, 17 * rate // 4)]
        wire = bpm.encode_result(7 * rate, "a" * 64, 120., beats, [0., 2., 4.], cores)
        _, *events = map(json.loads, wire.splitlines())
        self.assertEqual([row["frame"] for row in events], bpm.source_beat_frames(beats, 7 * rate))
        self.assertEqual([row["frame"] for row in events if row["downbeat"]], [0, 2 * rate, 4 * rate])
        self.assertEqual([row["frame"] for row in events if row["unmeasured_before"]],
                         [i * rate // 2 for i in range(5, 10)])

    def test_summary_excludes_intervals_withheld_from_local_tempo(self):
        # Both audible passages are 120 BPM. The 200 BPM pulses in the rest
        # would otherwise outnumber the source-supported intervals.
        frames = 5 * bpm.RATE
        beats = [0, .5, 1, 1.34, 1.64, 1.94, 2.24, 2.54, 2.84, 3.14, 3.44, 3.56, 4.06, 4.56]
        silence = [(51360, 167040)]
        tempo, count = bpm.summarize_beats(beats, frames, silent_cores=silence)
        self.assertEqual((tempo, count), (120.0, len(beats)))
        _, *events = map(json.loads, bpm.encode_result(frames, 'a' * 64, tempo, beats, [0, 3.56], silence).splitlines())
        self.assertEqual([event['frame'] for event in events], bpm.source_beat_frames(beats, frames))
        self.assertEqual(sum(event['unmeasured_before'] for event in events), 9)

    def test_unknown_summary_preserves_zero_one_and_outlier_timing(self):
        digest = hashlib.sha256(b"fixture").hexdigest()
        for seconds, downbeats in (([], []), ([.5], [.5]), ([0, 3.01], [0])):
            with self.subTest(seconds=seconds):
                estimate, count = bpm.summarize_beats(seconds, 192000)
                self.assertIsNone(estimate)
                header, *events = [json.loads(line) for line in
                    bpm.encode_result(192000, digest, estimate, seconds, downbeats).splitlines()]
                self.assertIsNone(header["bpm"])
                self.assertEqual(header["beat_count"], count)
                self.assertEqual([event["frame"] for event in events], bpm.source_beat_frames(seconds, 192000))
        # Local intervals remain actual adjacent intervals, not a constant grid
        # reconstructed from the whole-track median.
        seconds = [0, .5, .75]
        estimate, _count = bpm.summarize_beats(seconds, 96000)
        header, *events = [json.loads(line) for line in
            bpm.encode_result(96000, digest, estimate, seconds, []).splitlines()]
        self.assertEqual(header["bpm"], 180.0)
        frames = [event["frame"] for event in events]
        self.assertEqual([60 * bpm.RATE / (b - a) for a, b in zip(frames, frames[1:])], [120.0, 240.0])

    def test_output_rejects_estimate_without_a_measured_interval(self):
        with self.assertRaises(ValueError):
            bpm.encode_result(3 * bpm.RATE, "a" * 64, 24., [0., 2.5], [0.], [(4800, 115200)])

    def test_output_rejects_invalid_summary_events_and_downbeat_membership(self):
        digest = hashlib.sha256(b"fixture").hexdigest()
        for value, seconds in ((float("nan"), [0, .5]), (float("inf"), [0, .5]),
                               (True, [0, .5]), (19.9, [0, .5]), (400.1, [0, .5]),
                               (120.11, [0, .5]), (120, [.5])):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bpm.encode_result(48000, digest, value, seconds, [])
        for stream in ([float("nan")], [float("inf")], [True], ["0.5"], [-.1],
                       [1], [.999999], [0, 0], [.5, .25], [0, 1 / 96000], [10**1000]):
            with self.subTest(beats=stream), self.assertRaises(ValueError):
                bpm.encode_result(48000, digest, None, stream, [])
            with self.subTest(downbeats=stream), self.assertRaises(ValueError):
                bpm.encode_result(48000, digest, 120.0, [0, .5], stream)
        # A nonmember that rounds to an existing beat frame is still not an
        # original downbeat timestamp; preserve the exact subset requirement.
        for downbeats in ([.25], [1 / 480000], [.5, 0], [.5, .5]):
            with self.subTest(downbeats=downbeats), self.assertRaises(ValueError):
                bpm.encode_result(48000, digest, 120.0, [0, .5], downbeats)
        with self.assertRaises(ValueError):
            bpm.encode_result(48000, "x" * 64, None, [], [])

    def test_maximum_event_geometry_and_whole_output_cap(self):
        digest = hashlib.sha256(b"fixture").hexdigest()
        self.assertEqual(bpm.MAX_EVENTS, bpm.MAX_FRAMES * bpm.FPS // bpm.RATE + 1)
        seconds = [index / bpm.FPS for index in range(bpm.MAX_EVENTS)]
        raw = bpm.encode_result(bpm.MAX_FRAMES, digest, None, seconds, [seconds[0], seconds[-1]])
        header, *events = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(header["beat_count"], 34953)
        self.assertEqual(len(events), 34953)
        self.assertEqual(events[-1], {"frame": (bpm.MAX_EVENTS - 1) * 960, "downbeat": True, "unmeasured_before": False})
        self.assertLess(events[-1]["frame"], bpm.MAX_FRAMES)
        self.assertLessEqual(len(raw), 4 * 1024**2)
        self.assertTrue(all(len(line) + 1 <= 64 for line in raw.splitlines()[1:]))
        with self.assertRaises(ValueError):
            bpm.encode_result(bpm.MAX_FRAMES, digest, None, seconds + [seconds[-1] + .02], [])
        with self.assertRaises(ValueError):
            bpm.encode_result(48000, digest, None, seconds[:52], [])
        with patch.object(bpm, "MAX_EVENTS", 3), self.assertRaises(ValueError):
            bpm.encode_result(96000, digest, None, [0, .5, 1, 1.5], [])
        small = bpm.encode_result(48000, digest, 120.0, [0, .5], [0])
        with patch.object(bpm, "MAX_OUTPUT_BYTES", len(small) - 1), self.assertRaises(ValueError):
            bpm.encode_result(48000, digest, 120.0, [0, .5], [0])
        empty = bpm.encode_result(48000, digest, None, [], [])
        with patch.object(bpm, "MAX_OUTPUT_BYTES", len(empty) - 1), self.assertRaises(ValueError):
            bpm.encode_result(48000, digest, None, [], [])

    def test_pinned_regular_file_content_and_symlink_rejection(self):
        with tempfile.TemporaryDirectory(prefix="conflux-bpm-test-") as temporary:
            path = Path(temporary) / "small-source.py"
            raw = b"# verified fixture, never executed\n"
            path.write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            stream, before = bpm.open_verified(path, len(raw), digest)
            with stream:
                self.assertEqual(stream.read(), raw)
                self.assertEqual(before.st_size, len(raw))
            path.write_bytes(raw.replace(b"verified", b"modified"))
            with self.assertRaises(ValueError):
                bpm.open_verified(path, len(raw), digest)
            alias = path.with_suffix(".alias")
            alias.symlink_to(path)
            with self.assertRaises(OSError):
                bpm.open_verified(alias, path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
            with self.assertRaises(ValueError):
                bpm.open_verified(Path("relative-source.py"), len(raw), digest)

    def test_main_invalid_geometry_cannot_reach_inference(self):
        with patch.object(bpm, "run", side_effect=AssertionError("must not infer")) as infer:
            with patch("sys.argv", ["analyze_bpm.py", "--source-dir", "/unused", "--model", "/unused", "--frames", "0"]):
                with self.assertRaises(ValueError):
                    bpm.main()
            infer.assert_not_called()


if __name__ == "__main__":
    unittest.main()
