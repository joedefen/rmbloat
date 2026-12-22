# RTX 5060 + AV1 in rmbloat (re-baselined 2026-12-22)

Goal: add the NVENC backend and `--codec av1` to rmbloat on the RTX 5060; HEVC on the iGPU remains the default.

## Verified baseline

- GPU: RTX 5060, compute 12.0, driver 620.70.10; `nvidia-smi` confirms it on this host.
- Whisper: `joedefen/whisper-cuda-12:latest` is v1.9.6 with `sm_120` kernels; CUDA0 tests pass on the 5060.
- Encoder image: `joedefen/ffmpeg-vaapi-docker:latest` (ffmpeg 8.0.1) carries `hevc_vaapi`, `hevc_nvenc`, `av1_nvenc`, `libsvtav1`, `librav1e`, and `libaom-av1`.
- Probe encodes in that image confirmed: `av1_nvenc` through `--gpus all`, and `libsvtav1` at 10-bit (`yuv420p10le`).
- One container covers VA-API, NVENC, and software AV1; the host ffmpeg is no longer needed for any of them.
- Removed from scope: GPU swap, driver upgrade, Whisper CUDA 12.8 build and publish, VA-API HEVC baseline.

## Code baseline (before section A)

- `FfmpegChooser` supports VA-API and `libx265`/`libx264` only; there is no NVENC branch, no `/dev/nvidia*` or `nvidia-smi` detection, and no `--gpus all`; container acceleration exposes `/dev/dri` only.
- There is no `--codec` option or Ini key; the codec is fixed at `hevc` in `make_namespace`.
- Quality is 0-51 everywhere: argparse `-q` bound, `_get_target_quality` clamp, and the VA-API QP table.
- Filenames are hardcoded `x265-cmf`; `finalize_standard_name` recognizes `-qp` and `-crf` only.
- `is_allowed_codec` and `-a/--allowed-codecs` cover only `hevc` and `h264`.
- `should_use_10bit` ignores its codec argument, so AV1 would inherit the source bit depth.

## Design

- Backends: `vaapi` (iGPU), `nvenc` (NVIDIA), `sw` (software). The chooser picks the backend; the operator picks the codec.
- `--codec {hevc,av1}`, default `hevc` for older-client compatibility.
- Encoder map: HEVC = `hevc_vaapi` / `hevc_nvenc` / `libx265`; AV1 = `av1_nvenc` / `libsvtav1` (no VA-API AV1; the iGPU has none).
- Quality is one `-q` value: HEVC stays on 0-51 (VA-API QP table applies), AV1 clamps to 0-63 and adds an offset of 10 so the same `-q` lands at the same bitrate.
- Presets map per backend: software name for `libx265`, SVT number for `libsvtav1`, VA-API name mapping for the iGPU, and `pN` for NVENC.
- AV1 defaults to 10-bit (`yuv420p10le` software, `p010le` NVENC) even from an 8-bit source; HEVC keeps the source-bit-depth rule.
- NVENC emits `-rc vbr -cq <q> -preset pN -tune hq -pix_fmt <fmt>`; `-cq` replaces `-qp` for NVENC and `-crf` for software.
- Container run exposes `--gpus all` for NVENC and `--device=/dev/dri:/dev/dri` for VA-API; detection probes an actual encode with the same flags a real run uses.
- Naming: the codec tag is `x265` for HEVC and `av1` for AV1; the `-cq` tag is `.cqNN.` beside `.qpNN.`/`.crfNN.`; the `.cmf<quality>` placeholder swap is unchanged.
- AV1 sources are treated as allowed while the target codec is `av1`, so they are skipped rather than re-encoded.

## Quality calibration (2026-12-22)

- 30 s 1080p sample (`Recap.S01E02`): HEVC VA-API QP30 was 2360 kbps; `av1_nvenc` gave 5941 (CQ28), 3434 (CQ34), 2338 (CQ38), 1604 (CQ42); `libsvtav1` gave 4736 (CRF28), 2632 (CRF36), 1657 (CRF42).
- Decision: AV1 adds 10 to `-q` before clamping (so `-q 28` maps to CQ/CRF 38 and matches HEVC QP30 size); the first AV1 batch ran without this and came out about 3x larger than the old x265 files.

## Work plan

### A. Chooser backends

- [x] Detect NVIDIA in `FfmpegChooser` via `/dev/nvidia*` plus `nvidia-smi`, and record `nvenc` availability.
- [x] Probe `hevc_nvenc` and `av1_nvenc` with the container flags a real run uses, and fail the probe rather than fall back silently.
- [x] Add `--gpus all` to container args only when the NVENC backend is selected; VA-API runs keep `/dev/dri` only, and `Sandbox` documents both.
- [x] Build NVENC commands: `-c:v hevc_nvenc|av1_nvenc -rc vbr -cq <q> -preset pN -tune hq -pix_fmt yuv420p|p010le` (10-bit adds the AV1/HEVC 10-bit profile).
- [x] Add `libsvtav1` to the software path with `-crf` and an SVT numeric preset; `librav1e`/`libaom-av1` stay unused.
- [x] Make `_get_target_quality` codec-aware (clamp 0-51 / 0-63; QP table for VA-API only) and avoid it clobbering AV1 values.
- [x] Make `_map_preset` codec- and encoder-aware (SVT number for software AV1, `pN` for NVENC).
- [x] Extend `--chooser-tests` to show VA-API, NVENC, and software AV1 status with a sample command for each.

Verified 2026-12-22: chooser detects `av1_nvenc` and `hevc_nvenc` on the 5060, probes fail loudly on a non-NVENC encoder, and an 8-bit source encodes to 10-bit AV1 through `av1_nvenc` (host and container) and `libsvtav1`, while the HEVC VA-API command is unchanged.

### B. Operator surface

- [x] Add `--codec {hevc,av1}` to argparse and `IniManager`, default `hevc`, saved by `-S`, and shown in the startup summary.
- [x] Make `-q/--quality` bounds and help follow the selected codec (0-51 HEVC, 0-63 AV1).
- [x] Extend `is_allowed_codec` so an `av1` source is allowed when the target is `av1`.
- [x] Extend `-a/--allowed-codecs` choices and `should_use_10bit` (AV1 always 10-bit).

Verified 2026-12-22: `--codec` and `-a av1` parse and persist in `config.ini`, `-q 60` is rejected for HEVC and accepted for AV1, an AV1 source is allowed only with an AV1 target (or `-a all`), and AV1 forces 10-bit from an 8-bit source; README and the FAQ now describe the option.

### C. Naming and bookkeeping

- [x] Pass the target codec into `ConvertUtils.standard_name` and emit `av1` instead of `x265`.
- [x] Teach `finalize_standard_name` the `-cq` flag (`.cqNN.`) and keep the `.cmf<quality>` placeholder replacement for all three flags.
- [x] Check the probe cache and list view show `av1` sources as allowed/skipped as intended.

Verified 2026-12-22: an AV1-target name comes out `Show.Name.s01e01.1080p.av1.cmf28.recode.mkv`, a finished NVENC job rewrites `.cmf28.` to `.cq32.`, and `ffprobe` reports `codec_name=av1`, which `is_allowed_codec` allows only for an AV1 target so the row shows no `^` and is skipped.

### D. Checks when done

- [ ] Self-tests in `VideoParser.py`/`ConvertUtils.py`/`FfmpegChooser.py` pass and `rmbloat --version` shows the bumped release.
- [ ] `rmbloat --chooser-tests` reports VA-API and NVENC available, with what is printed matching `vainfo`/`nvidia-smi`.
- [ ] `rmbloat -s --codec av1 -p system_accel <dir>` produces an `av1` file that probes as 10-bit and is named with the `av1` tag; `ffprobe` shows `av1` and the encoder matches `av1_nvenc`.
- [ ] Software AV1 sample on a machine or strategy without NVENC uses `libsvtav1` and also probes as `av1` 10-bit.
- [ ] A second pass skips the AV1 file (no AV1-to-AV1), and the default HEVC run emits the same command as before this change.
- [ ] Both an 8-bit and a 10-bit source yield 10-bit AV1; `-q 60` is accepted with `--codec av1` and rejected with `--codec hevc`.
- [ ] Batch sample on a real folder after the AV1 +10 offset: shrink clears `min_shrink_pct`, the quality tag reflects `-cq`/`-crf`/`-qp`, and backup/trash settings behave as before.
- [ ] Release notes rows written for the new `--codec` flag, the `-a` choices change, and the `av1` filename tag.

## Notes

- HEVC stays the default; AV1 direct play depends on client support.
- Encoding runs through `ffmpeg-vaapi-docker` for every backend, so rmbloat keeps one runtime path.
