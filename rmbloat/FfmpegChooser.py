#!/usr/bin/env python3
"""FfmpegChooser - Intelligent FFmpeg runtime selection with hardware acceleration support """

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import Sandbox

# Lines of ffmpeg's `-progress` stream,
# which say nothing about why a run failed and would otherwise be quoted as the reason.
_PROGRESS_KEYS = ('frame=', 'fps=', 'bitrate=', 'total_size=', 'out_time=',
                  'out_time_ms=', 'out_time_us=', 'dup_frames=',
                  'drop_frames=', 'speed=', 'progress=')


def _failure_reason(stderr: bytes, limit: int = 240) -> str:
    """Return the most useful line of a captured ffmpeg stderr.

    The tail of stderr is the least informative part of
    it: it ends with `-progress` key=value updates,
    and when the output cannot be opened it ends with the muxer's
    metadata dump (copied `_STATISTICS_*` tags and the like).
    Quoting the *start* of that tail therefore reported
    metadata while the reason sat unread further along
    -- which is how a failed run once printed "Failed:
    17151" instead of "No such file or directory".

    Prefer the last line that names an error,
    then fall back to the last line that is not progress output.
    """
    text = stderr.decode('utf-8', errors='replace')
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return '(no stderr output)'
    for line in reversed(lines):
        if 'error' in line.lower() and not line.startswith(_PROGRESS_KEYS):
            return line[:limit]
    for line in reversed(lines):
        if not line.startswith(_PROGRESS_KEYS):
            return line[:limit]
    return '(stderr held only progress output)'


class FfmpegChooser:
    """Detects and configures the best available FFmpeg runtime.

    Priority order:
    1. System ffmpeg with working hardware acceleration
    2. System ffmpeg without hardware acceleration (if system ffmpeg exists)
    3. Docker/Podman with hardware acceleration (only if system ffmpeg doesn't exist)
    4. Docker/Podman without hardware acceleration (last resort)
    """

    # Strategy options in order of preference (after 'auto')
    STRATEGIES = ['auto', 'system_accel', 'system_cpu', 'docker_accel', 'docker_cpu']

    # Timeouts (seconds)
    DOCKER_INFO_TIMEOUT = 5
    ACCEL_TEST_TIMEOUT = 30
    VAAPI_TEST_TIMEOUT = 10
    IMAGE_PULL_TIMEOUT = 300
    IMAGE_INSPECT_TIMEOUT = 5

    # Safe subtitle codecs that can be stored in MKV containers
    SAFE_SUBTITLE_CODECS = {'subrip', 'srt', 'ass', 'ssa', 'mov_text', 'webvtt', 'text'}

    # Encoders for each backend, keyed by the operator-facing codec name
    VAAPI_ENCODERS = {'hevc': 'hevc_vaapi', 'h264': 'h264_vaapi', 'vp9': 'vp9_vaapi'}
    NVENC_ENCODERS = {'hevc': 'hevc_nvenc', 'av1': 'av1_nvenc'}
    SOFTWARE_ENCODERS = {'hevc': 'libx265', 'h264': 'libx264', 'av1': 'libsvtav1'}

    # Highest quality value each codec accepts: AV1 uses CRF 0-63
    QUALITY_MAX = {'hevc': 51, 'h264': 51, 'vp9': 51, 'av1': 63}

    # AV1 quantizers are not on the HEVC scale.  In two 1080p rate-quality
    # samples (XPSNR/SSIM against the source), matching HEVC VA-API QP30 at
    # `-q 28` took av1_nvenc CQ44 (about 25% smaller) and libsvtav1 CRF48
    # (about 35% smaller), so the offsets differ by backend.
    AV1_QUALITY_OFFSETS = {'vaapi': 16, 'nvenc': 16, 'sw': 20}

    # Preset vocabularies: NVENC uses p1-p7 and SVT-AV1 uses 0-13
    NVENC_PRESETS = {
        'ultrafast': 'p1', 'superfast': 'p1', 'veryfast': 'p2', 'faster': 'p3',
        'fast': 'p4', 'medium': 'p5', 'slow': 'p6', 'slower': 'p7',
        'veryslow': 'p7', 'placebo': 'p7',
    }
    SVT_PRESETS = {
        'ultrafast': 12, 'superfast': 11, 'veryfast': 10, 'faster': 9,
        'fast': 8, 'medium': 6, 'slow': 4, 'slower': 2, 'veryslow': 0,
        'placebo': 0,
    }

    def __init__(self, force_pull: bool = False, image: str = "joedefen/ffmpeg-vaapi-docker:latest",
                 prefer_strategy: str = 'auto', quiet: bool = False,
                 sandbox: str = 'auto') -> None:
        """Initialize and detect the best FFmpeg configuration.

        Args:
         *  force_pull: Pull the Docker image even if it already exists.  This
                is the only path that performs a network pull; normal startup
                uses a locally available image and never pulls implicitly.
         *  image: Docker image to use (default: joedefen/ffmpeg-vaapi-docker:latest).
                Tags are resolved to an immutable content digest before use.
         *  prefer_strategy: Strategy preference - 'auto', 'docker_accel', 'docker_cpu',
                           'system_cpu', or 'system_accel' (default: 'auto')
         *  quiet: Suppress detection output (default: False)
        """
        self.image = image
        self.image_ref = None  # Resolved immutable digest/ID for container runs
        self.runtime = None  # 'docker', 'podman', or None
        self.has_docker_acceleration = False
        self.has_system_acceleration = False
        self.use_docker = False
        self.use_acceleration = False
        self.system_ffmpeg_path = None
        self.render_device = None
        self.nvenc_codecs = set()  # Codecs whose NVENC encoder passed its probe
        self.vaapi_supports_10bit = False  # Will be detected during init
        self.prefer_strategy = prefer_strategy
        self.quiet = quiet
        self.sandbox_preference = (sandbox if sandbox in Sandbox.SANDBOX_CHOICES
                                   else 'auto')
        self.sandbox_mode = 'none'
        self.strategy = None  # Will be set to the chosen strategy

        if not quiet:
            print("Detecting FFmpeg configuration...")

        self._detect_system_ffmpeg()

        self._detect_runtime()

        if self.runtime:
            self._ensure_image(force_pull)
            self._test_docker_acceleration()

        self._decide_strategy()
        self.sandbox_mode = self._resolve_sandbox_mode()

        self._print_summary()

    def _run_command(self, cmd: list[str], timeout: int = 5,
                     text_output: bool = False) -> subprocess.CompletedProcess | None:
        """Run a command with consistent error handling.

        Args:
         *  cmd: Command and arguments as a list
         *  timeout: Timeout in seconds
         *  text_output: If True, decode stdout/stderr as text

        Returns: CompletedProcess object or None if timeout/error occurred
        """
        try:
            return subprocess.run(  # noqa: UP022
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                text=text_output,
                check=False
            )
        except subprocess.TimeoutExpired:
            return None
        except OSError as exc:
            if not self.quiet:
                command = cmd[0] if cmd else 'command'
                print(f"  ✗ Could not run {command}: {exc}")
            return None

    def _resolve_sandbox_mode(self) -> str:
        """Return the isolation actually available for the chosen strategy.

        Container runs are isolated by the runtime flags.
        Local runs use bubblewrap when it is present and functional;
        an explicit request for an unavailable strategy
        degrades to `none` with a visible warning.
        """
        if self.use_docker:
            if self.sandbox_preference in ('bwrap', 'systemd', 'none'):
                print(f"WARNING: --sandbox {self.sandbox_preference} does not apply "
                      f"to the container runtime; using container isolation")
            return 'container'

        preference = self.sandbox_preference
        if preference == 'container':
            print("WARNING: no container runtime available; "
                  "falling back to local sandbox detection")
            preference = 'auto'

        mode = Sandbox.detect_local_sandbox(preference)
        if preference in ('bwrap', 'systemd') and mode == 'none':
            print(f"WARNING: requested sandbox '{preference}' is not available; "
                  "media decoders will run with full user privileges")
        return mode

    def describe_sandbox(self) -> str:
        """Return a one-line description for the startup summary."""
        if self.sandbox_mode == 'container':
            runtime = self.runtime or 'container'
            return f"{runtime} (network/caps/PIDs/read-only hardening)"
        if self.sandbox_mode == 'bwrap':
            return "bubblewrap (no network, read-only root, private /tmp)"
        if self.sandbox_mode == 'systemd':
            return "systemd-run (private network, strict filesystem)"
        return "none (decoders run with full user privileges)"

    def child_env(self, tmpdir: str | None = None) -> dict | None:
        """Return the environment for a child process.

        The docker/podman CLI needs the caller's environment (registry auth, DOCKER_HOST,
        runtime dir), while a local ffmpeg must not inherit `FFREPORT` or `LD_PRELOAD`.
        Return `None` for the container path so `subprocess` inherits normally.
        """
        if self.use_docker:
            return None
        return Sandbox.local_env(tmpdir=tmpdir)

    def _container_hardening(self, use_acceleration: bool = False) -> list[str]:
        """Return the shared isolation flags placed after `run --rm`."""
        return Sandbox.harden_container_args(use_acceleration=use_acceleration)

    def _detect_system_ffmpeg(self) -> None:
        """Detect if system ffmpeg exists and test hardware acceleration."""
        self.system_ffmpeg_path = shutil.which('ffmpeg')

        if not self.system_ffmpeg_path:
            if not self.quiet:
                print("  ✗ System ffmpeg not found")
            return

        if not self.quiet:
            print(f"  ✓ System ffmpeg found: {self.system_ffmpeg_path}")

        self.has_system_acceleration = self._test_system_acceleration()
        if not self.quiet:
            if self.has_system_acceleration:
                print("  ✓ System ffmpeg has working hardware acceleration")
            else:
                print("  ✗ System ffmpeg hardware acceleration not available")

        if self.has_system_acceleration and self.render_device:
            self.vaapi_supports_10bit = self._detect_vaapi_10bit_support()

    def _test_system_acceleration(self) -> bool:
        """Test if system ffmpeg can encode with VA-API or NVENC."""
        vaapi_ok = self._test_system_vaapi()
        self.nvenc_codecs = self._probe_nvenc(container=False)
        return vaapi_ok or bool(self.nvenc_codecs)

    def _test_system_vaapi(self) -> bool:
        """Test if system ffmpeg can use VA-API."""
        if not Path("/dev/dri").exists():
            return False

        render_device = self._find_render_device()
        if not render_device:
            return False

        test_cmd = [
            'ffmpeg',
            '-y',
            '-init_hw_device', f'vaapi=va:{render_device}',
            '-filter_hw_device', 'va',
            '-f', 'lavfi', '-i', 'nullsrc=s=128x128:d=1',
            '-vf', 'format=nv12,hwupload',
            '-c:v', 'hevc_vaapi',
            '-frames:v', '1',
            '-f', 'null', '-'
        ]

        result = self._run_command(test_cmd, timeout=self.VAAPI_TEST_TIMEOUT)
        if result and result.returncode == 0:
            self.render_device = render_device
            return True

        return False

    def _has_nvidia_gpu(self) -> bool:
        """Return whether an NVIDIA GPU node and `nvidia-smi` respond."""
        if not shutil.which('nvidia-smi'):
            return False
        if not any(Path('/dev').glob('nvidia[0-9]*')):
            return False
        result = self._run_command(['nvidia-smi', '-L'],
                                   timeout=self.DOCKER_INFO_TIMEOUT)
        return bool(result and result.returncode == 0)

    @staticmethod
    def _nvidia_container_args() -> list[str]:
        """Return the container flags that expose the NVIDIA GPU to NVENC."""
        return [
            '--gpus', 'all',
            '-e', 'NVIDIA_DRIVER_CAPABILITIES=compute,video,utility',
        ]

    @staticmethod
    def _nvenc_test_args(codec: str, encoder: str) -> list[str]:
        """Return a one-frame NVENC test encode for `encoder`.

        AV1 probes 10-bit (`p010le`) because that is its default output;
        only the codec itself is emitted, so the framerate defaults are fine.
        """
        pix_fmt = 'p010le' if codec == 'av1' else 'yuv420p'
        return [
            '-y',
            '-f', 'lavfi', '-i', 'nullsrc=s=320x240:d=1',
            '-c:v', encoder,
            '-pix_fmt', pix_fmt,
            '-frames:v', '1',
            '-f', 'null', '-',
        ]

    def _probe_nvenc(self, container: bool = False) -> set[str]:
        """Return the codecs whose NVENC encoder completes a test encode.

        Args:
         *  container: When True, run the probes through the container runtime
                with the same `--gpus` flag a real NVENC encode uses. When
                False, test the host ffmpeg.

        Returns: Set of codec names that encoded a frame.
        """
        if not self._has_nvidia_gpu():
            if not self.quiet:
                print("  ✗ NVIDIA GPU not available - NVENC unavailable")
            return set()
        if container and not self.runtime:
            return set()

        codecs = set()
        for codec, encoder in self.NVENC_ENCODERS.items():
            args = self._nvenc_test_args(codec, encoder)
            if container:
                test_cmd = [
                    self.runtime, 'run', '--rm',
                    *self._container_hardening(use_acceleration=True),
                    *self._nvidia_container_args(),
                    *self._docker_user_and_group_args(self.render_device),
                    '--entrypoint', 'ffmpeg',
                    self._image_for_run(),
                    *args,
                ]
            else:
                test_cmd = ['ffmpeg', *args]
            result = self._run_command(test_cmd, timeout=self.ACCEL_TEST_TIMEOUT)
            if result and result.returncode == 0:
                codecs.add(codec)
            elif not self.quiet:
                reason = _failure_reason(result.stderr) if result else 'timed out'
                print(f"  ✗ NVENC {encoder} probe failed: {reason}")
        if codecs and not self.quiet:
            print(f"  ✓ NVENC available for: {', '.join(sorted(codecs))}")
        return codecs

    def _vaapi_10bit_test_args(self, render_device: str) -> list[str]:
        """Return the ffmpeg arguments for a short 10-bit VAAPI test encode."""
        return [
            '-y',
            '-init_hw_device', f'vaapi=va:{render_device}',
            '-filter_hw_device', 'va',
            '-f', 'lavfi', '-i', 'nullsrc=s=128x128:d=1',
            '-vf', 'format=p010le,hwupload',
            '-c:v', 'hevc_vaapi',
            '-profile:v', 'main10',
            '-frames:v', '1',
            '-f', 'null', '-'
        ]

    def _detect_vaapi_10bit_support(self, container: bool = False) -> bool:
        """Detect if VAAPI supports 10-bit HEVC encoding.

        Args:
         *  container: When True, run the fallback encode through the
                configured container runtime using the same user/group/device
                arguments as a real encode. When False, test the host ffmpeg.

        Returns: True if VAAPI supports main10 profile
        """
        if not self.render_device:
            return False

        # vainfo is only used on the host.  The container image may not ship the tool,
        # and its view of the device is exactly what
        # the fallback encode below already verifies.
        if not container and shutil.which('vainfo'):
            result = self._run_command(
                ['vainfo', '--display', 'drm', '--device', self.render_device],
                timeout=self.DOCKER_INFO_TIMEOUT,
                text_output=True
            )
            if result and result.returncode == 0:
                output = result.stdout
                # Example lines: VAProfileHEVCMain10 : VAEntrypointVLD
                # VAProfileHEVCMain10 : VAEntrypointEncSlice
                if 'VAProfileHEVCMain10' in output and 'VAEntrypointEncSlice' in output:
                    if not self.quiet:
                        print("  ✓ VAAPI supports 10-bit HEVC encoding")
                    return True

        # This is slower but works if vainfo isn't available
        args = self._vaapi_10bit_test_args(self.render_device)

        if container:
            if not self.runtime:
                return False
            test_cmd = [
                self.runtime, 'run', '--rm',
                *self._container_hardening(use_acceleration=True),
                '--device=/dev/dri:/dev/dri',
                *self._docker_user_and_group_args(self.render_device),
                '--entrypoint', 'ffmpeg',
                self._image_for_run(),
                *args,
            ]
        else:
            test_cmd = ['ffmpeg', *args]

        result = self._run_command(test_cmd, timeout=self.VAAPI_TEST_TIMEOUT, text_output=True)
        if result:
            if result.returncode == 0:
                if not self.quiet:
                    print("  ✓ VAAPI supports 10-bit HEVC encoding (verified by test)")
                return True
            # Check if error is specifically about profile
            if 'No usable encoding profile found' in result.stderr or 'profile' in result.stderr.lower():
                if not self.quiet:
                    print("  ⚠ VAAPI does not support 10-bit HEVC encoding (will use 8-bit)")

        return False

    def _detect_runtime(self) -> None:
        """Detect if docker or podman is available."""
        if shutil.which('docker'):
            result = self._run_command(['docker', 'info'], timeout=self.DOCKER_INFO_TIMEOUT)
            if result and result.returncode == 0:
                self.runtime = 'docker'
                if not self.quiet:
                    print("  ✓ Docker detected and running")
                return

        if shutil.which('podman'):
            result = self._run_command(['podman', 'info'], timeout=self.DOCKER_INFO_TIMEOUT)
            if result and result.returncode == 0:
                self.runtime = 'podman'
                if not self.quiet:
                    print("  ✓ Podman detected and running")
                return

        if not self.quiet:
            print("  ✗ Neither Docker nor Podman found")
        self.runtime = None

    def _ensure_image(self, force_pull: bool) -> None:
        """Ensure the image exists locally and resolve an immutable reference.

        Normal startup never pulls: pulling is a network/supply-chain side effect,
        so it only happens when the caller explicitly requests it (`force_pull`,
        e.g. `--chooser-tests`).  Once the image is present,
        its content digest (or image ID as a fallback) is recorded
        in `self.image_ref` and used for every probe/encode,
        so a mutable tag cannot change underneath a run.
        """
        if not self.runtime:
            return

        check_cmd = [self.runtime, 'image', 'inspect', self.image]
        result = self._run_command(check_cmd, timeout=self.IMAGE_INSPECT_TIMEOUT)
        image_exists = result is not None and result.returncode == 0

        if not image_exists and not force_pull:
            if not self.quiet:
                print(f"  ✗ Image {self.image} is not available locally.")
                print(f"    Pull it explicitly with: {self.runtime} pull {self.image}")
            self.runtime = None
            return

        if force_pull or not image_exists:
            if not self.quiet:
                if force_pull:
                    print(f"  → Force pulling {self.image}...")
                else:
                    print(f"  → Pulling {self.image}...")

            pull_cmd = [self.runtime, 'pull', self.image]
            result = self._run_command(pull_cmd, timeout=self.IMAGE_PULL_TIMEOUT)
            if result and result.returncode == 0:
                if not self.quiet:
                    print(f"  ✓ Image {self.image} ready")
            else:
                if not self.quiet:
                    print(f"  ✗ Failed to pull image {self.image}")
                self.runtime = None
                return
        elif not self.quiet:
            print(f"  ✓ Image {self.image} already available locally")

        self.image_ref = self._resolve_pinned_image()

    def _resolve_pinned_image(self) -> str:
        """Return an immutable image reference for container runs.

        Prefers the registry content digest (`repo@sha256:...`)
        and falls back to the local image ID,
        which is also content-addressed.  If neither can be read,
        the original tag is returned with a warning
        rather than silently pretending it is pinned.
        """
        if not self.runtime:
            return self.image

        digest_cmd = [
            self.runtime, 'image', 'inspect', '--format',
            '{{index .RepoDigests 0}}', self.image,
        ]
        result = self._run_command(
            digest_cmd, timeout=self.IMAGE_INSPECT_TIMEOUT, text_output=True)
        if result and result.returncode == 0 and result.stdout:
            digest_ref = result.stdout.strip()
            if '@sha256:' in digest_ref:
                return digest_ref

        id_cmd = [
            self.runtime, 'image', 'inspect', '--format',
            '{{.Id}}', self.image,
        ]
        result = self._run_command(
            id_cmd, timeout=self.IMAGE_INSPECT_TIMEOUT, text_output=True)
        if result and result.returncode == 0 and result.stdout:
            image_id = result.stdout.strip()
            if image_id.startswith('sha256:'):
                return image_id

        if not self.quiet:
            print(f"  ⚠ Could not resolve an immutable reference for {self.image}")
        return self.image

    def _image_for_run(self) -> str:
        """Return the pinned container image reference for a run/probe."""
        return getattr(self, 'image_ref', None) or self.image

    def _find_render_device(self) -> str | None:
        """Find the first available render device."""
        dri_path = Path("/dev/dri")
        if not dri_path.exists():
            return None

        for device in sorted(dri_path.glob("renderD*")):
            return str(device)

        return None

    def _docker_gpu_groups(self, render_device: str | None = None) -> list[str]:
        """Return numeric group ids that grant access to /dev/dri.

        `docker run` executes the container process as `uid:gid`
        and does not inherit the caller's supplementary groups.
        The render (and often video) group must therefore
        be re-added explicitly with `--group-add`;
        otherwise a probe that ran as root can pass while a real encode
        running as the invoking user fails with permission errors.
        """
        gids = set()

        try:
            import grp
        except ImportError:  # pragma: no cover - non-Unix platforms
            grp = None

        if grp is not None:
            for name in ('render', 'video'):
                try:
                    gids.add(grp.getgrnam(name).gr_gid)
                except KeyError:
                    pass

        # The group that owns the actual render node is authoritative
        # even if the conventional names above are missing or remapped.
        # NVIDIA nodes are added the same way for NVENC runs.
        for node in filter(None, (render_device, '/dev/nvidiactl', '/dev/nvidia0')):
            try:
                gids.add(os.stat(node).st_gid)
            except OSError:
                pass

        return [str(gid) for gid in sorted(gids)]

    def _docker_user_and_group_args(self, render_device: str | None = None) -> list[str]:
        """Build the container identity arguments shared by probes and encodes.

        Keeping a single helper ensures the acceleration/10-bit probes run with
        exactly the same user and supplementary GPU groups as real encodes,
        so a successful probe implies a working encode.
        """
        args = ['--user', f'{os.getuid()}:{os.getgid()}']
        for gid in self._docker_gpu_groups(render_device):
            args.extend(['--group-add', gid])
        return args

    def _docker_accel_will_be_used(self) -> bool:
        """Predict whether strategy selection will end on `docker_accel`.

        Used to avoid paying for the extra container 10-bit probe
        when a system strategy (or CPU-only Docker) will win instead.
        """
        if not self.has_docker_acceleration:
            return False

        if self.prefer_strategy == 'docker_accel':
            return True
        if self.prefer_strategy == 'system_accel' and self.has_system_acceleration:
            return False
        if self.prefer_strategy == 'system_cpu' and self.system_ffmpeg_path:
            return False
        if self.prefer_strategy == 'docker_cpu':
            return False

        # 'auto', or an unavailable preference that falls back to auto: the system
        # ffmpeg is preferred whenever it exists (with or without acceleration),
        # so docker_accel only wins when there is no system ffmpeg at all.
        return not self.system_ffmpeg_path

    def _test_docker_acceleration(self) -> None:
        """Test if Docker/Podman can encode with VA-API or NVENC."""
        if not self.runtime:
            return

        vaapi_ok = self._test_docker_vaapi()

        # NVENC is probed in the container when the container may be the
        # runtime: always when no host ffmpeg exists, and when the operator
        # asked for `docker_accel` explicitly.
        container_nvenc = set()
        if not self.system_ffmpeg_path or self.prefer_strategy == 'docker_accel':
            self.nvenc_codecs = self._probe_nvenc(container=True)
            container_nvenc = self.nvenc_codecs

        if not (vaapi_ok or container_nvenc):
            return

        self.has_docker_acceleration = True
        if not self.quiet:
            backends = []
            if vaapi_ok:
                backends.append(f"VA-API via {self.render_device}")
            if container_nvenc:
                backends.append(
                    f"NVENC ({', '.join(sorted(container_nvenc))})")
            print(f"  ✓ Hardware acceleration working in {self.runtime}: "
                  f"{', '.join(backends)}")

        # Detect 10-bit support with the same container identity a real
        # encode will use.  Skip the extra probe when the system path
        # already established it and docker will not be chosen.
        if vaapi_ok and self._docker_accel_will_be_used():
            self.vaapi_supports_10bit = self._detect_vaapi_10bit_support(
                container=True)

    def _test_docker_vaapi(self) -> bool:
        """Test if Docker/Podman can encode with VA-API."""
        if not Path("/dev/dri").exists():
            if not self.quiet:
                print("  ✗ /dev/dri not found - VA-API unavailable")
            return False

        render_device = self._find_render_device()
        if not render_device:
            if not self.quiet:
                print("  ✗ No render device found in /dev/dri")
            return False

        if not self.quiet:
            print(f"  → Testing VA-API with {render_device}...")

        # The probe runs with the same user and supplementary GPU groups
        # as real encodes, so a passing probe predicts a working encode.
        test_cmd = [
            self.runtime, 'run', '--rm',
            *self._container_hardening(use_acceleration=True),
            '--device=/dev/dri:/dev/dri',
            *self._docker_user_and_group_args(render_device),
            '--entrypoint', 'ffmpeg',
            self._image_for_run(),
            '-y',
            '-init_hw_device', f'vaapi=va:{render_device}',
            '-filter_hw_device', 'va',
            '-f', 'lavfi', '-i', 'nullsrc=s=128x128:d=1',
            '-vf', 'format=nv12,hwupload',
            '-c:v', 'hevc_vaapi',
            '-frames:v', '1',
            '-f', 'null', '-'
        ]

        result = self._run_command(test_cmd, timeout=self.ACCEL_TEST_TIMEOUT)
        if result:
            if result.returncode == 0:
                self.render_device = render_device
                return True
            if not self.quiet:
                print(f"  ✗ VA-API test failed in {self.runtime}")
        elif not self.quiet:
            print("  ✗ VA-API test timed out")
        return False

    def _decide_strategy(self) -> None:
        """Decide which FFmpeg to use based on available options and preference."""

        # If user specified a preference, try to honor it
        if self.prefer_strategy != 'auto':
            if self._try_strategy(self.prefer_strategy):
                return

            # If preferred strategy not available,
            # fall through to auto Always warn about this, even in quiet mode
            print(f"WARNING: Preferred strategy '{self.prefer_strategy}' not available, falling back to auto selection")

        # Auto priority (based on real-world performance
        # and availability) If system ffmpeg exists,
        # prefer it (with or without acceleration)
        if self.system_ffmpeg_path:
            # Priority 1: System with acceleration (fastest - no container overhead)
            if self._try_strategy('system_accel'):
                return

            # Priority 2: System without acceleration (system ffmpeg exists, use it)
            if self._try_strategy('system_cpu'):
                return

        # Only fall back to Docker if system ffmpeg doesn't exist Priority
        # 3: Docker with acceleration (system ffmpeg not available)
        if self._try_strategy('docker_accel'):
            return

        # Priority 4: Docker without acceleration (last resort)
        if self._try_strategy('docker_cpu'):
            return

        raise RuntimeError(
            "No usable FFmpeg found. Please install either:\n"
            "  - Docker/Podman with ffmpeg-vaapi-docker image, or\n"
            "  - System ffmpeg package"
        )

    def _try_strategy(self, strategy: str) -> bool:
        """Try to enable a specific strategy.

        Returns True if successful, False if not available.
        """
        if strategy == 'docker_accel':
            if self.runtime and self.has_docker_acceleration:
                self.use_docker = True
                self.use_acceleration = True
                self.strategy = 'docker_accel'
                return True

        elif strategy == 'docker_cpu':
            if self.runtime:
                self.use_docker = True
                self.use_acceleration = False
                self.strategy = 'docker_cpu'
                return True

        elif strategy == 'system_cpu':
            if self.system_ffmpeg_path:
                self.use_docker = False
                self.use_acceleration = False
                self.strategy = 'system_cpu'
                return True

        elif strategy == 'system_accel':
            if self.has_system_acceleration:
                self.use_docker = False
                self.use_acceleration = True
                self.strategy = 'system_accel'
                return True

        return False

    def _print_summary(self) -> None:
        """Print a summary of the chosen configuration."""
        # Quiet mode: show minimal or no output,
        # but never hide the fact that decoders are running without any isolation.
        if self.quiet:
            if self.prefer_strategy != 'auto':
                print(f"Strategy: {self.strategy} (selected and validated)")
            if self.sandbox_mode == 'none':
                print("WARNING: sandbox: none - media decoders run with full "
                      "user privileges", file=sys.stderr)
            return

        print("\n" + "="*60)
        print("FFmpeg Configuration Summary")
        print("="*60)

        if self.use_docker:
            print(f"Runtime:      {self.runtime.capitalize()} ({self.image})")
        else:
            print(f"Runtime:      System FFmpeg ({self.system_ffmpeg_path})")

        if self.use_acceleration:
            backends = []
            if self.render_device:
                backends.append(f"VA-API via {self.render_device}")
            if self.nvenc_codecs:
                backends.append(
                    f"NVENC ({', '.join(sorted(self.nvenc_codecs))})")
            print(f"Acceleration: Enabled ({', '.join(backends)})")
        else:
            print("Acceleration: Disabled (CPU encoding)")

        print(f"Strategy:     {self.strategy}")
        print(f"Sandbox:      {self.describe_sandbox()}")
        print("="*60 + "\n")


    def make_namespace(self, validate_input_exists: bool = True,
                       **overrides) -> SimpleNamespace:
        """Create a namespace with sensible defaults for FFmpeg encoding.

        Required arguments (must be provided):
         *  input_file: Input video file path
         *  output_file: Output video file path

        Args:
         *  validate_input_exists: When True (the default), raise
                FileNotFoundError if input_file does not exist. Set to False
                when building an illustrative namespace (e.g. to print an
                example command) where the path is a placeholder.

        Optional arguments with defaults:
         *  crf: Quality (default: 28, lower=better quality)
         *  preset: Encoding preset (default: 'medium')
         *  codec: Target codec (default: 'hevc')
         *  use_10bit: Use 10-bit encoding (default: True)
         *  color_opts: Color space options (default: [])
         *  subtitle_codec: Subtitle codec (default: 'copy')
         *  thread_count: Thread limit, 0=auto (default: 0)
         *  use_nice_ionice: Use nice/ionice for low priority.  For a container
                run this requires `ionice` and `nice` inside the image; the
                default ffmpeg-vaapi-docker image (and its older
                no-entrypoint `v0` layout) provides both (default: True)
         *  pre_input_opts: Options before -i (default: [])
         *  post_input_opts: Options after -i (default: [])
         *  error_tolerant: Add flags for corrupt/problematic videos (default: False)
         *  streams: List of stream info dicts for subtitle filtering (default: [])

        Returns: SimpleNamespace with all parameters

        Example:
            params = chooser.make_namespace(
                input_file='input.mp4',
                output_file='output.mkv',
                crf=28,
                color_opts=['-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709']
            )
        """
        defaults = SimpleNamespace(
            # Required - must provide
            input_file=None,
            output_file=None,

            # Quality/encoding
            crf=28,
            preset='medium',
            codec='hevc',
            use_10bit=True,

            # Filtering/processing
            color_opts=[],
            external_subtitle=None,  # Path to external .srt file to merge
            subtitle_codec='copy',  # Subtitle codec: 'copy', 'srt', 'ass', etc.

            # Threading
            thread_count=0,  # 0 = auto

            # Priority
            use_nice_ionice=True,

            # Pre/post input opts
            pre_input_opts=[],
            post_input_opts=[],

            # Error handling
            error_tolerant=False,

            # Stream information (for subtitle filtering)
            streams=[],

            # Private per-job output directory (created by JobHandler).
            # The container mounts only this directory read-write.
            temp_dir=None,
        )

        for key, value in overrides.items():
            if not hasattr(defaults, key):
                raise ValueError(f"Unknown parameter: {key}")
            setattr(defaults, key, value)

        if defaults.input_file is None:
            raise ValueError("input_file is required but was not provided")
        if validate_input_exists and not Path(defaults.input_file).exists():
            raise FileNotFoundError(f"input_file does not exist: {defaults.input_file}")

        if defaults.output_file is None:
            raise ValueError("output_file is required but was not provided")

        return defaults

    def _select_backend(self, codec: str) -> str:
        """Return the encoder backend for `codec`: `vaapi`, `nvenc`, or `sw`.

        Args:
         *  codec: Operator-facing codec name (`hevc`, `h264`, `av1`).

        Returns: Backend name.

        Raises:
         ValueError: When the codec has no encoder in any available backend.
        """
        if self.use_acceleration:
            if self.render_device and codec in self.VAAPI_ENCODERS:
                return 'vaapi'
            if codec in self.nvenc_codecs:
                return 'nvenc'
        if codec in self.SOFTWARE_ENCODERS:
            return 'sw'
        supported = sorted(set(self.VAAPI_ENCODERS) | set(self.NVENC_ENCODERS)
                           | set(self.SOFTWARE_ENCODERS))
        raise ValueError(f"Unsupported codec: {codec}. Supported: {supported}")

    def _get_target_quality(self, base_crf: int, acceleration: bool = True,
                            height: int | None = None,
                            codec: str = 'hevc',
                            backend: str | None = None) -> int:
        """Transform a base CRF value into a target quality for one codec.

        Args:
         *  base_crf: Operator quality value, clamped to the codec's range.
         *  acceleration: When True, apply the VA-API QP mapping.
         *  height: Source height in pixels, which adjusts the target.
         *  codec: Target codec, which sets the scale.
         *  backend: Encoder backend, which selects the AV1 offset.

        Returns: Quality value accepted by the encoder.
        """
        target = base_crf

        # Resolution Adjustment
        # Balance quality across resolutions: boost SD, allow savings for 4K+
        if height:
            if height < 480:     # 352p etc - significant boost
                target -= 4
            elif height < 720:   # 480p/576p - moderate boost
                target -= 2
            elif height >= 2160: # 4K (2160p) and above - allow higher compression
                target += 2
            # 720p-1080p: no adjustment (baseline)

        # VA-API QP mapping (the "VA-API Tax"): QP 30 != CRF 28, so the
        # hardware path needs a lower number to match software quality.
        if codec == 'av1':
            target += self.AV1_QUALITY_OFFSETS.get(
                backend, self.AV1_QUALITY_OFFSETS['nvenc'])
        elif acceleration:
            mapping = {
                14: 16, 15: 17, 16: 18, 17: 19, 18: 20,
                19: 21, 20: 22, 21: 23, 22: 24, 23: 25,
                24: 26, 25: 27, 26: 28, 27: 29, 28: 30,
                29: 31, 30: 32, 31: 33, 32: 34
            }
            target = mapping.get(target, target + 2)

        return min(self.QUALITY_MAX.get(codec, 51), max(0, target))

    def _map_preset(self, preset: str, backend: str, codec: str = 'hevc') -> str:
        """Map a software preset name onto the backend's preset vocabulary.

        Args:
         *  preset: Preset name from the CLI (`medium`, `slow`, ...).
         *  backend: Backend chosen for the encode.
         *  codec: Target codec, which selects the software vocabulary.

        Returns: Preset string accepted by the backend encoder.
        """
        if backend == 'nvenc':
            return self.NVENC_PRESETS.get(preset, self.NVENC_PRESETS['medium'])
        if backend == 'sw':
            if codec == 'av1':
                return str(self.SVT_PRESETS.get(
                    preset, self.SVT_PRESETS['medium']))
            return preset

        # VA-API has no ultrafast, superfast, or placebo equivalent.
        return {
            'ultrafast': 'veryfast',
            'superfast': 'veryfast',
            'placebo': 'veryslow',
        }.get(preset, preset)


    def make_ffmpeg_cmd(self, params: SimpleNamespace,
                        backend: str | None = None) -> list[str]:
        """Build an ffmpeg command from the provided parameters.

        The backend (VA-API, NVENC, or software) is chosen from the target
        codec and the detected hardware; the command, GPU exposure, and
        sandbox follow that choice.

        Args:
         *  params: Encoding parameters from `make_namespace`.
         *  backend: Force a backend instead of selecting one (used to
                print a sample command for each available encoder).

        Raises:
         ValueError: When the codec has no encoder on the chosen backend.
        """
        cmd = []
        backend = backend or self._select_backend(params.codec)
        encoders = {
            'vaapi': self.VAAPI_ENCODERS,
            'nvenc': self.NVENC_ENCODERS,
            'sw': self.SOFTWARE_ENCODERS,
        }.get(backend)
        if encoders is None:
            raise ValueError(f"Unknown backend: {backend}")
        if params.codec not in encoders:
            raise ValueError(
                f"Codec {params.codec} has no {backend} encoder")

        # Global / Process Options
        # For a local ffmpeg the wrapper is simply prefixed.
        # A container's encoder is started by the runtime,
        # so the wrapper has to name the program explicitly
        # instead (see the docker branch below).
        if params.use_nice_ionice and not self.use_docker:
            cmd.extend(['ionice', '-c3', 'nice', '-n20'])

        input_path = Path(params.input_file).resolve()
        workdir = str(input_path.parent)
        input_basename = input_path.name

        # Docker Wrapper logic
        temp_dir = getattr(params, 'temp_dir', None)
        if self.use_docker:
            # Mount the media read-only and make only the
            # private per-job output directory writable.
            # `:z` relabels the bind mount for SELinux hosts; it is a no-op elsewhere.
            if temp_dir and os.path.abspath(temp_dir) != os.path.abspath(workdir):
                mounts = ['-v', f'{workdir}:{workdir}:ro,z',
                          '-v', f'{temp_dir}:{temp_dir}:z']
            else:
                # Fallback when a private work directory could not be made.
                mounts = ['-v', f'{workdir}:{workdir}:z']

            cmd.extend([
                self.runtime, 'run', '--rm',
                *self._container_hardening(
                    use_acceleration=backend != 'sw'),
                # Use the same identity/group arguments as the acceleration
                # probe so a passing probe predicts a working real encode.
                *self._docker_user_and_group_args(
                    self.render_device if backend == 'vaapi' else None),
                *mounts,
                '-w', workdir,
            ])
            if backend == 'vaapi':
                cmd.extend(['--device=/dev/dri:/dev/dri'])
            elif backend == 'nvenc':
                cmd.extend(self._nvidia_container_args())

            # `docker run` passes everything after the
            # image reference to the image's ENTRYPOINT.
            # Naming the program with `--entrypoint` overrides ENTRYPOINT/CMD,
            # so the command works with any image that carries the ffmpeg (and,
            # when low priority is requested, ionice/nice) binaries on PATH.
            cmd.extend(['--entrypoint',
                        'ionice' if params.use_nice_ionice else 'ffmpeg'])
            cmd.append(self._image_for_run())
            if params.use_nice_ionice:
                cmd.extend(['-c3', 'nice', '-n20', 'ffmpeg'])

        # FFmpeg Base
        if not self.use_docker:
            cmd.append('ffmpeg')

        cmd.extend('-y -progress pipe:2'.split())
        # Do not read stdin and do not allow network protocols.
        # The whitelist is repeated before the subtitle input
        # because format options apply to the next input only.
        cmd.extend(['-nostdin', '-protocol_whitelist', Sandbox.PROTOCOL_WHITELIST])

        # Hardware Initialization (Must be before -i)
        if backend == 'vaapi':
            cmd.extend([
                '-init_hw_device', f'vaapi=va:{self.render_device}',
                '-filter_hw_device', 'va'
            ])

        # Input Files
        # Pre-input options (e.g., -ss for seeking before decoding)
        if params.pre_input_opts:
            cmd.extend(params.pre_input_opts)

        if params.error_tolerant:
            cmd.extend(['-err_detect', 'ignore_err', '-fflags', '+genpts'])

        cmd.extend(['-i', input_basename if self.use_docker else params.input_file])

        if params.post_input_opts:
            cmd.extend(params.post_input_opts)

        if params.external_subtitle:
            sub_path = Path(params.external_subtitle)
            cmd.extend(['-protocol_whitelist', Sandbox.PROTOCOL_WHITELIST,
                        '-i', sub_path.name if self.use_docker else str(sub_path)])

        # Stream Mapping (The Core Logic)
        # Map Video (v:0) and Audio (a?), copy audio
        cmd.extend(['-map', '0:v:0', '-map', '0:a?', '-c:a', 'copy'])

        # Subtitle Logic per README: Keep Safe Text, Drop Unsafe Bitmap
        if params.external_subtitle:
            # Merge external: drop all internal subs, map the external file (input 1)
            cmd.extend(['-map', '-0:s', '-map', '1:s:0'])
            cmd.extend(['-c:s', params.subtitle_codec, '-metadata:s:s:0', 'language=eng'])
        else:
            # Internal cleanup: map all, then negative-map the unsafe ones
            cmd.extend(['-map', '0:s?'])
            subtitle_idx = 0
            for s in params.streams:
                # streams are stored as "type:codec" strings
                stream_type, stream_codec = s.split(':', 1) if ':' in s else (s, '')
                if stream_type == 'subtitle':
                    if stream_codec.lower() not in self.SAFE_SUBTITLE_CODECS:
                        cmd.extend(['-map', f'-0:s:{subtitle_idx}'])
                    subtitle_idx += 1

            # Copy remaining safe subs (or use specified codec)
            cmd.extend(['-c:s', params.subtitle_codec])

        # Drop "bloat" (attachments/data)
        cmd.extend(['-map', '-0:t', '-map', '-0:d'])

        # Encoder, Quality & Scaling Logic
        source_height = getattr(params, 'height', None)
        quality_val = self._get_target_quality(
            base_crf=params.crf,
            acceleration=backend == 'vaapi',
            height=source_height,
            codec=params.codec,
            backend=backend,
        )

        filters = []
        # Check for target scaling (calculated in caller)
        if getattr(params, 'target_width', None):
            filters.append(f'scale={params.target_width}:-2')

        if backend == 'vaapi':
            video_codec = self.VAAPI_ENCODERS[params.codec]
            cmd.extend(['-c:v', video_codec, '-qp', str(quality_val)])

            # Handle 10-bit hardware vs 8-bit
            if params.use_10bit and self.vaapi_supports_10bit:
                filter_pix_fmt = 'p010le'
                cmd.extend(['-profile:v', 'main10'])
            else:
                filter_pix_fmt = 'nv12'

            filters.extend([f'format={filter_pix_fmt}', 'hwupload'])
            cmd.extend(['-vf', ','.join(filters)])
        elif backend == 'nvenc':
            video_codec = self.NVENC_ENCODERS[params.codec]
            pix_fmt = 'p010le' if params.use_10bit else 'yuv420p'
            cmd.extend(['-c:v', video_codec, '-rc', 'vbr',
                        '-cq', str(quality_val), '-pix_fmt', pix_fmt])
            if params.codec == 'hevc' and params.use_10bit:
                cmd.extend(['-profile:v', 'main10'])
            if filters:
                cmd.extend(['-vf', ','.join(filters)])
        else:
            # Software Path (CPU)
            if params.thread_count < 0 or params.thread_count > 256:
                raise ValueError(f"Invalid thread_count: {params.thread_count}. Must be 0-256.")

            video_codec = self.SOFTWARE_ENCODERS[params.codec]
            if params.codec == 'hevc' and params.thread_count > 0:
                cmd.extend(['-x265-params', f'pools={params.thread_count}'])
            elif params.codec in ('h264', 'av1') and params.thread_count > 0:
                cmd.extend(['-threads', str(params.thread_count)])

            cmd.extend(['-c:v', video_codec, '-crf', str(quality_val)])

            pix_fmt = 'yuv420p10le' if params.use_10bit else 'yuv420p'
            cmd.extend(['-pix_fmt', pix_fmt])

            if filters:
                cmd.extend(['-vf', ','.join(filters)])

        # Final Touches
        preset = self._map_preset(params.preset, backend, params.codec)
        cmd.extend(['-preset', preset])
        if backend == 'nvenc':
            cmd.extend(['-tune', 'hq'])

        if params.color_opts:
            cmd.extend(params.color_opts)

        # Output
        if self.use_docker:
            if temp_dir:
                # The private directory is a subdirectory of the mounted media directory,
                # so a relative path is stable inside the container.
                output_arg = os.path.relpath(params.output_file, workdir)
            else:
                output_arg = Path(params.output_file).name
        else:
            output_arg = params.output_file
        cmd.append(output_arg)

        # Local sandbox and resource limits.  The output file is
        # pre-created by JobHandler, so ffmpeg truncates an existing inode instead of
        # following a link planted in the media directory.
        if not self.use_docker:
            try:
                input_size = os.path.getsize(params.input_file)
            except OSError:
                input_size = 0
            fsize = (max(Sandbox.MIN_OUTPUT_LIMIT, input_size * 4)
                     if input_size else None)
            cmd = Sandbox.apply_limits(cmd, fsize=fsize)
            # The sandbox makes exactly one directory writable,
            # so it has to be the one the output is written to.
            # Binding `temp_dir or workdir` would expose the media
            # directory and leave the real output directory unwritable;
            # `--tmpfs /tmp` would hide a sandboxed caller's output directory entirely.
            outdir = temp_dir or os.path.dirname(
                os.path.abspath(params.output_file))
            cmd = Sandbox.wrap_local(
                cmd,
                input_dirs=[workdir],
                outdir=outdir,
                workdir=workdir,
                allow_gpu=backend == 'vaapi',
                allow_nvidia=backend == 'nvenc',
                render_device=self.render_device,
                strategy=getattr(self, 'sandbox_mode', 'none'),
            )

        return cmd



    def real_world_tests(self, video_file: str, duration: int = 30,
                         output_dir: str | None = None) -> dict[str, dict[str, Any]]:
        """Test all viable encoding strategies with a real video file.

        Args:
         *  video_file: Path to test video file
         *  duration: Seconds to encode (default: 30)
         *  output_dir: Directory for test outputs (default: temp directory)

        Returns: dict: Results for each strategy tested
                {
                    'docker_accel': {'success': bool, 'time': float, 'size': int, 'error': str},
                    'docker_cpu': {...},
                    'system_cpu': {...},
                    'system_accel': {...}
                }
        """

        if output_dir is None:
            output_dir = tempfile.mkdtemp(prefix='ffmpeg_test_')
        else:
            Path(output_dir).mkdir(parents=True, exist_ok=True)

        video_path = Path(video_file).resolve()
        if not video_path.exists():
            raise FileNotFoundError(f"Video file not found: {video_file}")

        results = {}
        strategies_to_test = []

        if self.runtime and self.has_docker_acceleration:
            strategies_to_test.append('docker_accel')
        if self.runtime:
            strategies_to_test.append('docker_cpu')
        if self.system_ffmpeg_path:
            strategies_to_test.append('system_cpu')
        if self.has_system_acceleration:
            strategies_to_test.append('system_accel')

        print(f"\nTesting {len(strategies_to_test)} strategies with {video_file} ({duration}s)...")
        print("="*60)

        for strategy in strategies_to_test:
            print(f"\nTesting {strategy}...")

            temp_chooser = FfmpegChooser(
                image=self._image_for_run(),
                prefer_strategy=strategy,
                quiet=True,
                sandbox=getattr(self, 'sandbox_preference', 'auto'),
            )

            # Build a unique output filename.
            # Never reuse (or unlink) a `test_<strategy>.mkv` in the source
            # directory: that name can belong to a user file or a previous run,
            # so deleting it would destroy data.
            # Docker encodes must stay in the input directory because
            # only that directory is mounted into the container;
            # system encodes can use `output_dir`.
            if strategy.startswith('docker'):
                test_dir = video_path.parent
            else:
                test_dir = Path(output_dir)
            output_file = test_dir / (
                f".rmbloat-test-{strategy}-{os.getpid()}-{uuid.uuid4().hex[:8]}.mkv")

            try:
                params = temp_chooser.make_namespace(
                    input_file=str(video_path),
                    output_file=str(output_file),
                    post_input_opts=['-t', str(duration)],
                    use_nice_ionice=False,  # Don't use nice for tests
                )
                cmd = temp_chooser.make_ffmpeg_cmd(params)

                cmd_str = ' '.join(f"'{arg}'" if ' ' in str(arg) else str(arg) for arg in cmd)
                print(f"  → {cmd_str}")

                start_time = time.time()
                result = subprocess.run( # noqa: UP022
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=duration * 5,  # Generous timeout
                    check=False
                )
                elapsed = time.time() - start_time

                if result.returncode == 0 and output_file.exists():
                    file_size = output_file.stat().st_size
                    results[strategy] = {
                        'success': True,
                        'time': elapsed,
                        'size': file_size,
                        'error': None
                    }
                    print(f"  ✓ Success: {elapsed:.1f}s, {file_size / 1024 / 1024:.1f}MB")
                else:
                    error_msg = _failure_reason(result.stderr)
                    results[strategy] = {
                        'success': False,
                        'time': elapsed,
                        'size': 0,
                        'error': error_msg
                    }
                    print(f"  ✗ Failed: {error_msg}")

            except subprocess.TimeoutExpired:
                results[strategy] = {
                    'success': False,
                    'time': duration * 5,
                    'size': 0,
                    'error': 'Timeout'
                }
                print(f"  ✗ Timeout after {duration * 5}s")
            except Exception as e:
                results[strategy] = {
                    'success': False,
                    'time': 0,
                    'size': 0,
                    'error': str(e)
                }
                print(f"  ✗ Error: {e}")
            finally:
                # Remove only the file this test created (including
                # a partial file left behind by a timeout).  Pre-existing files,
                # such as a user's own `test_<strategy>.mkv`, are never touched.
                try:
                    output_file.unlink(missing_ok=True)
                except OSError as exc:
                    print(f"  ✗ Could not remove test output {output_file}: {exc}")

        print("\n" + "="*60)
        print("Test Results Summary")
        print("="*60)

        for strategy in strategies_to_test:
            result = results[strategy]
            if result['success']:
                status = "✓"
                time_str = f"{result['time']:.1f}s"
                size_str = f"{result['size'] / 1024 / 1024:.1f}MB"
                print(f"{status} {strategy:15s} {time_str:>8s}  {size_str:>8s}")
            else:
                print(f"✗ {strategy:15s} FAILED")

        print("\n" + "="*60)
        print(f"Current auto strategy: {self.strategy}")

        if 'system_accel' in results and results['system_accel']['success']:
            print("Recommended: system_accel (best performance)")
        elif 'docker_accel' in results and results['docker_accel']['success']:
            print("Recommended: docker_accel (great performance + reliability)")
        elif 'system_cpu' in results and results['system_cpu']['success']:
            print("Recommended: system_cpu (CPU fallback)")

        print("="*60 + "\n")

        return results

    def make_ffprobe_cmd(self, input_file: str, *extra_args: str) -> list[str]:
        """Build an ffprobe command.

        Args:
         *  input_file: Path to input file
         *  *extra_args: Additional ffprobe arguments

        Returns: List of command arguments ready for subprocess

        Example:
            cmd = chooser.make_ffprobe_cmd('input.mp4', '-show_format', '-show_streams')
            result = subprocess.run(cmd, capture_output=True, text=True)
        """
        cmd = []

        input_path = Path(input_file).resolve()
        workdir = str(input_path.parent)
        input_basename = input_path.name

        # Media files are local.  Denying the network protocols blocks a crafted
        # playlist/manifest from making ffprobe fetch remote data.
        hardened = ['-protocol_whitelist', Sandbox.PROTOCOL_WHITELIST]

        if self.use_docker:
            cmd.extend([
                self.runtime, 'run', '--rm',
                *self._container_hardening(use_acceleration=False),
                *self._docker_user_and_group_args(None),
                '-v', f'{workdir}:{workdir}:ro,z',
                '-w', workdir,
                '--entrypoint', 'ffprobe',
                self._image_for_run(),
                *hardened,
            ])
            cmd.append(input_basename)
        else:
            cmd.extend(['ffprobe', *hardened, input_file])

        if extra_args:
            cmd.extend(extra_args)

        if not self.use_docker:
            cmd = Sandbox.wrap_local(
                cmd, input_dirs=[workdir], workdir=workdir,
                strategy=getattr(self, 'sandbox_mode', 'none'))

        return cmd

    def _print_backend_status(self) -> None:
        """Print the runtime and the encoders each backend can supply."""
        runtime = f"{self.runtime} container" if self.use_docker else "system ffmpeg"
        vaapi = f"available via {self.render_device}" if self.render_device else "unavailable"
        nvenc = ', '.join(sorted(self.nvenc_codecs)) or 'unavailable'
        software = ', '.join(sorted(self.SOFTWARE_ENCODERS.values()))
        print(f"\nStatus: Using {runtime}")
        print(f"Status: VA-API {vaapi}")
        print(f"Status: NVENC {nvenc}")
        print(f"Status: Software {software}")

    def example_encodes(self) -> list[tuple[str, str]]:
        """Return the `(codec, backend)` pairs to sample in `--chooser-tests`."""
        examples = []
        if self.use_acceleration and self.render_device:
            examples.append(('hevc', 'vaapi'))
        if self.use_acceleration:
            for codec in ('hevc', 'av1'):
                if codec in self.nvenc_codecs:
                    examples.append((codec, 'nvenc'))
        for codec in ('hevc', 'av1'):
            examples.append((codec, 'sw'))
        return examples

    def run_tests(self, video_file: str | None = None, duration: int = 30,
                  output_dir: str | None = None, show_test_encode: bool = False) -> int:
        """Run various tests on the FfmpegChooser.

        Args:
         *  video_file: Optional video file for real-world tests
         *  duration: Duration in seconds for real-world test (default: 30)
         *  output_dir: Output directory for test files (default: temp directory)
         *  show_test_encode: Show example encode commands (default: False)

        Returns: 0 for success, 1 for failure
        """
        try:
            self._print_backend_status()

            if video_file:
                results = self.real_world_tests(
                    video_file,
                    duration=duration,
                    output_dir=output_dir
                )

                # Return 0 if any test succeeded, 1 if all failed
                return 0 if any(r['success'] for r in results.values()) else 1

            if show_test_encode:
                for codec, backend in self.example_encodes():
                    print("\n" + "="*60)
                    print(f"Example FFmpeg Command ({codec} via {backend})")
                    print("="*60)

                    # These paths are illustrative only,
                    # so do not require the input file to actually exist.
                    params = self.make_namespace(
                        input_file='input.mp4',
                        output_file='output.mkv',
                        crf=28,
                        preset='medium',
                        codec=codec,
                        color_opts=['-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709'],
                        validate_input_exists=False,
                    )

                    cmd = self.make_ffmpeg_cmd(params, backend=backend)
                    print(' '.join(f"'{arg}'" if ' ' in str(arg) else str(arg) for arg in cmd))

                print("\n" + "="*60)
                print("Example FFprobe Command")
                print("="*60)

                probe_cmd = self.make_ffprobe_cmd('input.mp4', '-show_format', '-show_streams')
                print(' '.join(f"'{arg}'" if ' ' in str(arg) else str(arg) for arg in probe_cmd))

            return 0

        except (RuntimeError, FileNotFoundError) as e:
            print(f"\nError: {e}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\n\nInterrupted by user")
            return 130

def main() -> int:
    """Test the FfmpegChooser."""

    parser = argparse.ArgumentParser(
        description="Detect and configure FFmpeg runtime with hardware acceleration"
    )
    parser.add_argument(
        '--force-pull',
        action='store_true',
        help='Force pull the Docker image even if it exists'
    )
    parser.add_argument(
        '--image',
        default='joedefen/ffmpeg-vaapi-docker:latest',
        help='Docker image to use (default: joedefen/ffmpeg-vaapi-docker:latest)'
    )
    parser.add_argument(
        '--prefer-strategy',
        choices=['auto', 'docker_accel', 'docker_cpu', 'system_cpu', 'system_accel'],
        default='auto',
        help='Preferred encoding strategy (default: auto)'
    )
    parser.add_argument(
        '--sandbox',
        choices=Sandbox.SANDBOX_CHOICES,
        default='auto',
        help='Isolation for local ffmpeg/ffprobe (default: auto)'
    )
    parser.add_argument(
        '--test-encode',
        action='store_true',
        help='Show example encode command'
    )
    parser.add_argument(
        '--real-test',
        metavar='VIDEO_FILE',
        help='Run real-world encoding tests on the specified video file'
    )
    parser.add_argument(
        '--duration',
        type=int,
        default=30,
        help='Duration in seconds for real-world test (default: 30)'
    )
    parser.add_argument(
        '--output-dir',
        help='Output directory for test files (default: temp directory)'
    )

    args = parser.parse_args()

    prefer_strategy = 'auto' if args.real_test else args.prefer_strategy
    chooser = FfmpegChooser(
        force_pull=args.force_pull,
        image=args.image,
        prefer_strategy=prefer_strategy,
        sandbox=args.sandbox,
    )

    return chooser.run_tests(
        video_file=args.real_test,
        duration=args.duration,
        output_dir=args.output_dir,
        show_test_encode=args.test_encode
    )


if __name__ == '__main__':
    sys.exit(main())
