#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Synthetic source-clock/tonal truth; no model, playback or downloaded music."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import unittest
import numpy as np

spec=importlib.util.spec_from_file_location('conflux_harmony',Path(__file__).resolve().parents[1]/'tools/timing/analyze_harmony.py')
h=importlib.util.module_from_spec(spec);spec.loader.exec_module(h)


def cadence(tonic=0,minor=False):
    # Score-defined I–IV–V–I or i–iv–V–i, not analyzer profile weights.
    root=48+tonic
    chords=((0,3,7),(5,8,12),(7,11,14),(0,3,7)) if minor else ((0,4,7),(5,9,12),(7,11,14),(0,4,7))
    time=np.arange(h.RATE,dtype=np.float64)/h.RATE
    envelope=np.ones(h.RATE);envelope[:240]=np.linspace(0,1,240);envelope[-240:]=np.linspace(1,0,240)
    pieces=[]
    for chord in chords:
        wave=np.zeros(h.RATE)
        for offset in chord:
            frequency=440*2**((root+offset-69)/12)
            for harmonic in (1,2,3):wave+=np.sin(2*np.pi*frequency*harmonic*time)/harmonic
        pieces.append(wave*envelope*.025)
    mono=np.concatenate(pieces)
    return np.column_stack((mono,mono*.7)).astype('<f4')


def records(pcm):
    raw=pcm.astype('<f4',copy=False).tobytes()
    wire=h.analyze(io.BytesIO(raw),len(pcm));rows=[json.loads(line) for line in wire.splitlines()]
    assert rows[0]['pcm_sha256']==hashlib.sha256(raw).hexdigest()
    return rows[0],rows[1:-1],rows[-1]


class HarmonyWorkerTest(unittest.TestCase):
    def test_score_defined_major_minor_cadences_and_transposition(self):
        for tonic,minor in ((0,False),(2,False),(9,True),(3,True)):
            with self.subTest(tonic=tonic,minor=minor):
                header,rows,end=records(cadence(tonic,minor));row=rows[0]
                self.assertEqual((header['frames'],header['sample_rate'],header['channels']),(192000,48000,2))
                self.assertTrue(end['complete']);self.assertEqual(row['status'],'Estimated')
                self.assertEqual((row['candidates'][0]['tonic'],row['candidates'][0]['mode']),
                                 (tonic,'Minor' if minor else 'Major'))
                self.assertEqual(row['confidence'],'Unknown')

    def test_changed_key_is_local_and_keeps_exact_source_partition(self):
        _,rows,_=records(np.concatenate((cadence(0),cadence(2))))
        self.assertEqual([(r['first_frame'],r['end_frame']) for r in rows],[(0,192000),(192000,384000)])
        self.assertEqual([r['status'] for r in rows],['Estimated','Estimated'])
        self.assertEqual([r['candidates'][0]['tonic'] for r in rows],[0,2])

    def test_shared_diatonic_content_does_not_assert_unique_relative_mode(self):
        t=np.arange(h.WINDOW,dtype=np.float64)/h.RATE
        # Exactly shared C-major/A-natural-minor pitch collection, no tonic/cadence.
        wave=sum(np.sin(2*np.pi*440*2**((60+n-69)/12)*t) for n in (0,2,4,5,7,9,11))*.015
        _,rows,_=records(np.column_stack((wave,wave)).astype('<f4'))
        self.assertIn(rows[0]['status'],('Ambiguous','Unknown'));self.assertEqual(rows[0]['confidence'],'Unknown')

    def test_silence_DC_noise_and_single_pitch_are_not_forced_keys(self):
        t=np.arange(h.WINDOW)/h.RATE
        for pcm in (np.zeros((h.WINDOW,2),dtype='<f4'),np.full((h.WINDOW,2),.2,dtype='<f4'),
                    np.random.default_rng(1894).normal(0,.05,(h.WINDOW,2)).astype('<f4')):
            _,rows,_=records(pcm);self.assertEqual(rows[0]['status'],'Unknown');self.assertEqual(rows[0]['candidates'],[])
        mono=np.sin(2*np.pi*440*t)*.2
        _,rows,_=records(np.column_stack((mono,mono)).astype('<f4'))
        self.assertIn(rows[0]['status'],('Ambiguous','Unknown'))

    def test_low_power_chord_does_not_claim_a_mode(self):
        for seconds in (1.15, 4.0):
            with self.subTest(seconds=seconds):
                time = np.arange(round(seconds * h.RATE)) / h.RATE
                stereo = np.zeros((len(time), 2))
                envelope = np.minimum(1., np.minimum(time, seconds - time) * 140)
                for index, (offset, gain, channels) in enumerate((
                        (0, 1., (1., .62)), (7, .83, (.68, -.96)), (12, .48, (.8, .7)))):
                    root = 440 * 2 ** ((29 + offset - 69) / 12)
                    signal = sum(np.sin(2 * np.pi * root * order * time + .13 * order * index)
                                 / order ** .64 for order in range(1, 13))
                    stereo += (signal * gain * envelope * .05)[:, None] * channels
                _, rows, _ = records(stereo.astype("<f4"))
                result, = rows
                self.assertEqual((result["status"], result["reason"]),
                                 ("Ambiguous", "root-and-fifth-evidence"))
                self.assertEqual(result["confidence"], "Unknown")
                self.assertEqual(len(result["candidates"]), 2)

    def test_rich_two_note_intervals_do_not_supply_a_musical_key(self):
        for root, interval, seconds in ((29, 2, 1.15), (52, 3, 4.0), (64, 4, 4.0)):
            with self.subTest(root=root, interval=interval, seconds=seconds):
                time = np.arange(round(seconds * h.RATE)) / h.RATE
                stereo = np.zeros((len(time), 2))
                envelope = np.minimum(1., np.minimum(time, seconds - time) * 140)
                for index, (offset, gain, channels) in enumerate((
                        (0, 1., (1., .62)), (interval, .83, (.68, -.96)), (12, .48, (.8, .7)))):
                    root_hz = 440 * 2 ** ((root + offset - 69) / 12)
                    signal = sum(np.sin(2 * np.pi * root_hz * order * time + .13 * order * index)
                                 / order ** .64 for order in range(1, 13))
                    stereo += (.05 * signal * gain * envelope)[:, None] * channels
                _, rows, _ = records(stereo.astype("<f4"))
                result, = rows
                self.assertEqual((result["status"], result["reason"]),
                                 ("Ambiguous", "two-pitch-evidence"))
                self.assertEqual(result["confidence"], "Unknown")
                self.assertEqual(len(result["candidates"]), 2)
                self.assertEqual((result["first_frame"], result["end_frame"]), (0, len(time)))

    def test_sustained_note_overtones_do_not_supply_a_musical_key(self):
        time = np.arange(h.WINDOW) / h.RATE
        for midi, harmonics, exponent in ((60, range(1, 17), .5), (48, range(2, 9), 1.)):
            with self.subTest(midi=midi, harmonics=harmonics):
                frequency = 440 * 2 ** ((midi - 69) / 12)
                tone = sum(np.sin(2 * np.pi * frequency * order * time) / order ** exponent
                           for order in harmonics) * .03
                _, rows, _ = records(np.column_stack((tone, -.7 * tone)).astype("<f4"))
                self.assertEqual((rows[0]["status"], rows[0]["reason"]),
                                 ("Ambiguous", "single-pitch-evidence"))
                self.assertEqual(rows[0]["confidence"], "Unknown")
                self.assertEqual(len(rows[0]["candidates"]), 2)

    def test_strong_low_bass_overtones_do_not_supply_a_musical_key(self):
        time = np.arange(h.WINDOW) / h.RATE
        for midi, first, weights in ((21, 2, (1., .92, .8, .66, .55)),
                                     (28, 1, (1., .92, .8, .69, .65, .45))):
            with self.subTest(midi=midi, first=first):
                fundamental = 440 * 2 ** ((midi - 69) / 12)
                bass = .06 * sum(amp * np.sin(2 * np.pi * fundamental * harmonic * time + .19 * harmonic)
                                 for harmonic, amp in enumerate(weights, first))
                _, rows, _ = records(np.column_stack((bass, -.63 * bass)).astype("<f4"))
                result, = rows
                self.assertEqual((result["status"], result["reason"]),
                                 ("Ambiguous", "single-pitch-evidence"))
                self.assertEqual(result["confidence"], "Unknown")
                self.assertEqual((result["first_frame"], result["end_frame"]), (0, h.WINDOW))
                self.assertEqual(len(result["candidates"]), 2)

    def test_interval_peaks_include_band_edges_but_exclude_their_neighbors(self):
        time = np.arange(h.WINDOW) / h.RATE
        for low, high, expected in ((25., 3520., [25., 440., 3520.]),
                                    (24.75, 3520.25, [440.])):
            with self.subTest(low=low, high=high):
                tones = sum(np.sin(2 * np.pi * frequency * time) for frequency in (low, 440., high))
                center, power = h.harmonic_peaks(np.column_stack((tones, -.7 * tones)))
                np.testing.assert_allclose(center[power > .01 * power.max()], expected, atol=.01, rtol=0)

    def test_single_note_with_partial_at_chroma_band_edge(self):
        # A1 sits on the lower edge. At the other end the fifth harmonic
        # of the higher note peaks in the last included frequency bin.
        for fundamental in (55., 703.7):
            with self.subTest(fundamental=fundamental):
                time = np.arange(h.WINDOW) / h.RATE
                tone = .04 * sum(gain * np.sin(2 * np.pi * fundamental * partial * time)
                                 for partial, gain in ((1, 1.), (3, .7), (5, .6)))
                _, rows, _ = records(np.column_stack((tone, -.72 * tone)).astype("<f4"))
                result, = rows
                self.assertEqual((result["status"], result["reason"]),
                                 ("Ambiguous", "single-pitch-evidence"))
                self.assertEqual(len(result["candidates"]), 2)
                self.assertEqual(result["confidence"], "Unknown")

    def test_detuned_unison_voices_do_not_supply_a_musical_key(self):
        time = np.arange(h.WINDOW) / h.RATE
        for midi, spread, tail_seconds in ((21, 7, 3.95), (36, 12, 2.5), (48, 20, 1.5), (60, 25, .7)):
            with self.subTest(midi=midi, spread=spread):
                fundamental = 440 * 2 ** ((midi - 69) / 12)
                offsets = (-spread, 0, spread)
                voices = np.column_stack([
                    .018 * sum(
                        np.sin(2 * np.pi * fundamental * 2 ** (offset / 1200) * order * time +
                               .19 * order + .71 * voice + .34 * channel)
                        / (np.sqrt(order) * (1 + voice * .15))
                        for voice, offset in enumerate(detunings)
                        for order in range(1, 15))
                    for channel, detunings in enumerate((offsets, offsets[::-1]))
                ])
                _, rows, _ = records(voices)
                self.assertEqual((rows[0]["status"], rows[0]["reason"]),
                                 ("Ambiguous", "single-pitch-evidence"))
                self.assertEqual(rows[0]["confidence"], "Unknown")
                self.assertEqual(len(rows[0]["candidates"]), 2)
                chord = .05 * sum(
                    np.sin(2 * np.pi * fundamental * 2 ** (interval / 12) * harmonic * time)
                    / harmonic for interval in (4, 7) for harmonic in (1, 2, 3))
                with_chord = voices + chord[:, None] * [1., .72]
                _, rows, _ = records(with_chord)
                self.assertEqual(rows[0]["status"], "Estimated")

                tail = round(tail_seconds * h.RATE)
                intro = cadence()
                _, rows, _ = records(np.concatenate((intro, voices[:tail])))
                self.assertEqual((rows[1]["first_frame"], rows[1]["end_frame"]),
                                 (h.WINDOW, h.WINDOW + tail))
                self.assertEqual((rows[1]["status"], rows[1]["reason"]),
                                 ("Ambiguous", "single-pitch-evidence"))
                self.assertEqual(rows[1]["confidence"], "Unknown")
                _, rows, _ = records(np.concatenate((intro, with_chord[:tail])))
                self.assertEqual(rows[1]["status"], "Estimated")

    def test_noise_bursts_do_not_turn_a_sustained_note_into_a_key(self):
        time = np.arange(h.WINDOW) / h.RATE
        for midi, harmonics, exponent in ((60, range(1, 17), .5), (21, range(2, 7), .2)):
            frequency = 440 * 2 ** ((midi - 69) / 12)
            tone = .035 * sum(np.sin(2 * np.pi * frequency * order * time + .19 * order)
                             / order ** exponent for order in harmonics)
            length = round(.08 * h.RATE)
            burst = np.random.default_rng(728).normal(0, .55, length) * np.hanning(length)
            # The same source transient affects one FFT window at 1.88 s
            # and two overlapping windows at 2.20 s.
            for times in ((1.88,), (2.20,), (1.18, 2.55)):
                with self.subTest(midi=midi, disturbance="unpitched", times=times):
                    wave = tone.copy()
                    for seconds in times:
                        start = round(seconds * h.RATE)
                        wave[start:start + length] += burst
                    _, rows, _ = records(np.column_stack((wave, -.7 * wave)).astype("<f4"))
                    result, = rows
                    self.assertEqual((result["status"], result["reason"]),
                                     ("Ambiguous", "single-pitch-evidence"))
                    self.assertEqual((result["first_frame"], result["end_frame"]), (0, h.WINDOW))
                    self.assertEqual(result["confidence"], "Unknown")
                    self.assertEqual(len(result["candidates"]), 2)
            chord_length = round(.28 * h.RATE)
            clip = np.arange(chord_length) / h.RATE
            chord = .105 * sum(np.sin(2 * np.pi * 440 * 2 ** ((note - 69) / 12) * clip)
                               for note in (52, 55, 64)) * np.hanning(chord_length)
            for chord_time, noise_time in ((1.88, None), (1.18, 2.55), (2.55, 1.18)):
                with self.subTest(midi=midi, chord=chord_time, noise=noise_time):
                    wave = tone.copy()
                    start = round(chord_time * h.RATE)
                    wave[start:start + chord_length] += chord
                    if noise_time is not None:
                        start = round(noise_time * h.RATE)
                        wave[start:start + length] += burst
                    _, rows, _ = records(np.column_stack((wave, -.7 * wave)).astype("<f4"))
                    result, = rows
                    self.assertEqual((result["status"], result["reason"]), ("Estimated", "profile-match"))

    def test_channel_sign_and_gain_do_not_cancel_tonal_evidence(self):
        pcm=cadence();_,baseline,_=records(pcm)
        for changed in (pcm*np.array([1,-1],dtype='<f4'),pcm*.25):
            _,rows,_=records(changed)
            self.assertEqual(rows[0]['status'],baseline[0]['status'])
            self.assertEqual([(x['tonic'],x['mode']) for x in rows[0]['candidates']],
                             [(x['tonic'],x['mode']) for x in baseline[0]['candidates']])
            np.testing.assert_allclose(rows[0]['chroma'],baseline[0]['chroma'],rtol=0,atol=1e-6)

    def test_near_silent_tail_does_not_override_a_louder_chord(self):
        def chord(notes, seconds):
            time = np.arange(round(seconds * h.RATE)) / h.RATE
            frequencies = 440 * np.exp2((np.asarray(notes) - 69) / 12)
            samples = .03 * np.sin(2 * np.pi * frequencies[:, None] * time).sum(axis=0)
            fade = np.linspace(0, 1, 240)
            samples[:240] *= fade
            samples[-240:] *= fade[::-1]
            return samples

        loud = chord((48, 52, 55, 60), 1.1)
        residual = chord((56, 59, 63), 2.9) * 1e-4
        for gain in (1., 1e-4):
            with self.subTest(gain=gain):
                mono = np.concatenate((loud, residual)) * gain
                _, rows, _ = records(np.column_stack((mono, mono * .7)).astype("<f4"))
                self.assertEqual(rows[0]['status'], 'Estimated')
                self.assertEqual((rows[0]['candidates'][0]['tonic'],
                                  rows[0]['candidates'][0]['mode']), (0, 'Major'))

    def test_edge_silence_cannot_complete_a_short_chord(self):
        # An octave-doubled C major chord is too short on its own. Stereo
        # zeros before or after it cannot supply the missing tonal evidence.
        length = h.RATE // 5
        time = np.arange(length) / h.RATE
        chord = .03 * sum(np.sin(2 * np.pi * 440 * 2**((note - 69) / 12) * time)
                          for note in (48, 52, 55, 60))
        fade = np.linspace(0, 1, 240)
        chord[:240] *= fade
        chord[-240:] *= fade[::-1]
        clip = np.column_stack((chord, .7 * chord)).astype('<f4')
        self.assertEqual(records(clip)[1][0]['reason'], 'short')
        # The recorder's zero level may differ between the two channels.
        for offset in (0, (h.WINDOW - length) // 2, h.WINDOW - length):
            for bias in ((0., 0.), (2**-15, -2**-15), (0., .002)):
                with self.subTest(offset=offset, bias=bias):
                    pcm = np.zeros((h.WINDOW, 2), dtype='<f4')
                    pcm[offset:offset + length] = clip
                    pcm += bias
                    _, (row,), _ = records(pcm)
                    self.assertEqual((row['first_frame'], row['end_frame']), (0, h.WINDOW))
                    self.assertEqual((row['status'], row['reason']), ('Unknown', 'short-active-span'))
                    self.assertEqual(row['candidates'], [])

    def test_short_chord_between_different_recording_levels(self):
        clip = cadence(3, minor=True)[:h.RATE // 5]
        first = (h.WINDOW - len(clip)) // 2
        for left, right in (((0., 0.), (.001, 0.)),
                            ((2**-15, 0.), (0., -2**-15))):
            with self.subTest(left=left, right=right):
                pcm = np.empty((h.WINDOW, 2), dtype='<f4')
                pcm[:first] = left
                pcm[first:first + len(clip)] = clip
                pcm[first + len(clip):] = right
                _, (row,), _ = records(pcm)
                self.assertEqual((row['status'], row['reason']), ('Unknown', 'short-active-span'))
                self.assertEqual(row['candidates'], [])

    def test_constant_padding_preserves_exact_fft_of_quiet_stereo_audio(self):
        # Only one channel changes at each boundary, with a long rest between.
        bias = np.array([.002, -.001], dtype='<f4')
        for trailing in (bias, (0., -.002)):
            with self.subTest(trailing=trailing):
                pcm = np.tile(bias, (h.WINDOW, 1))
                pcm[100 + h.FFT:] = trailing
                pcm[100, 0] = np.nextafter(bias[0], np.float32(1))
                pcm[100 + h.FFT - 1, 1] = np.nextafter(bias[1], np.float32(1))
                self.assertNotEqual(records(pcm)[1][0]['reason'], 'short-active-span')
                pcm[100, 0] = bias[0]
                self.assertEqual(records(pcm)[1][0]['reason'], 'short-active-span')

    def test_active_span_includes_both_channels_and_internal_rests(self):
        # Exactly one FFT from first to last sample. Neither channel alone
        # spans the interval, and the middle is digitally silent.
        pcm = np.zeros((h.WINDOW, 2), dtype='<f4')
        pcm[100, 0] = 1e-12
        pcm[100 + h.FFT - 1, 1] = -1e-12
        self.assertNotEqual(records(pcm)[1][0]['reason'], 'short-active-span')
        pcm[100, 0] = 0.
        pcm[101, 0] = 1e-12
        self.assertEqual(records(pcm)[1][0]['reason'], 'short-active-span')

    def test_one_silent_frame_does_not_double_weight_the_final_chord(self):
        length = h.FFT + h.HOP
        time = np.arange(length // 2) / h.RATE

        def chord(root):
            wave = sum(np.sin(2 * np.pi * 440 * 2**((root + step - 69) / 12) * time)
                       for step in (0, 4, 7)) * .03
            fade = np.linspace(0, 1, 240)
            wave[:240] *= fade
            wave[-240:] *= fade[::-1]
            return wave

        # C to D can turn an abstention into an estimate. C to B can
        # change the estimated key. The added silence supplies no new chord.
        for second in (50, 59):
            with self.subTest(second=second):
                mono = np.concatenate((chord(48), chord(second)))
                pcm = np.column_stack((mono, .7 * mono)).astype("<f4")
                _, (aligned,), _ = records(pcm)
                _, (extended,), _ = records(np.pad(pcm, ((0, 1), (0, 0))))
                self.assertEqual(extended["end_frame"], length + 1)
                self.assertEqual(extended["status"], aligned["status"])
                for field in ("tonic", "mode"):
                    self.assertEqual(extended["candidates"][0][field], aligned["candidates"][0][field])
                np.testing.assert_allclose(extended["chroma"], aligned["chroma"], atol=1e-4, rtol=0)

    def test_unknown_short_tail_is_retained_without_padding_or_extrapolation(self):
        _,rows,end=records(np.concatenate((cadence(),np.zeros((13,2),dtype='<f4'))))
        self.assertEqual((rows[1]['first_frame'],rows[1]['end_frame']),(192000,192013))
        self.assertEqual((rows[1]['status'],rows[1]['reason']),('Unknown','short'));self.assertEqual(end['window_count'],2)

    def test_invalid_extent_nonfinite_and_frame_types_fail(self):
        for frames in (True,0,-1,1.5,h.MAX_FRAMES+1):
            with self.assertRaises(ValueError):h.validate_frames(frames)
        for raw,frames in ((b'',1),(b'\0'*7,1),(b'\0'*9,1)):
            with self.assertRaises(ValueError):h.analyze(io.BytesIO(raw),frames)
        for value in (float('nan'),float('inf'),-float('inf')):
            pcm=np.zeros((1,2),dtype='<f4');pcm[0,1]=value
            with self.assertRaises(ValueError):h.analyze(io.BytesIO(pcm.tobytes()),1)

    def test_short_reads_preserve_exact_identity_and_window_bounds(self):
        class Short(io.BytesIO):
            def read(self,count=-1):return super().read(min(count,3))
        raw=b'\0'*80;wire=h.analyze(Short(raw),10);rows=[json.loads(x) for x in wire.splitlines()]
        self.assertEqual(rows[0]['pcm_sha256'],hashlib.sha256(raw).hexdigest())
        self.assertEqual((rows[1]['first_frame'],rows[1]['end_frame'],rows[1]['status']),(0,10,'Unknown'))


if __name__=='__main__':unittest.main()
