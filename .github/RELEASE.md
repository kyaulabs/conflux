<p align="center"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/{{REPOSITORY}}/{{TAG}}/brand/assets/logos/conflux-horizontal-dark.png"><img src="https://raw.githubusercontent.com/{{REPOSITORY}}/{{TAG}}/brand/assets/logos/conflux-horizontal-light.png" width="400" alt="CONFLUX"></picture></p>

## ✨ Highlights

**CONFLUX {{VERSION}} {{CHANNEL}}** brings manual two-deck mixing to Linux.
Load two local tracks, cue the next one in headphones, mix it into the master
and record the result as a stereo WAV.

## 🚀 Features and fixes

- Set up to eight hot cues per stereo deck. Use the platter, waveform or manual
  loops to find and repeat a phrase.
- Change tempo by up to ±6% and enable Master Tempo to preserve pitch.
- Shape each deck with three-band EQ and blend them with the crossfader.
- Route master and cue separately through PipeWire. Load a replacement track
  on one deck while the other keeps playing and recording.

## ⚠️ Compatibility and limitations

**Experimental** features include automatic musical analysis, suggested cues,
stem separation and live recovery. Check suggested positions by ear. Live stems
can buffer on startup or after a seek. For predictable playback, use prepared
stereo tracks.

[M2](https://github.com/{{REPOSITORY}}/blob/{{TAG}}/docs/M2.md) and
[M3](https://github.com/{{REPOSITORY}}/blob/{{TAG}}/docs/M3.md) remain open.
Sustained stem latency, cue continuity under load, touch and accessibility
still need qualification. AI-directed mixing is planned for a later milestone.

## 📦 Downloads

[Source ZIP](https://github.com/{{REPOSITORY}}/archive/refs/tags/{{TAG}}.zip) ·
[Source tarball](https://github.com/{{REPOSITORY}}/archive/refs/tags/{{TAG}}.tar.gz)

This is a source distribution. Build it with system libraries. Installers,
model weights, music, recordings and private caches are excluded.

## 🛠️ Get started

Use Linux with a running PipeWire session. The window targets Wayland.
Arch Linux users can install the build dependencies with the following command.

```sh
sudo pacman -S --needed base-devel git cmake ninja pkgconf pipewire libsndfile \
  libsamplerate rubberband taglib qt6-base qt6-declarative qt6-svg
```

Check the [tagged build instructions](https://github.com/{{REPOSITORY}}/blob/{{TAG}}/README.md#build-and-run)
for minimum versions. To build from a downloaded archive, start at the CMake
command inside the extracted folder. To clone the tag, start at the first line.

```sh
git clone --branch {{TAG}} --depth 1 https://github.com/{{REPOSITORY}}.git conflux
cd conflux
cmake -S . -B build/release -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_TESTING=OFF -DCMAKE_INSTALL_PREFIX="$HOME/.local"
cmake --build build/release --parallel 2
build/release/conflux
```

Close the player before installing the executable and desktop entry for your user.

```sh
cmake --install build/release
"$HOME/.local/bin/conflux"
```

In **LIBRARY**, browse for a track and choose **LOAD A**. Repeat with a
different track on **LOAD B**. Check your master and cue outputs at low volume
before starting a recording.

## ✅ Verification

{{VERIFICATION}}

## 📜 Changelog

[Full changelog](https://github.com/{{REPOSITORY}}/blob/{{TAG}}/CHANGELOG.md) · {{COMPARE}}

<details>
<summary>Changes in {{TAG}}</summary>

{{CHANGES}}

</details>
