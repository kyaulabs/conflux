#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fixed offline, estimated BPM worker; never run on the GUI/audio callback.

Beat This b95c8ab0c58c2d9fcfd40508ae8dffbc05ac4f5c and its published
final0 weights are MIT licensed, copyright 2024 Institute of Computational
Perception, JKU Linz, Austria. The caller supplies that unmodified source tree
and its LICENSE; no third-party code or weights are bundled here.

The summary is a median of estimated adjacent beat intervals, not calibrated
confidence, a constant-tempo assertion, or permission to synchronize decks.
Timing rows retain source-aligned beat and downbeat estimates. Confirmed padding
at the edges or a long break in the source does not supply evidence
for a continuous beat grid. Source validation does not establish musical accuracy.
The parent owns cancellation, process-group cleanup and the wall/output/address-space budget.
"""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import hashlib
from itertools import groupby, pairwise
import json
import math
import os
from pathlib import Path
import stat
import statistics
import sys
import types

RATE, CHANNELS, FPS = 48000, 2, 50
MODEL_RATE, MODEL_FFT_SIZE = 22050, 1024
MAX_FRAMES = 33554432
MAX_EVENTS = 34953
MAX_OUTPUT_BYTES = 4 * 1024**2
SILENCE_MARGIN_FRAMES = 70 * RATE // 1000
# The longest local tempo interval is 3 seconds (20 BPM). Leave a longer
# hole after allowing the same margin as at the track edges.
MIN_INTERIOR_SILENCE = 3 * RATE + 2 * SILENCE_MARGIN_FRAMES
# Local intervals need audible support even when the detector continues to
# predict a musical grid through a break. Leave shorter musical rests alone.
MIN_LOCAL_SILENCE = 2 * RATE + 2 * SILENCE_MARGIN_FRAMES
# Confirm dither-sized samples only next to clearly active music. At least
# 5% of each required 250 ms side must exceed 256 steps of the digital floor.
DITHER_FLOOR = 2 ** -15
DITHER_CONTEXT_FRAMES = RATE // 4
DITHER_CONTEXT_FLOOR = DITHER_FLOOR * 256
DITHER_CORRELATION_FRAMES = RATE // 100
MAX_DITHER_ABS_CORRELATION = .25
MAX_DITHER_WINDOW_POWER_RATIO = 4
RECIPE = "beat-this-final0-linear-mel-v1"
MODEL_BYTES = 81058141
MODEL_SHA256 = "8c328b45f59d8dd3dff219253ff6a8d6482be57d0133a29140e2febbf8eb8331"
# Exact critical import closure from the retained b95c8ab0 source provenance.
# Execute these verified buffers in dependency order, not unpinned __init__.py.
SOURCE_PINS = {
    "beat_this/utils.py": (4150, "779d6102ea28bdf94c8227157790191f5abbbb4564d0c36ce5ce0859e067cfab"),
    "beat_this/model/roformer.py": (4374, "c83fa0047fe726bbfdb33658f40a0f9e721c5796067bfda560092e5969d50722"),
    "beat_this/model/beat_tracker.py": (12582, "bfa2fd212b4d6bf00b007eb0e606a6b11f1f7fc44c95bd1121ef5d2a934a923f"),
    "beat_this/model/postprocessor.py": (8406, "431d6aeef41a8e9e9e63ee2577e895a5e214e0dbbcd2d505458cdfec02a611ee"),
    "beat_this/preprocessing.py": (1767, "5aaeefa811c2fd1340c8a45233af4c2e814720b65c2124e59e78538fed03b3bc"),
    "beat_this/inference.py": (12781, "ccccff4665399b931ebf181b73d264a6ad64fc1fe8acb4d3b950df825c47ce2d"),
}
# Versions of the existing, separately installed 15-wheel CPU lock.
DEPENDENCIES = {
    "torch": "2.11.0+cpu", "torchaudio": "2.11.0+cpu", "numpy": "2.5.4",
    "einops": "0.8.2", "rotary-embedding-torch": "0.9.1", "soxr": "1.1.0",
    "fsspec": "2026.9.0", "networkx": "3.7", "setuptools": "81.0.0",
    "sympy": "1.14.0", "typing_extensions": "4.16.0", "filelock": "4.2.4",
    "Jinja2": "3.1.6", "MarkupSafe": "3.0.4", "mpmath": "1.3.0",
}


def validate_frames(frames):
    if type(frames) is not int or not 1 <= frames <= MAX_FRAMES:
        raise ValueError("frames must be an integer between 1 and 33554432")
    return frames


def validate_pcm(pcm, frames):
    validate_frames(frames)
    if not isinstance(pcm, (bytes, bytearray)) or len(pcm) != frames * CHANNELS * 4:
        raise ValueError("expected exact stereo 48000 Hz little-endian float32 PCM")
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<f4")
    # Keep the temporary finite-sample mask bounded even for a maximum-length track.
    block_samples = 1 << 20
    for start in range(0, samples.size, block_samples):
        if not np.isfinite(samples[start:start + block_samples]).all():
            raise ValueError("nonfinite input PCM")


def read_pcm(stream, frames):
    expected = validate_frames(frames) * CHANNELS * 4
    pcm = bytearray()
    while len(pcm) <= expected:
        block = stream.read(min(1048576, expected + 1 - len(pcm)))
        if not block:
            break
        pcm.extend(block)
    validate_pcm(pcm, frames)
    return pcm


def source_mask(frames, resampled_lengths, logit_frames):
    validate_frames(frames)
    numerator = frames * MODEL_RATE
    permitted = {numerator // RATE, (numerator + RATE - 1) // RATE}
    if (type(resampled_lengths) not in (list, tuple) or len(resampled_lengths) != 2 or
            any(type(n) is not int or n <= 0 or n not in permitted for n in resampled_lengths) or
            resampled_lengths[0] != resampled_lengths[1] or type(logit_frames) is not int or
            logit_frames != resampled_lengths[0] // (MODEL_RATE // FPS) + 1):
        raise ValueError("unexpected resampled/centered frontend geometry")
    # Contiguous source prefix BEFORE peak pooling; exclude a centered EOF bin
    # without shifting eligible source timestamps or suppressing its neighbour.
    return tuple(k * RATE < frames * FPS for k in range(logit_frames))


def first_nonzero_frame(stereo, noise_floor=0):
    import numpy as np

    # Find nonzero PCM in either channel without allocating a mask for the
    # entire track. Signed zeros are silent in the default exact check.
    block_frames = 1 << 16
    for start in range(0, len(stereo), block_frames):
        block = stereo[start:start + block_frames]
        present = np.any(np.abs(block) > noise_floor if noise_floor else block, axis=1)
        if present.any():
            return start + int(present.argmax())
    return None


def interior_inactive_spans(stereo, first, last, noise_floor=0, minimum_frames=MIN_INTERIOR_SILENCE):
    import numpy as np

    # A qualifying gap cannot fit inside one block. Only the first and last
    # active frames of each nonempty block are needed to find such a gap.
    block_frames = 1 << 16
    spans = []
    previous_end = first + 1
    for start in range(first, last + 1, block_frames):
        left, right = stereo[start:min(start + block_frames, last + 1)].T
        if noise_floor:
            present = (np.abs(left) > noise_floor) | (np.abs(right) > noise_floor)
        else:
            present = np.logical_or(left, right)
        if not present.any():
            continue
        active_start = start + int(present.argmax())
        if active_start - previous_end >= minimum_frames:
            spans.append((previous_end, active_start))
        previous_end = start + len(present) - int(present[::-1].argmax())
    return spans


def has_signal_structure(stereo):
    import numpy as np

    width = DITHER_CORRELATION_FRAMES
    first_power = (stereo[:width].astype(np.float64)**2).sum(axis=0)

    def structured_windows(samples):
        windows = samples.reshape(-1, width, CHANNELS).astype(np.float64)
        power = (windows**2).sum(axis=1)
        if np.any(np.maximum(power, first_power) >
                  MAX_DITHER_WINDOW_POWER_RATIO * np.minimum(power, first_power)):
            return True

        before, after = windows[:, :-1], windows[:, 1:]
        product = np.abs((before * after).sum(axis=1))
        pair_energy = np.sqrt((before**2).sum(axis=1) * (after**2).sum(axis=1))
        return bool(np.any(product > MAX_DITHER_ABS_CORRELATION * pair_energy))

    # Evaluate the same windows in bounded batches. Include a full window
    # ending at the core boundary when the final window is partial.
    block = 64 * width
    full_frames = len(stereo) // width * width
    for start in range(0, full_frames, block):
        if structured_windows(stereo[start:min(start + block, full_frames)]):
            return True
    return full_frames != len(stereo) and structured_windows(stereo[-width:])


def has_dither_context(stereo):
    import numpy as np

    return np.count_nonzero(np.any(np.abs(stereo) >= DITHER_CONTEXT_FLOOR, axis=1)) >= DITHER_CONTEXT_FRAMES // 20


def dither_edge_length(stereo):
    # Use one adjoining passage at a file edge. Check the whole low-level
    # core for structure so quiet fades and rhythmic effects stay eligible.
    boundary = first_nonzero_frame(stereo, DITHER_FLOOR)
    if boundary is None or boundary < MIN_INTERIOR_SILENCE:
        return 0
    if not has_dither_context(stereo[boundary:boundary + DITHER_CONTEXT_FRAMES]):
        return 0
    if has_signal_structure(stereo[:boundary - SILENCE_MARGIN_FRAMES]):
        return 0
    return boundary


def interior_silence_cores(stereo, first, last, minimum_frames=MIN_INTERIOR_SILENCE):
    """Return source ranges of prolonged exact silence or dither-like activity."""
    if last - first <= minimum_frames:
        return []
    margin = SILENCE_MARGIN_FRAMES
    spans = set(interior_inactive_spans(stereo, first, last, minimum_frames=minimum_frames))
    context = DITHER_CONTEXT_FRAMES
    for begin, end in interior_inactive_spans(stereo, first, last, DITHER_FLOOR, minimum_frames):
        if (begin, end) in spans:
            continue
        sides = (stereo[max(first, begin - context):begin],
                 stereo[end:min(last + 1, end + context)])
        if all(map(has_dither_context, sides)) and not has_signal_structure(stereo[begin + margin:end - margin]):
            spans.add((begin, end))

    cores = []
    for begin, end in sorted(spans):
        begin += margin
        end -= margin
        if cores and begin <= cores[-1][1]:
            cores[-1] = (cores[-1][0], max(cores[-1][1], end))
        else:
            cores.append((begin, end))
    return cores


def source_beat_frames(seconds, frames):
    validate_frames(frames)
    if type(seconds) not in (list, tuple) or len(seconds) > min(MAX_EVENTS, frames * FPS // RATE + 1):
        raise ValueError("invalid bounded beat stream")
    result, previous = [], None
    for value in seconds:
        if type(value) not in (int, float):
            raise ValueError("invalid beat timestamp type")
        try:
            valid = math.isfinite(value) and 0 <= value < frames / RATE
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("nonfinite or out-of-source beat timestamp")
        frame = round(value * RATE)
        if (not 0 <= frame < frames or
                (previous is not None and (value <= previous or frame <= result[-1]))):
            raise ValueError("beat timestamps must have distinct increasing source frames")
        result.append(frame)
        previous = value
    return result


def supported_logit_ranges(mask, first, last, gaps):
    """Keep the original model frame indices when removing silent spans."""
    tick = RATE // FPS
    margin = SILENCE_MARGIN_FRAMES
    start = max(0, (first - margin + tick - 1) // tick)
    stop = min(sum(mask), (last + margin) // tick + 1)
    for begin, end in gaps:
        before = min(stop, (begin + tick - 1) // tick)
        if start < before:
            yield start, before
        start = max(start, (end + tick - 1) // tick)
        if start >= stop:
            return
    if start < stop:
        yield start, stop


def nearby_downbeat_beats(beats, peaks, limit):
    distances, tied = {}, set()
    for peak in peaks:
        after = bisect_left(beats, peak)
        # Compare on the source clock. Subtracting seconds can break an
        # exact tie differently after shifting the whole passage one tick.
        if (0 < after < len(beats) and
                2 * round(peak * RATE) == round(beats[after - 1] * RATE) + round(beats[after] * RATE)):
            tied.update(beats[after - 1:after + 1])
            continue
        nearest = min(beats[max(0, after - 1):after + 1], key=lambda beat: abs(beat - peak))
        distances[nearest] = min(distances.get(nearest, math.inf), abs(nearest - peak))
    supported = {beat for beat, distance in distances.items() if distance <= limit + 1e-12}
    return supported, tied.difference(distances)


def supported_downbeats(postprocessor, beats, proposed, logits):
    # Using the same head as the beat input returns its peaks before snapping.
    positive, _ = postprocessor(logits, logits)
    supported, tied_only = nearby_downbeat_beats(beats, positive, .150)
    # Weak evidence may corroborate a distant assignment, but it cannot
    # decide which neighbor a midpoint was meant to label.
    proposed = [time for time in proposed if time not in tied_only]
    if any(time not in supported for time in proposed):
        # A lower (25%) threshold can corroborate an existing nearby label.
        # It cannot generate new downbeats or move a timestamp.
        corroboration = logits + math.log(3)
        weaker, _ = postprocessor(corroboration, corroboration)
        corroborated, _ = nearby_downbeat_beats(beats, weaker, .070)
        supported.update(corroborated)
    return [time for time in proposed if time in supported]


def decode_source_events(postprocessor, beat, downbeat, mask, first, last, gaps):
    beats, downbeats = [], []
    for start, stop in supported_logit_ranges(mask, first, last, gaps):
        # Peak pooling and nearest-beat matching must stay within the same
        # supported source span. Passing interior holes as padding would
        # squeeze the masked frames out of the upstream decoder's clock.
        local_beats, local_downbeats = postprocessor(beat[start:stop], downbeat[start:stop])
        if not len(local_beats):
            continue  # The decoder may emit downbeat peaks without a beat anchor.
        if len(local_downbeats):
            local_downbeats = supported_downbeats(postprocessor, local_beats, local_downbeats, downbeat[start:stop])
        offset = start / FPS
        beats.extend(float(time) + offset for time in local_beats)
        downbeats.extend(float(time) + offset for time in local_downbeats)
    return beats, downbeats


SUBDIVISION_TICK = RATE // FPS
FASTEST_LOCAL_PERIOD = RATE * 15 // 100
SUBDIVISION_ANCHOR_BEATS = 13
SUBDIVISION_WINDOW_BEATS = 8
MAX_UNCONFIRMED_SUBDIVISION_WINDOWS = 16


def fit_subdivision_clock(points):
    indexes, frames = zip(*points)
    centre_index, centre_frame = statistics.mean(indexes), statistics.mean(frames)
    divisor = sum((index - centre_index) ** 2 for index in indexes)
    period = sum((index - centre_index) * (frame - centre_frame) for index, frame in points) / divisor
    return centre_frame - centre_index * period, period


def subdivision_anchor(frames, downbeats, start):
    frames = frames[start:start + SUBDIVISION_ANCHOR_BEATS]
    if not all(FASTEST_LOCAL_PERIOD <= b - a <= 2 * FASTEST_LOCAL_PERIOD + 2 * SUBDIVISION_TICK
               for a, b in pairwise(frames)):
        return None
    phase = Counter(index % 4 for index, frame in enumerate(frames) if frame in downbeats)
    if len(phase) != 1 or max(phase.values()) < 2:
        return None
    bar_phase, = phase
    points = list(enumerate(frames))
    fitted = fit_subdivision_clock(points)
    origin, period = fitted
    # Account for 50 Hz quantization before treating the doubled rate as
    # outside CONFLUX's existing 20–400 BPM local-clock range.
    if not FASTEST_LOCAL_PERIOD <= period <= (
            2 * FASTEST_LOCAL_PERIOD - SUBDIVISION_TICK / (SUBDIVISION_ANCHOR_BEATS - 1)):
        return None
    if any(abs(frame - (origin + index * period)) > SUBDIVISION_TICK for index, frame in points):
        return None
    return points, bar_phase, fitted


def subdivision_slots(frames, origin, period, start):
    grid = {}
    # A four-beat bar on the faster grid can start near the end of this
    # window and only be corroborated by the next downbeat beyond it.
    for slot in range(2 * start, 2 * (start + SUBDIVISION_WINDOW_BEATS) + 4):
        predicted = origin + slot * period / 2
        where = bisect_left(frames, predicted)
        choices = frames[max(0, where - 1):where + 1]
        if choices:
            matched = min(choices, key=lambda value: abs(value - predicted))
            if abs(matched - predicted) <= min(2 * SUBDIVISION_TICK, period / 6):
                grid[slot] = matched
    return grid


def fast_subdivisions_in_span(frames, downbeats, beat_logits, bar_logits, first_tick, end_tick):
    def bar_peak(frame):
        # Keep the same source bounds as the decoder, including the last beat.
        tick = frame // SUBDIVISION_TICK
        return max(bar_logits[max(first_tick, tick - 1):min(end_tick, tick + 2)])

    rejected = set()
    confirmed_through = -1
    # A proposed subdivision needs three distinct events between its primary
    # beats. The largest span is one primary period plus both match tolerances.
    max_primary_span = 2 * FASTEST_LOCAL_PERIOD + 4 * SUBDIVISION_TICK
    last_triplet = next((index for index in range(len(frames) - 3, -1, -1)
                         if frames[index + 2] - frames[index] <= max_primary_span), -1)
    anchor_count = min(last_triplet + 1, len(frames) - SUBDIVISION_ANCHOR_BEATS + 1)
    for anchor_start in range(anchor_count):
        # Start a later episode from a fresh anchor outside the confirmed clock.
        if frames[anchor_start] <= confirmed_through:
            continue
        anchored = subdivision_anchor(frames, downbeats, anchor_start)
        if anchored is None:
            continue
        points, bar_phase, (origin, period) = anchored
        start = SUBDIVISION_ANCHOR_BEATS - 1
        unconfirmed_windows = 0
        # Keep the look-ahead bounded when there are no subdivisions to
        # remove. A newly confirmed window can sustain the same clock.
        while unconfirmed_windows < MAX_UNCONFIRMED_SUBDIVISION_WINDOWS:
            stop = start + SUBDIVISION_WINDOW_BEATS
            grid = subdivision_slots(frames, origin, period, start)
            main = [(slot // 2, grid[slot]) for slot in range(2 * start, 2 * stop + 1, 2) if slot in grid]
            if len(main) < SUBDIVISION_WINDOW_BEATS or 2 * stop not in grid:
                break
            bar_marks = [frame for index, frame in main if index < stop and index % 4 == bar_phase]
            half_bars = [frame for index, frame in main if index < stop and index % 4 == (bar_phase + 2) % 4]
            # A true doubling would place a new four-beat bar halfway through
            # the old bar. Require clear support for the old phase and no
            # positive downbeat peak at either of those new bar starts.
            if (len(bar_marks) != 2 or len(half_bars) != 2
                    or not all(bar_peak(frame) > 0 for frame in bar_marks)
                    or any(bar_peak(frame) > 0 for frame in half_bars)):
                break
            # Two decoded and independently supported downbeats one fast bar
            # apart can establish a new phase even if the old phase persists.
            original_phase = 2 * bar_phase % 4
            shifted_bars = {slot for slot, frame in grid.items()
                            if slot % 4 != original_phase and frame in downbeats
                            and bar_peak(frame) > 0}
            if any(slot < 2 * stop and slot + 4 in shifted_bars for slot in shifted_bars):
                break
            mid = [index for index in range(2 * start + 1, 2 * stop, 2)
                   if index in grid and index - 1 in grid and index + 1 in grid]
            if len(mid) < SUBDIVISION_WINDOW_BEATS // 2:
                mid = [index for index in mid
                       if min(beat_logits[grid[index - 1] // SUBDIVISION_TICK],
                              beat_logits[grid[index + 1] // SUBDIVISION_TICK])
                       > beat_logits[grid[index] // SUBDIVISION_TICK] + 1.]
            if mid:
                rejected.update(grid[index] for index in mid)
                confirmed_through = grid[2 * stop]
                unconfirmed_windows = 0
            else:
                unconfirmed_windows += 1
            # Refresh only from confirmed primary beats. Retain only the
            # recent points used by the fit so a long passage stays bounded.
            points = ([point for point in points if point[0] < start] + main)[-(2 * SUBDIVISION_WINDOW_BEATS + 1):]
            origin, period = fit_subdivision_clock(points)
            if not FASTEST_LOCAL_PERIOD <= period <= (
                    2 * FASTEST_LOCAL_PERIOD - SUBDIVISION_TICK / (SUBDIVISION_ANCHOR_BEATS - 1)):
                break
            start = stop
    return rejected


def remove_fast_subdivisions(beats, downbeats, beat_logits, bar_logits, ranges):
    """Keep the established bar clock when its subdivisions exceed the local tempo range."""
    if not downbeats or len(beats) < SUBDIVISION_ANCHOR_BEATS + SUBDIVISION_WINDOW_BEATS:
        return beats, downbeats

    frames = [round(time * RATE) for time in beats]
    if all(right - left >= FASTEST_LOCAL_PERIOD for left, right in pairwise(frames)):
        return beats, downbeats
    bar_frames = {round(time * RATE) for time in downbeats}
    rejected = set()
    for start, stop in ranges:
        first = bisect_left(frames, start * SUBDIVISION_TICK)
        last = bisect_left(frames, stop * SUBDIVISION_TICK, first)
        rejected.update(fast_subdivisions_in_span(frames[first:last], bar_frames, beat_logits, bar_logits, start, stop))
    if not rejected:
        return beats, downbeats
    return ([time for time, frame in zip(beats, frames, strict=True) if frame not in rejected],
            [time for time in downbeats if round(time * RATE) not in rejected])


def steady_tempo_period(periods, typical, measured):
    """Estimate one period from long, consistent runs of measured beats."""
    # The model places events on a 50 Hz grid. Averaging eight adjacent
    # intervals reduces the effect of that timestamp quantization.
    width = 8
    agreement = max(RATE // FPS, typical * .05)
    windows, block = [], []
    for period in periods:
        if period is None or abs(period - typical) > agreement:
            block.clear()
            continue
        block.append(period)
        if len(block) == width:
            windows.append(statistics.mean(block))
            block.clear()
    # Require a well-supported steady clock before replacing the per-beat
    # median, which remains useful for short or changing-tempo sources.
    if len(windows) < 12 or len(windows) * width < .75 * measured:
        return None
    deciles = statistics.quantiles(windows, n=10, method="inclusive")
    low, high = deciles[0], deciles[-1]
    if high - low > .02 * statistics.median(windows):
        return None
    body = [period for period in windows if low <= period <= high]
    return statistics.mean(body) if body else None


def scaled_pulse_repetition(stereo, low, high):
    # Positive gain preserves the sign of both channels. Several nearby
    # lags can share those signs, especially on one-sided or clipped pulses.
    import numpy as np

    signs = np.sign(stereo[:2 * high]).astype(np.int8)
    pattern = (signs[:, 0] + 1 + 3 * (signs[:, 1] + 1)).tobytes()
    prefix = pattern[:high]
    tolerance = 2 * np.finfo(np.float32).eps
    block_frames = 1 << 16

    def matches_gain(lag, ratio, begin, stop):
        for start in range(begin, stop, block_frames):
            end = min(start + block_frames, stop)
            expected = stereo[start:end].astype(np.float64) * ratio
            if not np.all(np.abs(stereo[start + lag:end + lag] - expected) <= tolerance * np.abs(expected)):
                return False
        return True

    lag = pattern.find(prefix, low)
    while lag >= 0:
        frame, channel = divmod(int(np.abs(stereo[:lag]).argmax()), CHANNELS)
        anchor = float(stereo[frame, channel])
        if anchor != 0:
            ratio = float(stereo[frame + lag, channel]) / anchor
            if ratio > 0 and math.isfinite(ratio) and matches_gain(lag, ratio, 0, high):
                # The bounded prefix spans every candidate cycle. Check the
                # remaining source once, so a late accent still preserves bars.
                return matches_gain(lag, ratio, high, len(stereo) - lag)
        lag = pattern.find(prefix, lag + 1)
    return False


# Eight measured intervals support the short clock only when the stereo PCM
# repeats exactly. Gain fitting still requires the longer observation.
MIN_EXACT_PULSE_BEATS = 9
MIN_SCALED_PULSE_BEATS = 13


def isolated_pulse_train(stereo, low, high):
    """Locate complete isolated hits on one fractional sample clock."""
    import numpy as np

    # Keep both channels of every hit and account for all intervening frames.
    if len(stereo) < low or not stereo[0].any() or not stereo[-1].any() or stereo[low - 1].any():
        return None
    width = low - first_nonzero_frame(stereo[:low][::-1])
    start = 0
    onsets = [start]
    while start + width < len(stereo):
        if np.any(stereo[start + width:start + low]):
            return None
        offset = first_nonzero_frame(stereo[start + low:start + high + 1])
        if offset is None:
            return None
        start += low + offset
        onsets.append(start)
    if start + width != len(stereo) or len(onsets) < MIN_EXACT_PULSE_BEATS:
        return None

    # A trimmed loop can start partway through the original sample clock.
    # Both ends of each span round by up to half a frame. Intersect the
    # period bounds for every pair so all hits share one phase and period.
    frames = np.asarray(onsets)
    for count in range(1, len(frames)):
        spans = frames[count:] - frames[:-count]
        low = max(low, (int(spans.max()) - 1) / count)
        high = min(high, (int(spans.min()) + 1) / count)
        if low >= high:
            return None
    return onsets, [stereo[start:start + width] for start in onsets]


def exact_pulse_repetition(stereo, beat_seconds, *, bounds=None):
    # Identical source audio every beat cannot identify one phase as a bar start.
    if len(beat_seconds) < MIN_EXACT_PULSE_BEATS:
        return False

    import numpy as np

    beats = source_beat_frames(beat_seconds, len(stereo))
    count = len(beats)
    if bounds is not None:
        begin, end = bounds
        first, last = bisect_left(beats, begin), bisect_left(beats, end)
        count = last - first
        if count < MIN_EXACT_PULSE_BEATS:
            return False
        stereo = stereo[begin:end]
        # A margin beat cannot supply evidence for a short clock, but must
        # agree with its lag before we withhold the margin's bar label.
        if count >= MIN_SCALED_PULSE_BEATS:
            beats = beats[first:last]
    periods = [right - left for left, right in zip(beats, beats[1:])]
    period = round(statistics.median(periods))
    tick = RATE // FPS
    if not 7200 <= period <= 144000:
        return False

    if not np.any(stereo[:period]):
        return False

    # Permit detector jitter within two model ticks of the first beat's
    # exact cycle. Intersect the plausible lags across the full beat stream.
    low, high = period - tick, period + tick
    for index, frame in enumerate(beats[1:], 1):
        span = frame - beats[0]
        low = max(low, (span - 2 * tick + index - 1) // index)
        high = min(high, (span + 2 * tick) // index)
        if low > high:
            return False

    train = isolated_pulse_train(stereo, low, high)
    if train is not None:
        _, hits = train
        if all(np.array_equal(hit, hits[0]) for hit in hits[1:]):
            return True

    # Search a prefix at least as long as every candidate lag. The separator
    # is outside the hex alphabet and enforces whole stereo-frame alignment.
    # Adding zero gives signed zeros the same exact PCM representation.
    pcm = stereo[:2 * high] + 0.
    frame_bytes = CHANNELS * pcm.itemsize
    width = 2 * frame_bytes + 1
    encoded = ":" + pcm.tobytes().hex(":", frame_bytes)
    match = encoded.find(encoded[:high * width], low * width)
    if match < 0:
        return count >= MIN_SCALED_PULSE_BEATS and scaled_pulse_repetition(stereo, low, high)
    lag = match // width
    # If any candidate is a true period, its first cycle defines the whole
    # source. A prefix match at least that long then also matches everywhere.
    # Compare the remaining source once to exclude an accent at either edge.
    block_frames = 1 << 16
    return all(np.array_equal(stereo[start:end], stereo[start + lag:end + lag])
               for start in range(high, len(stereo) - lag, block_frames)
               for end in (min(start + block_frames, len(stereo) - lag),))


def competing_pulse_labels(stereo, beats, downbeats, origin):
    """Reject adjacent bar guesses contradicted by a repeated gain accent."""
    import numpy as np

    adjacent = set()
    for a, b in pairwise(beats):
        if a in downbeats and b in downbeats:
            adjacent.update((a, b))
    if not adjacent:
        return set()
    frames = [round(t * RATE) - origin for t in beats]
    period = round(statistics.median(b - a for a, b in pairwise(frames)))
    if not FASTEST_LOCAL_PERIOD <= period <= 3 * RATE:
        return set()
    train = isolated_pulse_train(stereo, period - SUBDIVISION_TICK, period + SUBDIVISION_TICK)
    if train is None:
        return set()
    onsets, hits = train
    if len(onsets) != len(frames) or any(abs(a - b) > 2 * SUBDIVISION_TICK for a, b in zip(onsets, frames)):
        return set()

    # A gain accent must explain the complete waveform on both channels.
    # Require two exact templates, allowing only float rounding between them.
    peaks = [float(np.max(np.abs(hit))) for hit in hits]
    low, high = min(peaks), max(peaks)
    if high < 1.5 * low:
        return set()
    strong = [i for i, peak in enumerate(peaks) if peak == high]
    if len(strong) < 2:
        return set()
    phase, meter = strong[0], strong[1] - strong[0]
    if not 2 <= meter <= 7 or strong != list(range(phase % meter, len(beats), meter)):
        return set()
    supported = {beats[i] for i in strong}
    # A single stray label must not erase a different coherent bar clock.
    # Require conflicts at four repeated accents that the model also marked.
    if not supported <= downbeats or len(supported & adjacent) < 4:
        return set()
    normal, accent = hits[peaks.index(low)], hits[phase]
    expected = normal.astype(np.float64) * (high / low)
    if not np.all(np.abs(accent - expected) <= 2 * np.finfo(np.float32).eps * np.abs(expected)):
        return set()
    if any(not np.array_equal(hit, accent if peak == high else normal) for hit, peak in zip(hits, peaks)):
        return set()
    return downbeats.intersection(beats) - supported


def filter_repeated_pulse_downbeats(stereo, beats, downbeats, gaps, *, signal_bounds=None):
    """Check proposed bar labels against repeated, isolated pulses."""
    if not downbeats or len(beats) < MIN_EXACT_PULSE_BEATS:
        return downbeats
    check_full = len(beats) >= MIN_SCALED_PULSE_BEATS
    if check_full and exact_pulse_repetition(stereo, beats):
        return []
    beat_frames = source_beat_frames(beats, len(stereo))
    proposed = set(downbeats)
    rejected = set()
    signal_first, signal_last = signal_bounds if signal_bounds is not None else (0, len(stereo) - 1)
    start = 0
    for stop, next_start in (*gaps, (len(stereo), len(stereo))):
        first = bisect_left(beat_frames, start)
        last = bisect_left(beat_frames, stop, lo=first)
        origin, limit = max(start, signal_first), min(stop, signal_last + 1)
        # The decoder keeps a margin inside each confirmed break. Ignore
        # it only for the waveform comparison and only when it matches the
        # quiet core. Keep structured pickups and tails as possible accents.
        margin, width = SILENCE_MARGIN_FRAMES, DITHER_CORRELATION_FRAMES
        if start and not has_signal_structure(stereo[start - width:start + margin]):
            origin = max(origin, start + margin)
        if stop < len(stereo) and not has_signal_structure(stereo[stop - margin:stop + width][::-1]):
            limit = min(limit, stop - margin)
        start = next_start
        if last - first < MIN_EXACT_PULSE_BEATS:
            continue
        passage = stereo[origin:limit]
        lead = first_nonzero_frame(passage)
        if lead is None:
            continue
        end = len(passage) - first_nonzero_frame(passage[::-1])
        local = beats[first:last]
        full = check_full and not gaps and lead == 0 and end == len(stereo)
        if not full and exact_pulse_repetition(stereo, local, bounds=(origin + lead, origin + end)):
            rejected.update(local)
        else:
            rejected.update(competing_pulse_labels(passage[lead:end], local, proposed, origin + lead))
    return [time for time in downbeats if time not in rejected]


def short_period_bounds(beat_frames, *, allow_jitter=False):
    # The rounded endpoints of a valid constant clock differ from their
    # underlying separation by at most one model tick. Intersect the period
    # ranges from every pair, with a fixed bound on short-track work.
    if not 9 <= len(beat_frames) <= 96:
        return None
    tick = RATE // FPS
    if any((frame - beat_frames[0]) % tick for frame in beat_frames[1:]):
        return None
    if allow_jitter:
        # A fractional period rounds to at most two adjacent tick counts.
        # Require two complete eight-interval groups before allowing each
        # detected beat up to a tick of phase error instead of half a tick.
        if len(beat_frames) < 17:
            return None
        gaps = [right - left for left, right in pairwise(beat_frames)]
        if max(gaps) - min(gaps) != tick:
            return None
        tick *= 2
    low, high = RATE * 15 // 100, RATE * 3
    for index, start in enumerate(beat_frames[:-1]):
        for count, end in enumerate(beat_frames[index + 1:], 1):
            span = end - start
            low = max(low, (span - tick) / count)
            high = min(high, (span + tick) / count)
            if high < low:
                return None
    period = (low + high) / 2
    return (low, high) if high - low <= .01 * period else None


def steady_passage_bpm(beat_frames, periods, *, has_group_estimate):
    """Fit each audible passage independently, allowing a new phase after a rest."""
    breaks = [index for index, period in enumerate(periods, 1) if period is None]
    estimates, fitted = [], []
    for start, end in pairwise([0, *breaks, len(beat_frames)]):
        if end - start < 2:
            continue  # No measured interval between consecutive gap markers.
        passage = beat_frames[start:end]
        if has_group_estimate:
            # Trimming groups of eight can remove an occasional extra tick.
            # On the rounded clock, every compatible period must give the
            # same displayed BPM before overriding the group estimate.
            steps = periods[start:end - 1]
            short = min(steps)
            tick = RATE // FPS
            if short % tick or any(step not in (short, short + tick) for step in steps):
                return None
            period = quantized_period(passage, steps, short, require_unique_bpm=True)
            if period is not None:
                estimates.append(round(60 * RATE / period, 1))
                continue
            if not breaks:
                return None
        bounds = short_period_bounds(passage)
        jitter = bounds is None
        if jitter:
            bounds = short_period_bounds(passage, allow_jitter=True)
            if bounds is None:
                return None
        elif has_group_estimate:
            # Rounding alone fits more than one displayed tempo. Keep the
            # group estimate instead of breaking the tie with a wider fit.
            return None

        low, high = bounds
        period = (low + high) / 2
        estimates.append(round(60 * RATE / period, 1))
        if breaks and not has_group_estimate:
            # A displaced beat can skew the midpoint of the feasible range.
            # Fit all the beats within each passage, keeping the original
            # error limits and allowing phase to restart after the silence.
            if jitter:
                slope = statistics.linear_regression(range(len(passage)), passage).slope
                period = min(high, max(low, slope))
            fitted.append(round(60 * RATE / period, 1))
    # A single measured flank cannot confirm a tempo across a break.
    if breaks and len(estimates) < 2:
        return None
    if len(set(estimates)) == 1:
        return estimates[0]
    return fitted[0] if len(set(fitted)) == 1 else None


MIN_EDGE_INTERVALS = 12


def quantized_period(beat_frames, periods, short, *, require_unique_bpm=False):
    """Fit a steady clock from two adjacent rounded interval lengths."""
    tick = RATE // FPS
    if len(periods) < MIN_EDGE_INTERVALS or short not in periods or short + tick not in periods:
        return None
    # Limit pairwise work on a long track. Use the full duration in the
    # fit and check phase compatibility on every beat before using it.
    last = len(beat_frames) - 1
    indexes = [i * last // min(last, 95) for i in range(min(last, 95) + 1)]
    low, high = float(short), float(short + tick)
    for position, first in enumerate(indexes[:-1]):
        for end in indexes[position + 1:]:
            span = beat_frames[end] - beat_frames[first]
            low = max(low, (span - tick) / (end - first))
            high = min(high, (span + tick) / (end - first))
        if high < low:
            return None
    # Unselected timestamps can tighten the sampled envelope. Each
    # incompatible trial supplies a pair that excludes it.
    for _ in range(12):
        midpoint = (low + high) / 2
        if high < low or high - low > .01 * midpoint:
            return None
        supported_low = max(low, RATE * 15 // 100)
        supported_high = min(high, RATE * 3)
        candidate = (supported_low + supported_high) / 2 if supported_low <= supported_high else midpoint
        offsets = [frame - beat_frames[0] - index * candidate for index, frame in enumerate(beat_frames)]
        earliest_phase = min(range(len(offsets)), key=offsets.__getitem__)
        latest_phase = max(range(len(offsets)), key=offsets.__getitem__)
        if offsets[latest_phase] - offsets[earliest_phase] <= tick + 1e-6:
            if require_unique_bpm and round(60 * RATE / low, 1) != round(60 * RATE / high, 1):
                # Compatible periods form an interval. If the sample
                # straddles a rounding boundary, check both edges of the
                # displayed tenth against every beat. Use twentieths of
                # a BPM so an exact tie still keeps the group estimate.
                tenths = round(60 * RATE * 10 / candidate)
                for boundary in (2 * tenths - 1, 2 * tenths + 1):
                    phases = [frame * boundary - i * 60 * RATE * 20 for i, frame in enumerate(beat_frames)]
                    if max(phases) - min(phases) <= tick * boundary:
                        return None
            return candidate
        first, end = sorted((earliest_phase, latest_phase))
        span = beat_frames[end] - beat_frames[first]
        low = max(low, (span - tick) / (end - first))
        high = min(high, (span + tick) / (end - first))
    return None


def summarize_beats(seconds, frames, gap_starts=(), *, silent_cores=()):
    beat_frames = source_beat_frames(seconds, frames)
    unmeasured = unmeasured_intervals(beat_frames, silent_cores)
    periods = []
    for index, (first, last) in enumerate(pairwise(beat_frames), 1):
        # An unsupported edge separates audible passages before fitting.
        crosses_gap = gap_starts and bisect_right(gap_starts, first) != bisect_right(gap_starts, last)
        periods.append(None if unmeasured[index] or crosses_gap else last - first)

    fastest, slowest = RATE * 15 // 100, RATE * 3
    tick = RATE // FPS
    fast_short = fastest // tick * tick
    summary_periods = [period if period is not None and fastest <= period <= slowest else None
                       for period in periods]

    def edge_band(period):
        if period in (fast_short, fast_short + tick):
            return fast_short
        if period in (slowest, slowest + tick):
            return slowest
        return None

    position = 0
    # Fit each contiguous run before removing rounded periods. A miss,
    # a measured change outside its band, or a confirmed gap ends the run.
    for band, run in groupby(periods, key=edge_band):
        segment = list(run)
        end = position + len(segment)
        if band is not None:
            start, stop = position, end
            fitted = quantized_period(beat_frames[start:stop + 1], segment, band)
            if fitted is None and band == fast_short and fast_short in segment:
                # A steady 375 BPM passage shares the eight-tick gap with
                # rounded faster clocks. Keep a sustained plateau at either
                # end measured directly and try the remaining clock once.
                leading = segment.index(fast_short)
                trailing = segment[::-1].index(fast_short)
                if leading >= MIN_EDGE_INTERVALS:
                    start += leading
                if trailing >= MIN_EDGE_INTERVALS:
                    stop -= trailing
                if start != position or stop != end:
                    fitted = quantized_period(beat_frames[start:stop + 1], periods[start:stop], band)
            if fitted is not None:
                summary_periods[start:stop] = [fitted if fastest <= fitted <= slowest else None] * (stop - start)
        position = end
    measured = [period for period in summary_periods if period is not None]
    if not measured:
        return None, len(beat_frames)
    steady = steady_tempo_period(summary_periods, statistics.median(measured), len(measured))
    if summary_periods == periods and periods.count(None) == sum(unmeasured):
        # Only confirmed rests may split the fit. Preserve the fallback for
        # unsupported periods and gaps without silence evidence.
        estimate = steady_passage_bpm(beat_frames, periods, has_group_estimate=steady is not None)
        if estimate is not None:
            return estimate, len(beat_frames)
    summary = 60 * RATE / steady if steady is not None else statistics.median(60 * RATE / period for period in measured)
    return round(summary, 1), len(beat_frames)


def unmeasured_intervals(beat_frames, silent_cores):
    """Identify adjacent predicted intervals without source-local tempo support."""
    unmeasured = [False] * len(beat_frames)
    silent_cores = tuple(silent_cores)
    # Split at the same long rests used by the decoder. Shorter local
    # rests can occur between successive beats of a supported slow pulse.
    boundaries = {0, len(beat_frames)}
    for begin, end in silent_cores:
        if end - begin + 2 * SILENCE_MARGIN_FRAMES >= MIN_INTERIOR_SILENCE:
            boundaries.add(bisect_left(beat_frames, end))
    for core, (begin, end) in enumerate(silent_cores):
        first = bisect_left(beat_frames, begin)
        last = bisect_left(beat_frames, end)
        # A beat exactly at OUT has no audible samples before it when
        # its preceding beat is also inside the confirmed silence.
        for index in range(first + 1, bisect_right(beat_frames, end, lo=last)):
            unmeasured[index] = True
        # A nearby break bounds each audible flank. Include a beat at
        # the start of a rest because its preceding interval is still audible.
        left_end = bisect_right(beat_frames, begin, lo=first)
        # A lone audible beat on each side cannot establish a tempo.
        # Additional detections inside the rest supply no clock either.
        if (left_end > 0 and last < len(beat_frames)
                and left_end - 1 in boundaries and last + 1 in boundaries):
            for index in range(left_end, last + 1):
                unmeasured[index] = True
        elif 0 < last < len(beat_frames) and left_end == last and last in boundaries:
            unmeasured[last] = True
        left_start = max(0, left_end - 4)
        if core:
            left_start = bisect_left(beat_frames, silent_cores[core - 1][1], left_start, left_end)
        right_end = min(len(beat_frames), last + 4)
        if core + 1 < len(silent_cores):
            right_end = bisect_right(beat_frames, silent_cores[core + 1][0], last, right_end)
        left = beat_frames[left_start:left_end]
        right = beat_frames[last:right_end]
        if len(left) < 3 or len(right) < 3:
            # One longer flank can establish the clock when all available
            # audible intervals agree within one model tick. With an empty
            # flank, require a detection inside the confirmed silent core.
            if (not left or not right) and (first == last or max(len(left), len(right)) < 3):
                continue
            periods = [b - a for side in (left, right) for a, b in zip(side, side[1:])]
            if not periods:
                continue
            shortest, longest = min(periods), max(periods)
            silence = end - begin
            if max(len(left), len(right)) < 3:
                # A short passage bracketed by confirmed rests cannot lend
                # those rests a clock. Require beats on both sides and an
                # uninterrupted rest of at least two measured periods.
                short_left = core > 0 and begin - silent_cores[core - 1][1] <= silence
                short_right = core + 1 < len(silent_cores) and silent_cores[core + 1][0] - end <= silence
                # Longer intervals are already outside the local tempo range.
                if (first != last or not (short_left or short_right) or
                        beat_frames[last] - beat_frames[first - 1] > 3 * RATE):
                    continue
            elif longest - shortest > RATE // FPS:
                continue
            if not (7200 <= shortest <= longest <= 144000 and silence >= 2 * longest):
                continue
        else:
            periods = [statistics.median(b - a for a, b in zip(side, side[1:]))
                       for side in (left, right)]
            # Require at least two periods of silence at the slower side.
            if not all(7200 <= period <= 144000 for period in periods) or end - begin < 2 * max(periods):
                continue
        # An interval ending exactly at IN does not overlap the silent core.
        for index in range(max(1, bisect_right(beat_frames, begin, first)),
                           min(last + 1, len(beat_frames))):
            unmeasured[index] = True
    return unmeasured


def encode_result(frames, pcm_sha256, bpm, beat_seconds, downbeat_seconds, silent_cores=()):
    # Keep the existing source-time validation, including rejection of a
    # timestamp that rounds to EOF. Never sort, filter, or repair detector output.
    beat_frames = source_beat_frames(beat_seconds, frames)
    downbeat_frames = source_beat_frames(downbeat_seconds, frames)
    if not set(downbeat_seconds).issubset(beat_seconds):
        raise ValueError("downbeat stream is not a subset of beats")
    beat_count = len(beat_frames)
    if (type(pcm_sha256) is not str or len(pcm_sha256) != 64 or
            any(c not in "0123456789abcdef" for c in pcm_sha256) or
            (bpm is not None and (type(bpm) not in (int, float) or not 20 <= bpm <= 400 or
                                 not math.isfinite(bpm) or beat_count < 2 or round(bpm, 1) != bpm))):
        raise ValueError("invalid BPM summary output")
    unmeasured = unmeasured_intervals(beat_frames, silent_cores)
    if bpm is not None and all(unmeasured[1:]):
        raise ValueError("BPM estimate has no measured interval")
    value = {"schema": 3, "recipe": RECIPE, "frames": frames,
             "pcm_sha256": pcm_sha256, "bpm": bpm, "beat_count": beat_count}
    raw = bytearray((json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n").encode("ascii"))
    if len(raw) > MAX_OUTPUT_BYTES:
        raise ValueError("BPM timing output exceeds output limit")
    downbeats = set(downbeat_frames)
    for frame, unsupported in zip(beat_frames, unmeasured, strict=True):
        event = {"frame": frame, "downbeat": frame in downbeats, "unmeasured_before": unsupported}
        raw.extend((json.dumps(event, allow_nan=False, separators=(",", ":")) + "\n").encode("ascii"))
        if len(raw) > MAX_OUTPUT_BYTES:
            raise ValueError("BPM timing output exceeds output limit")
    return bytes(raw)


def identity(value):
    return (value.st_dev, value.st_ino, value.st_mode, value.st_size,
            value.st_mtime_ns, value.st_ctime_ns)


def open_verified(path, expected_bytes, expected_sha256):
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("source and model paths must be absolute")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    stream = os.fdopen(fd, "rb")
    try:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_size != expected_bytes or
                hashlib.file_digest(stream, "sha256").hexdigest() != expected_sha256 or
                identity(before) != identity(os.fstat(stream.fileno())) or
                identity(before) != identity(path.lstat())):
            raise ValueError("pinned local content or identity differs: " + str(path))
        stream.seek(0)
        return stream, before
    except BaseException:
        stream.close()
        raise


def verified_sources(source_dir):
    root = Path(source_dir)
    if not root.is_absolute():
        raise ValueError("source directory must be absolute")
    buffers = {}
    for relative, (size, digest) in SOURCE_PINS.items():
        path = root / relative
        stream, before = open_verified(path, size, digest)
        with stream:
            raw = stream.read(size + 1)
            if (len(raw) != size or hashlib.sha256(raw).hexdigest() != digest or
                    identity(before) != identity(os.fstat(stream.fileno())) or
                    identity(before) != identity(path.lstat())):
                raise ValueError("source changed while retaining verified code")
            buffers[relative] = raw
    return buffers


def load_upstream(source_dir, buffers):
    if any(name == "beat_this" or name.startswith("beat_this.") for name in sys.modules):
        raise ValueError("Beat This was already imported outside the verified source closure")
    for name in ("beat_this", "beat_this.model"):
        package = types.ModuleType(name)
        package.__path__ = []
        package.__package__ = name
        sys.modules[name] = package
        if "." in name:
            setattr(sys.modules["beat_this"], "model", package)
    for relative, raw in buffers.items():
        name = relative[:-3].replace("/", ".")
        module = types.ModuleType(name)
        module.__file__ = str(Path(source_dir) / relative)
        module.__package__ = name.rpartition(".")[0]
        sys.modules[name] = module
        setattr(sys.modules[module.__package__], name.rpartition(".")[2], module)
        exec(compile(raw, module.__file__, "exec"), module.__dict__)
    return sys.modules["beat_this.inference"]


def run(source_dir, model_path, frames, stream):
    # All heavy imports and model work belong to this one bounded child only.
    from importlib import metadata

    buffers = verified_sources(source_dir)
    if not Path(model_path).is_absolute():
        raise ValueError("model path must be absolute")
    for name, version in DEPENDENCIES.items():
        if metadata.version(name) != version:
            raise ValueError("pinned dependency version differs: " + name)
    pcm = read_pcm(stream, frames)
    pcm_sha256 = hashlib.sha256(pcm).hexdigest()
    # Reflection padding needs more than half an FFT of resampled audio.
    # The nearest-frame cutoff is half an FFT plus half a model frame. It
    # falls between two source-frame counts at these pinned sample rates.
    if 2 * frames * MODEL_RATE < (MODEL_FFT_SIZE + 1) * RATE:
        return encode_result(frames, pcm_sha256, None, [], [])
    import numpy as np

    stereo = np.frombuffer(pcm, dtype="<f4").reshape(frames, CHANNELS)
    first = first_nonzero_frame(stereo)
    if first is None:
        return encode_result(frames, pcm_sha256, None, [], [])
    last = frames - 1 - first_nonzero_frame(stereo[::-1])

    import soxr
    import torch

    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    if torch.__version__ != "2.11.0+cpu" or torch.version.cuda is not None:
        raise ValueError("pinned CPU runtime required")

    def forbidden(*_args, **_kwargs):
        raise ValueError("network checkpoint loading is forbidden")

    torch.hub.load_state_dict_from_url = forbidden
    upstream = load_upstream(source_dir, buffers)

    def safe_checkpoint(path, device="cpu"):
        if str(path) != str(model_path) or str(device) != "cpu":
            raise ValueError("unexpected checkpoint/device")
        weights, before = open_verified(model_path, MODEL_BYTES, MODEL_SHA256)
        with weights:
            value = torch.load(weights, map_location="cpu", weights_only=True)
            if (identity(before) != identity(os.fstat(weights.fileno())) or
                    identity(before) != identity(Path(model_path).lstat())):
                raise ValueError("checkpoint changed during safe loading")
        if (not isinstance(value, dict) or not isinstance(value.get("hyper_parameters"), dict) or
                not isinstance(value.get("state_dict"), dict) or not value["state_dict"] or
                any(not isinstance(t, torch.Tensor) or t.device.type != "cpu" or
                    not torch.isfinite(t).all().item() for t in value["state_dict"].values())):
            raise ValueError("invalid safe checkpoint structure/tensors")
        return value

    upstream.load_checkpoint = safe_checkpoint
    frontend = upstream.Audio2Frames(str(model_path), device="cpu", float16=False)
    if frontend.model.training or next(frontend.model.parameters()).dtype != torch.float32:
        raise ValueError("model must be CPU float32 evaluation mode")
    linear, lengths = [], []
    for channel in range(CHANNELS):
        signal = soxr.resample(stereo[:, channel], in_rate=RATE, out_rate=MODEL_RATE)
        lengths.append(len(signal))
        linear.append(frontend.spect.spect_class(torch.tensor(signal, dtype=torch.float32, device="cpu")))
    if linear[0].shape != linear[1].shape:
        raise ValueError("channel spectrogram geometry differs")
    spect = torch.log1p(frontend.spect.log_multiplier * ((linear[0] + linear[1]) * 0.5)).T
    if spect.ndim != 2 or spect.shape[1] != 128 or not torch.isfinite(spect).all().item():
        raise ValueError("invalid finite linear-mel channel-mean spectrogram")
    mask = source_mask(frames, lengths, len(spect))
    beat, downbeat = frontend.spect2frames(spect)
    if any(x.ndim != 1 or len(x) != len(mask) or x.dtype != torch.float32 or
           x.device.type != "cpu" or not torch.isfinite(x).all().item() for x in (beat, downbeat)):
        raise ValueError("invalid finite source-aligned model logits")
    postprocessor = upstream.Postprocessor(type="minimal", fps=FPS)
    gaps = interior_silence_cores(stereo, first, last)
    gap_starts = tuple(begin for begin, _ in gaps)
    span = stereo[first:last + 1]
    signal_first = first + dither_edge_length(span)
    signal_last = last - dither_edge_length(span[::-1])
    seconds, down_seconds = decode_source_events(postprocessor, beat, downbeat, mask,
                                                signal_first, signal_last, gaps)
    down_seconds = filter_repeated_pulse_downbeats(stereo, seconds, down_seconds, gaps,
                                                   signal_bounds=(signal_first, signal_last))
    seconds, down_seconds = remove_fast_subdivisions(
        seconds, down_seconds, beat, downbeat,
        supported_logit_ranges(mask, signal_first, signal_last, gaps))
    local_silence = interior_silence_cores(stereo, first, last, MIN_LOCAL_SILENCE)
    bpm, _beat_count = summarize_beats(seconds, frames, gap_starts, silent_cores=local_silence)
    return encode_result(frames, pcm_sha256, bpm, seconds, down_seconds, local_silence)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--frames", required=True, type=int)
    args = parser.parse_args()
    validate_frames(args.frames)
    # Libraries cannot add protocol lines to the bounded JSON response.
    from contextlib import redirect_stdout
    with redirect_stdout(sys.stderr):
        result = run(args.source_dir, args.model, args.frames, sys.stdin.buffer)
    sys.stdout.buffer.write(result)
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("BPM analysis failed: " + str(error)[:1024], file=sys.stderr)
        raise SystemExit(1)
