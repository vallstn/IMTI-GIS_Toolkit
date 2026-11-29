"""SAGA (``saga_cmd``) discovery / Flatpak bridging for the Auto-UTM catchment tool.

Extracted from ``algorithms/auto_utm_catchment.py`` (v1.5.10); see CHANGELOG 1.6.0 for what changed.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess

from qgis.core import QgsApplication, QgsProcessingUtils

from .logging_utils import log, log_warning

def _bundled_saga_dirs() -> list[str]:
    """Folders where QGIS installers put SAGA (Windows OSGeo4W / standalone, macOS bundle, Linux prefix)."""
    import glob

    roots: list[str] = []
    prefix = QgsApplication.prefixPath() or ""
    if prefix:
        roots += [os.path.dirname(prefix), os.path.dirname(os.path.dirname(prefix))]  # .../apps and install root
    osgeo = os.environ.get("OSGEO4W_ROOT")
    if osgeo:
        roots += [os.path.join(osgeo, "apps"), osgeo]
    found: list[str] = []
    for root in roots:
        for pattern in ("saga*", os.path.join("apps", "saga*"), "bin"):
            found += sorted(glob.glob(os.path.join(root, pattern)), reverse=True)
    exe = "saga_cmd.exe" if os.name == "nt" else "saga_cmd"
    out: list[str] = []
    for d in found:
        if os.path.isfile(os.path.join(d, exe)) and d not in out:
            out.append(d)
    return out


def _saga_version_tuple(exe: str) -> tuple[int, ...]:
    """Version reported by ``saga_cmd --version`` as a comparable tuple, ``(0,)`` if unknown."""
    try:
        proc = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15, env=os.environ.copy())
    except (OSError, subprocess.SubprocessError):
        return (0,)
    m = re.search(r"SAGA Version:\s*([0-9][0-9.]*)", (proc.stdout or "") + (proc.stderr or ""))
    return tuple(int(x) for x in m.group(1).split(".") if x.isdigit()) if m else (0,)


def _find_bundled_saga() -> str | None:
    """Locate the NEWEST saga_cmd shipped with QGIS (several SAGA versions can be installed side by side)
    and make its DLLs / tool libraries visible to child processes."""
    exe_name = "saga_cmd.exe" if os.name == "nt" else "saga_cmd"
    dirs = _bundled_saga_dirs()
    on_path = shutil.which("saga_cmd")  # may be a stale / older SAGA: it competes on version like the others
    if on_path:
        dirs.append(os.path.dirname(on_path))
    candidates, seen = [], set()
    for d in dirs:
        key = os.path.normcase(os.path.normpath(d))
        if key not in seen:
            seen.add(key)
            candidates.append((d, os.path.join(d, exe_name)))
    if not candidates:
        return None
    best_dir, best_exe = max(candidates, key=lambda c: _saga_version_tuple(c[1]))

    def _norm(p: str) -> str:
        return os.path.normcase(os.path.normpath(p))

    # Several SAGA versions may be installed (and an earlier run in this QGIS session may already have put an
    # older one first on PATH). Make the chosen one the ONLY SAGA on PATH, and first, so that the plain
    # ``saga_cmd`` used by the SAGA NextGen batch scripts is the intended version.
    drop = {_norm(d) for d, _ in candidates}
    entries = [e for e in os.environ.get("PATH", "").split(os.pathsep) if e and _norm(e) not in drop]
    os.environ["PATH"] = os.pathsep.join([best_dir] + entries)
    tools = os.path.join(best_dir, "tools")
    if os.path.isdir(tools):
        os.environ["SAGA_MLB"] = tools
        os.environ["SAGA_TLB"] = tools
    resolved = shutil.which("saga_cmd")
    if resolved and _norm(resolved) != _norm(best_exe):
        log_warning(f"PATH still resolves saga_cmd to {resolved} instead of {best_exe}.")
    else:
        log(f"Using SAGA {'.'.join(map(str, _saga_version_tuple(best_exe)))} at {best_exe}")
    return best_exe


def _probe_saga_cmd() -> tuple[bool, str]:
    """
    Locates `saga_cmd` in PATH or bridges a host-installed `/run/host/.../saga_cmd`
    inside Flatpak (`org.qgis.qgis`) sandboxes (exporting both `SAGA_TLB` and `SAGA_MLB`
    plus host `LD_LIBRARY_PATH`), then verifies that tool libraries (`ta_hydrology`)
    actually load rather than failing with `0 loaded tool libraries`.
    Returns `(is_available, detail_message)`.
    """
    saga_bin = _find_bundled_saga() or shutil.which("saga_cmd")

    host_candidates = [
        "/run/host/usr/bin/saga_cmd",
        "/run/host/usr/local/bin/saga_cmd",
        "/run/host/bin/saga_cmd",
    ]
    host_saga = next((p for p in host_candidates if os.path.isfile(p) and os.access(p, os.X_OK)), None)

    if not saga_bin and host_saga:
        try:
            base_dir = QgsApplication.qgisSettingsDirPath() or QgsProcessingUtils.tempFolder()
            bin_dir = os.path.join(base_dir, "processing", "bin")
            os.makedirs(bin_dir, exist_ok=True)
            wrapper_path = os.path.join(bin_dir, "saga_cmd")

            host_lib_dirs = [
                d
                for d in (
                    "/run/host/usr/lib/x86_64-linux-gnu",
                    "/run/host/usr/lib/x86_64-linux-gnu/blas",
                    "/run/host/usr/lib/x86_64-linux-gnu/lapack",
                    "/run/host/usr/lib/aarch64-linux-gnu",
                    "/run/host/usr/lib64",
                    "/run/host/usr/lib",
                    "/run/host/lib/x86_64-linux-gnu",
                    "/run/host/lib",
                )
                if os.path.isdir(d)
            ]
            host_tlb_dirs = [
                d
                for d in (
                    "/run/host/usr/lib/x86_64-linux-gnu/saga",
                    "/run/host/usr/lib/aarch64-linux-gnu/saga",
                    "/run/host/usr/lib64/saga",
                    "/run/host/usr/lib/saga",
                    "/run/host/usr/local/lib/saga",
                )
                if os.path.isdir(d)
            ]

            lib_prefix = ":".join(host_lib_dirs)
            tlb_line = (
                f'export SAGA_TLB="{host_tlb_dirs[0]}"\nexport SAGA_MLB="{host_tlb_dirs[0]}"\n'
                if host_tlb_dirs
                else ""
            )
            ld_line = (
                f'export LD_LIBRARY_PATH="{lib_prefix}${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}"\n'
                if lib_prefix
                else ""
            )
            wrapper_script = (
                "#!/bin/sh\n"
                f"{ld_line}"
                f"{tlb_line}"
                f'exec "{host_saga}" "$@"\n'
            )
            with open(wrapper_path, "w", encoding="utf-8") as wf:
                wf.write(wrapper_script)
            os.chmod(wrapper_path, 0o755)

            cur_path = os.environ.get("PATH", "")
            if bin_dir not in cur_path.split(os.pathsep):
                os.environ["PATH"] = f"{bin_dir}{os.pathsep}{cur_path}" if cur_path else bin_dir

            try:
                from processing.core.ProcessingConfig import ProcessingConfig

                if ProcessingConfig.getSetting("SAGA_FOLDER") in (None, ""):
                    ProcessingConfig.setSetting("SAGA_FOLDER", bin_dir)
            except Exception:
                pass

            saga_bin = wrapper_path
        except Exception as exc:
            return False, f"Failed to initialize Flatpak host saga_cmd wrapper: {exc}"

    if not saga_bin:
        return False, "saga_cmd was not found in PATH, in the QGIS installation folders (apps/saga*) or in /run/host."

    try:
        proc = subprocess.run(
            [saga_bin, "ta_hydrology"],
            capture_output=True,
            text=True,
            timeout=15,
            env=os.environ.copy(),
        )
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        lower_out = output.lower()
        m = re.search(r"SAGA Version:\s*([0-9][0-9.]*)", output)
        version = m.group(1) if m else "unknown"
        # Drop the ASCII-art banner so the useful part of the message survives truncation.
        body = "\n".join(ln for ln in output.splitlines() if ln.strip() and not set(ln.strip()) <= set("#_ "))
        tail = body[-700:].replace("\n", " | ")
        if (
            "could not load tool libraries" in lower_out
            or "0 loaded tool libraries" in lower_out
            or "select a library" in lower_out
        ):
            return (
                False,
                f"saga_cmd {version} ({saga_bin}) started but could not load its SAGA tool libraries "
                f"(Flatpak sandbox or missing SAGA_MLB/SAGA_TLB). Output: {tail}",
            )
        # ``saga_cmd <library>`` lists the tools and then exits with code 1 ("Error: select a tool"),
        # so a printed tool list - not the exit code - proves the library loaded.
        lists_tools = bool(re.search(r"^\s*\[\d+\]\s+\S", output, flags=re.M))
        if proc.returncode == 0 or lists_tools:
            return True, f"saga_cmd {version} verified ({saga_bin})"
        return (
            False,
            f"saga_cmd {version} ({saga_bin}) exited with code {proc.returncode} when listing library "
            f"'ta_hydrology'. Output: {tail or '(none)'}. SAGA NextGen targets SAGA 9+; "
            f"your installed version is {version}.",
        )
    except Exception as exc:
        return False, f"saga_cmd probe failed ({exc})"


# The probe spawns ``saga_cmd`` (up to 8 s); the answer cannot change during a QGIS session
# unless the user fixes their installation, so it is cached per process.
_PROBE_CACHE: dict[str, tuple[bool, str]] = {}


def resolve_or_bridge_saga_cmd(force: bool = False) -> tuple[bool, str]:
    """Cached wrapper around :func:`_probe_saga_cmd`. ``force=True`` re-probes."""
    if force or "result" not in _PROBE_CACHE:
        _PROBE_CACHE["result"] = _probe_saga_cmd()
    return _PROBE_CACHE["result"]


def _compat_user_folder() -> str:
    """Stand-in for ``QgsProcessingUtils.userFolder()`` (removed in QGIS 3.44 / 4.x)."""
    try:
        settings_dir = QgsApplication.qgisSettingsDirPath()
        if settings_dir:
            proc_dir = os.path.join(settings_dir, "processing")
            os.makedirs(proc_dir, exist_ok=True)
            return proc_dir
    except OSError:
        pass
    fallback = QgsProcessingUtils.tempFolder()
    os.makedirs(fallback, exist_ok=True)
    return fallback


def ensure_userfolder_shim() -> bool:
    """Third-party ``processing_saga_nextgen`` still calls ``QgsProcessingUtils.userFolder()``.

    On QGIS >= 3.44 that static method no longer exists, so it is provided here. This touches a
    class owned by QGIS core, so it is: (a) only done when the attribute is really missing,
    (b) idempotent, and (c) failure-tolerant - if SIP refuses the assignment we log and carry on
    (the SAGA engine then falls back to the built-in D8 engine).
    """
    if hasattr(QgsProcessingUtils, "userFolder"):
        return True
    try:
        QgsProcessingUtils.userFolder = staticmethod(_compat_user_folder)
    except (TypeError, AttributeError) as exc:
        log_warning(f"Could not install QgsProcessingUtils.userFolder() shim: {exc}")
        return False
    return True


def ensure_saga_nextgen_compat() -> tuple[bool, str]:
    """Install the ``userFolder`` shim, then verify / bridge ``saga_cmd`` (incl. Flatpak hosts)."""
    ensure_userfolder_shim()
    return resolve_or_bridge_saga_cmd()
