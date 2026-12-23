#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Unqualified local original-source chroma/key candidates; owned offline worker.

Krumhansl profile constants below are attributed to the Music Technology Group,
Universitat Pompeu Fabra, Essentia key.cpp (AGPL-3.0-or-later).
Copyright (C) 2006-2021 Music Technology Group - Universitat Pompeu Fabra:
https://github.com/MTG/essentia/blob/master/src/algorithms/tonal/key.cpp
The documented cognitive profiles are a baseline, not calibrated confidence:
https://essentia.upf.edu/reference/std_Key.html
No Essentia code or runtime dependency is bundled. NumPy1.26+ basic FFT APIs are
used; the existing timing environment's2.5.4 and CI's1.26 use the same recipe.
"""
import argparse
import hashlib
import json
import math
import sys

RATE, CHANNELS, MAX_FRAMES = 48000, 2, 33554432
WINDOW, FFT, HOP = 192000, 32768, 16384
MAX_OUTPUT = 128*1024
RECIPE = "local-chroma-krumhansl-v8"
# C-relative semitone order. These are raw profile weights, not probabilities.
MAJOR = (6.35,2.23,3.48,2.33,4.38,4.09,2.52,5.19,2.39,3.66,2.29,2.88)
MINOR = (6.33,2.68,3.52,5.38,2.60,3.53,2.54,4.75,3.98,2.69,3.34,3.17)


def validate_frames(frames):
    if type(frames) is not int or not 1<=frames<=MAX_FRAMES:
        raise ValueError("Invalid prepared frame count")
    return frames


def read_exact(stream,count):
    raw=bytearray()
    while len(raw)<count:
        block=stream.read(count-len(raw))
        if not block:raise ValueError("Truncated prepared PCM")
        raw.extend(block)
    return raw


def peak_band(frequencies, low):
    # Peak detection and interpolation need a neighbor on either side.
    # Only the interior bins may contribute peaks or chroma.
    first = frequencies.searchsorted(low)
    stop = frequencies.searchsorted(3520, side="right")
    return slice(first - 1, stop + 1)


def periodic_pitch(power, frequencies, *, anchor_pitch=None):
    """Recognize one harmonic series without treating its overtones as notes."""
    import numpy as np

    peaks = np.flatnonzero((power[1:-1] > power[:-2]) & (power[1:-1] >= power[2:])) + 1
    if len(peaks) < 3:
        return None
    strengths = power[peaks]
    total = strengths.sum()
    significant = strengths >= .03 * total
    if significant.sum() < 3:
        return None
    left, middle, right = np.log(np.maximum(
        power[np.column_stack((peaks-1, peaks, peaks+1))], 1e-300)).T
    curvature = left - 2 * middle + right
    offset = np.divide(.5 * (left - right), curvature,
                       out=np.zeros_like(curvature), where=curvature < 0)
    centers = frequencies[peaks] + (frequencies[1] - frequencies[0]) * offset
    lowest = centers[np.flatnonzero(significant)[0]]
    tolerance = np.maximum(.6, centers * .0035)
    # A bass fundamental may sit below the chroma band, leaving its
    # second or third partial as the lowest significant peak in the band.
    for order in (1, 2, 3):
        fundamental = lowest / order
        if fundamental < 25 or (order == 3 and fundamental >= 55):
            continue
        harmonic = np.rint(centers / fundamental)
        explained = (harmonic >= 1) & (np.abs(centers - harmonic * fundamental) <= tolerance)
        if (explained & significant).sum() < 3:
            continue
        tonic = round(69 + 12 * math.log2(fundamental / 440)) % 12
        covered = strengths[explained].sum()
        if covered >= .97 * total:
            return tonic
        # An already established pitch can tolerate diffuse energy, provided
        # it still explains every significant peak and most peak power.
        if tonic == anchor_pitch and covered >= .5 * total and explained[significant].all():
            return tonic
    return None


def single_pitch_evidence(blocks, frequencies):
    pitches = {tonic for _, tonic, _ in blocks}
    if len(pitches) == 1:
        return None not in pitches
    if len(pitches) != 2 or None not in pitches:
        return False

    unresolved = [(start, spectrum) for start, tonic, spectrum in blocks if tonic is None]
    first, last = unresolved[0][0], unresolved[-1][0]
    # A short transient can disturb several overlapping FFT windows. Require
    # a shared source range and a clean, non-overlapping anchor on each side.
    if last - first >= FFT or first - blocks[0][0] < FFT or blocks[-1][0] - last < FFT:
        return False
    anchor = blocks[0][1]
    return all(periodic_pitch(spectrum, frequencies, anchor_pitch=anchor) == anchor
               for _, spectrum in unresolved)


def harmonic_peaks(samples):
    """Resolve the prepared interval's spectral peaks."""
    import numpy as np

    length = len(samples)
    # Use the complete available interval, including a final partial window.
    # Close voices may resolve across it when they overlap in the shorter
    # chroma transforms. Include bass fundamentals below the 55 Hz floor.
    signal = samples.astype(np.float64)
    signal -= signal.mean(axis=0)
    bins = np.fft.rfftfreq(length, 1 / RATE)
    band = peak_band(bins, 25)
    power = (np.abs(np.fft.rfft(signal * np.hanning(length)[:, None], axis=0)) ** 2).sum(axis=1)[band]
    peaks = np.flatnonzero((power[1:-1] > power[:-2]) & (power[1:-1] >= power[2:])) + 1
    if not len(peaks):
        return np.empty(0), np.empty(0)
    weight = power[peaks]
    left, middle, right = np.log(np.maximum(power[peaks[:, None] + [-1, 0, 1]], 1e-300)).T
    curvature = left - 2 * middle + right
    offset = np.divide(.5 * (left - right), curvature,
                       out=np.zeros_like(curvature), where=curvature < 0)
    center = bins[band][peaks] + RATE / length * offset
    return center, weight


def detuned_unison(center, weight):
    """Distinguish a split oscillator peak from separate notes."""
    import numpy as np

    prominent = weight >= .0025 * weight.sum()
    if not prominent.any():
        return False
    first = center[prominent][0]
    order = np.maximum(1, np.rint(center / first)).astype(int)
    midi = np.rint(69 + 12 * np.log2(first / 440))
    nominal = 440 * np.exp2((midi - 69) / 12)
    # Require two distinct tunings within a single note. Each must recur
    # across at least three of the first five observed harmonic orders.
    recurring = []
    for pitch in sorted((center / order)[prominent & (order <= 4)]):
        if abs(1200 * np.log2(pitch / nominal)) > 36:
            continue
        expected = order * pitch
        coincident = np.abs(center - expected) <= np.maximum(.23, expected * .00115)
        if len(set(order[prominent & coincident & (order <= 5)])) < 3:
            continue
        if all(abs(1200 * np.log2(pitch / other)) >= 4 for other in recurring):
            recurring.append(pitch)
    if len(recurring) < 2:
        return False
    expected = order[:, None] * np.array(recurring)
    supported = (np.abs(center[:, None] - expected) <= np.maximum(.32, expected * .00175)).any(axis=1)
    return bool(weight[supported].sum() >= .98 * weight.sum())


def harmonic_dyad(center, weight):
    """Recognize two sustained notes when their overtones explain the spectrum."""
    import numpy as np

    total = weight.sum()
    prominent = weight >= .0075 * total
    if prominent.sum() < 3:
        return None
    first = center[prominent][0]
    intervals = (12 * np.log2(center / first)) % 12

    def series(frequency):
        expected = np.maximum(1, np.rint(center / frequency)) * frequency
        return np.abs(center - expected) <= np.maximum(.35, expected * .00175)

    root = series(first)
    possible_dyad = None
    for index in np.flatnonzero(prominent & ~root):
        pitch = intervals[index]
        if min(pitch, 12 - pitch) <= .26:
            continue
        other = series(center[index])
        covered = root | other
        if not covered[prominent].all() or weight[covered].sum() < .98 * total:
            continue
        if abs(pitch - 7) <= .26 or abs(pitch - 5) <= .26:
            return "root-and-fifth-evidence"
        if (np.count_nonzero(root & ~other & prominent) >= 2
                and np.count_nonzero(other & ~root & prominent) >= 2):
            possible_dyad = "two-pitch-evidence"
    return possible_dyad


def window_result(raw,first,end):
    import numpy as np
    samples=np.frombuffer(raw,dtype='<f4').reshape(-1,CHANNELS)
    if not np.isfinite(samples).all():raise ValueError("Nonfinite prepared PCM")
    result=dict(first_frame=first,end_frame=end,status="Unknown",reason="short",
                chroma=[0.]*12,candidates=[],confidence="Unknown")
    if len(samples)<FFT:return result
    if not np.any(np.ptp(samples,axis=0)):
        result['reason']='silence';return result
    # Constant padding can have a different DC offset on each channel.
    # Only consider a nonzero edge as a baseline if it repeats. Preserve
    # quiet changes on either channel and rests between the first and last.
    for edge, neighbor in ((0, 1), (-1, -2)):
        baseline = samples[edge]
        if baseline.any() and not np.array_equal(baseline, samples[neighbor]):
            continue
        signal = (samples[:, 0] != baseline[0]) | (samples[:, 1] != baseline[1])
        span = len(signal) - signal.argmax() - signal[::-1].argmax()
        if span < FFT:
            result['reason'] = 'short-active-span'
            return result
        if np.array_equal(samples[0], samples[-1]):
            break
    hann=np.hanning(FFT)
    frequencies=np.fft.rfftfreq(FFT,1/RATE)
    selected=peak_band(frequencies, 55)
    band_frequencies=frequencies[selected]
    pitch=np.rint(69+12*np.log2(band_frequencies[1:-1]/440)).astype(np.int64)%12
    starts=list(range(0,len(samples)-FFT+1,HOP))
    if starts[-1]!=len(samples)-FFT:starts.append(len(samples)-FFT)
    evidence=[]
    for start in starts:
        block=samples[start:start+FFT].astype(np.float64)
        block-=block.mean(axis=0)
        left=np.abs(np.fft.rfft(block[:,0]*hann))**2
        right=np.abs(np.fft.rfft(block[:,1]*hann))**2
        power=(left[selected]+right[selected])*.5
        values=np.bincount(pitch,weights=power[1:-1],minlength=12)
        total=float(values.sum())
        if total>0:
            tonic=periodic_pitch(power,band_frequencies)
            evidence.append((values/total,total,start,tonic,power if tonic is None else None))
    chroma=np.zeros(12,dtype=np.float64)
    active=[]
    if evidence:
        # Exclude near-silent regions before combining normalized chroma.
        floor=max(block[1] for block in evidence)*1e-6
        # The end-aligned transform can advance as little as one frame.
        # Count only that fraction of a hop, keeping the first transform whole.
        last_weight = (starts[-1] - starts[-2]) / HOP if len(starts) > 1 else 1.
        for contribution,power,start,tonic,spectrum in evidence:
            if power>=floor:
                chroma += contribution * (last_weight if start == starts[-1] else 1.)
                active.append((start,tonic,spectrum))
    total=float(chroma.sum())
    if not math.isfinite(total) or total<=0:
        result['reason']='silence';return result
    chroma/=total;result['chroma']=[float(x) for x in chroma]
    # Frozen conservative recipe admission; neither this nor profile margins
    # are an empirically calibrated confidence or real-music acceptance gate.
    flatness=float(np.exp(np.log(np.maximum(chroma,1e-300)).mean())/chroma.mean())
    if flatness>=.9:
        result['reason']='non-tonal';return result
    centered=chroma-chroma.mean();norm=float(np.linalg.norm(centered))
    if norm<=0:
        result['reason']='non-tonal';return result
    candidates=[]
    for mode,profile in (('Major',MAJOR),('Minor',MINOR)):
        profile=np.asarray(profile,dtype=np.float64)
        profile-=profile.mean();profile/=np.linalg.norm(profile)
        for tonic in range(12):
            score=float(np.dot(centered,np.roll(profile,tonic))/norm)
            candidates.append(dict(tonic=tonic,mode=mode,correlation=max(-1.,min(1.,score))))
    candidates.sort(key=lambda x:(-x['correlation'],x['tonic'],x['mode']))
    result['candidates']=candidates[:2]
    if int(np.count_nonzero(chroma>=chroma.max()*.1))<3:
        result.update(status='Ambiguous',reason='insufficient-key-context')
    elif candidates[0]['correlation']>=.6 and candidates[0]['correlation']-candidates[1]['correlation']>=.1:
        if single_pitch_evidence(active, band_frequencies):
            result.update(status='Ambiguous', reason='single-pitch-evidence')
        else:
            centers, weights = harmonic_peaks(samples)
            if detuned_unison(centers, weights):
                result.update(status='Ambiguous', reason='single-pitch-evidence')
            elif reason := harmonic_dyad(centers, weights):
                result.update(status='Ambiguous', reason=reason)
            else:
                result.update(status='Estimated', reason='profile-match')
    else:result.update(status='Ambiguous',reason='competing-keys')
    return result


def analyze(stream,frames):
    frames=validate_frames(frames);digest=hashlib.sha256();windows=[]
    for first in range(0,frames,WINDOW):
        end=min(first+WINDOW,frames);raw=read_exact(stream,(end-first)*8);digest.update(raw)
        windows.append(window_result(raw,first,end))
    if stream.read(1):raise ValueError("Extra prepared PCM bytes")
    header=dict(schema=1,recipe=RECIPE,frames=frames,sample_rate=RATE,channels=CHANNELS,
                pcm_sha256=digest.hexdigest(),window_frames=WINDOW,window_count=len(windows))
    terminal=dict(schema=1,complete=True,window_count=len(windows))
    raw=(''.join(json.dumps(row,allow_nan=False,separators=(',',':'))+'\n'
                 for row in [header]+windows+[terminal])).encode()
    if len(raw)>MAX_OUTPUT:raise ValueError("Harmony output exceeds128KiB")
    return raw


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--frames',type=int,required=True)
    args=parser.parse_args();sys.stdout.buffer.write(analyze(sys.stdin.buffer,args.frames))


if __name__=='__main__':
    try:main()
    except Exception as error:
        print(type(error).__name__+': '+str(error)[:1024],file=sys.stderr);raise SystemExit(1)
