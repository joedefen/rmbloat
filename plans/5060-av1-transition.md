# RTX 5060 + AV1 Transition Plan

Goal: run Whisper transcription on the RTX 5060 with minimal downtime, keep rmbloat converting throughout, and add AV1 output last.

## Verified current state

- GPU: RTX 3060 Ti (Ampere, compute 8.6), driver 550.163.01.
- CPU/iGPU: Intel i3-13100, UHD 730 (Gen12). `vainfo` shows HEVC 8/10-bit encode (`hevc_vaapi`); no AV1 encode.
- Host ffmpeg includes `libsvtav1`, `libaom-av1`, `librav1e`, `h264_nvenc`, `hevc_nvenc`, `av1_nvenc` (compiled).
- `av1_nvenc` fails today with `No capable devices found` (Ampere has no AV1 encoder).
- HEVC throughput (synthetic 1080p): UHD 730 ~4.49x, 3060 Ti ~7.42x, libx265 medium ~0.92x.

## Blackwell blockers

| Area | Current | 5060 needs |
| --- | --- | --- |
| NVIDIA driver | 550.163.01 | >= 570 |
| Whisper CUDA base | CUDA 12.4.1 | CUDA >= 12.8 |
| Whisper CUDA arch | 86;89 | add 120 (sm_120) |
| rmbloat encoding | VA-API only | NVENC backend (new code) |

## Decision: one dual-vendor container (2026-11-29)

- Verified against `joedefen/ffmpeg-vaapi-docker:latest` (ffmpeg 8.0.1-3ubuntu2, 843 MB): `h264_nvenc`, `hevc_nvenc`, `av1_nvenc`, `libsvtav1`, `librav1e` and `libaom-av1` are already compiled in; the `*_vaapi` encoders are unchanged.
- With the NVIDIA Container Toolkit and `--gpus all`, that same image initializes NVENC on the RTX 5060 (SM 12.0, NVENC 13.1): `hevc_nvenc` 8/10-bit and `av1_nvenc` both encode; no Dockerfile or package change is needed.
- Decision: keep one multipurpose image that supplies VA-API, NVENC and software AV1; `FfmpegChooser` still decides the backend, and the separate host-ffmpeg NVENC path is dropped.
- Consequence for rmbloat: the NVENC branch must emit `-pix_fmt` (`yuv420p` for 8-bit, `p010le` for 10-bit), the NVENC counterpart of VA-API's `format=nv12,hwupload`; without it the encoder fails to open.
- Phase 3 impact: both `av1_nvenc` (hardware) and `libsvtav1`/`librav1e`/`libaom-av1` (software) are available inside the container, so the host ffmpeg is no longer needed for either.
- Follow-up tracked in [ffmpeg-vaapi-docker](../../ffmpeg-vaapi-docker/tmp/NVENC-PLAN.md): the image's tests and docs are updated to cover NVIDIA while the image contents stay the same.

## Phase 0 - Prep now (no downtime)

Whisper ([my-whisper-cpp-12](../../my-whisper-cpp-12/Dockerfile)):
- Dockerfile: base `nvidia/cuda:12.8.x-devel-ubuntu22.04` and `12.8.x-runtime-ubuntu22.04`; set `-DCMAKE_CUDA_ARCHITECTURES="86;89;120"`.
- Confirm whisper.cpp v1.9.5 / ggml v0.26.0 builds for sm_120; bump the pin if not.
- Build candidate: `PUSH=0 GIT_TAG=0 IMAGE=joedefen/whisper-cuda-12-candidate ./build.sh` (`IMAGE` takes a repository name; `build.sh` appends the version tag).
- Run `./test.sh` on the 3060 Ti; both CPU and CUDA0 paths must pass.
- Install driver >= 570 first: the CUDA 12.8 image prints `forward compatibility was attempted on non supported HW` and falls back to CPU on 550. Driver 570 still drives the 3060 Ti, so this update can happen before the swap.
- Verified 2026-11-29: the candidate builds `sm_86`, `sm_89`, and `sm_120a` cubins; the CUDA0 test fails on the current 550 driver as above, and the silent CPU fallback now raises an alert from `whisper-to-srt`.
- Verified 2026-11-29: `trixie-backports` holds only 550.163.01, so add the NVIDIA CUDA repository for `debian13` and install `cuda-drivers` (590 or later) before the smoke test.
- Verified 2026-11-29: driver 620.70.10 (NVIDIA repo, open kernel module) and `IMAGE=joedefen/whisper-cuda-12-candidate ./test.sh` pass both paths on the 3060 Ti with `using CUDA0 backend`.
- If nouveau binds the GPU after the driver install, check `/etc/modprobe.d/nvidia.conf`: a leftover `.dpkg-new` means the initramfs has no nouveau blacklist; reinstall `nvidia-kernel-support` with `--force-confnew`, then run `update-initramfs -u -k all`.

rmbloat:
- Run a baseline HEVC batch on the iGPU; `rmbloat --chooser-tests` should confirm `system_accel`.
- Branch-only prep (kept off by default): NVENC backend in [FfmpegChooser.py](../rmbloat/FfmpegChooser.py) (detect `/dev/nvidia*` and `nvidia-smi`, probe `hevc_nvenc`, emit `-rc vbr -cq -preset pN -tune hq -pix_fmt yuv420p`, or `-pix_fmt p010le` for 10-bit); add `--codec` plumbing that still defaults to `hevc`.
- Confirm `libsvtav1` produces an AV1 sample (software fallback); confirmed inside `ffmpeg-vaapi-docker` on 2026-11-29.

## Phase 1 - Swap + driver (the only downtime)

- Finish or cleanly abort the in-flight rmbloat job; temp/private work dirs are cleaned on the next run.
- Power down; swap 3060 Ti to 5060; confirm driver >= 570 (or install it now); reboot.
- Verify `nvidia-smi` reports `compute_cap 12.0` and `docker run --rm --gpus all nvidia/cuda:12.8.1-base-ubuntu22.04 nvidia-smi` works.
- Resume rmbloat on the iGPU immediately.
- Rollback: keep the 3060 Ti and the last-good driver package; the Whisper CPU backend still runs.

## Phase 2 - Whisper on 5060; optional NVENC-HEVC

- Run `IMAGE=joedefen/whisper-cuda-12-candidate ./test.sh`; expect `using CUDA0 backend`; compare to the ~90 s baseline.
- Verified 2026-11-29: RTX 5060, compute 12.0, driver 620.70.10; both smoke paths pass with `using CUDA0 backend`.
- Same-file comparison (Dexter S02E05, 3234 s, level 2 base.en): the 3060 Ti job on 2026-11-27 took 67 s from the embedded-SRT write (14:12:35.36) to REFERENCE2 (14:13:42.37); the same `video2srt` command on the 5060 took 53 s (48x vs 61x real time, 21% faster).
- Steady state with medium.en on a 527 s episode: 27.6 s at `--threads 1` (19x) and 23.0 s at 8 threads (23x); the GPU stays near 58% and 70 W, so the CPU sampling loop limits the run, not the card.
- Publish before the next `subshop` run: the old `:latest` has no `sm_120` kernels and falls back to CPU, now with an alert.
- Publish with `./build.sh` once green.
- rmbloat: driver >= 570 enables `hevc_nvenc`; enable the NVENC backend as opt-in, sample with `rmbloat -s`, then choose the default (iGPU efficiency vs NVENC speed).

## Phase 3 - AV1 in rmbloat (last, no downtime)

- Add `--codec av1`: software `libsvtav1`, hardware `av1_nvenc`; both ship in `ffmpeg-vaapi-docker`, with `librav1e`/`libaom-av1` also available.
- AV1 scales differ: CRF 0-63 (not 0-51), SVT numeric preset, NVENC `-cq`/`-preset pN`; add a `-cq` case to `finalize_standard_name`.
- Default to 10-bit for AV1; change the `x265` filename tag to `av1`; extend `is_allowed_codec` so AV1 sources are not AV1-to-AV1.
- Sample, then batch: `rmbloat -s --codec av1 <dir>`, then a full run.
- Keep HEVC as the default for older-client compatibility.

## Conversion driver per phase

| Phase | Whisper | rmbloat | Downtime |
| --- | --- | --- | --- |
| 0 Prep | build candidate, test on 3060 Ti | HEVC on iGPU; NVENC/`--codec` on a branch | none |
| 1 Swap+driver | - | pause, reboot, resume HEVC on iGPU | reboot window |
| 2 Validate | 5060 CUDA0 green, publish | HEVC continues; optional NVENC-HEVC opt-in | none |
| 3 AV1 | stable | add `--codec av1`; drive AV1 batches | none |

## Notes

- Encoding runs through `ffmpeg-vaapi-docker` for both VA-API and NVENC (see the decision above), so rmbloat no longer needs the host ffmpeg for NVENC or AV1.
- AV1 direct-play needs modern clients; older TVs/clients may force server transcodes, so HEVC stays the safe default.
