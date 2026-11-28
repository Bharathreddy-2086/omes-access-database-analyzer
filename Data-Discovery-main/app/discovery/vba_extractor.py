"""VBA extraction stage.

Adapter interface
-----------------
Every adapter must implement extract(db_path: Path) -> ExtractionResult.

Adapters
--------
 DirectAdapter   : reads module source from the database via jetdb, without Access
 FolderAdapter   : reads pre-exported .bas/.cls files from vba_exports/<stem>/

Extraction statuses
-------------------
  success          : modules extracted and written to output folder
        not_exported     : no modules were extracted or found in exported files
  error            : unexpected failure (see error field)

Bedrock analysis is NOT triggered here. Pass extracted modules to
vba_analyzer.py (offline) or bedrock_analyzer.py (requires explicit
per-database authorization).

Re-running extraction is idempotent: existing owner decisions are never touched.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

logger = logging.getLogger("omes.vba_extractor")

# ── Status constants ──────────────────────────────────────────────────────────

STATUS_SUCCESS = "success"
STATUS_NOT_EXPORTED = "not_exported"
STATUS_ERROR = "error"

# Statuses that should route to manual review
MANUAL_REVIEW_STATUSES = {STATUS_NOT_EXPORTED, STATUS_ERROR}


# ── Result dataclass ──────────────────────────────────────────────────────────

@dataclass
class ExtractionResult:
    db_path: str
    status: str
    extraction_method: str
    modules: list[dict] = field(default_factory=list)
    output_dir: str | None = None
    error: str | None = None
    elapsed_s: float = 0.0

    @property
    def needs_manual_review(self) -> bool:
        return self.status in MANUAL_REVIEW_STATUSES


# ── Adapter protocol ──────────────────────────────────────────────────────────

class VbaAdapter(Protocol):
    def extract(self, db_path: Path, output_dir: Path, timeout_s: float) -> ExtractionResult:
        ...


# ── Folder adapter (reads pre-exported files) ─────────────────────────────────

class FolderAdapter:
    """Reads pre-exported .bas/.cls files from vba_exports/<stem>/."""

    name = "folder"

    def extract(self, db_path: Path, output_dir: Path, timeout_s: float = 30.0) -> ExtractionResult:
        t0 = time.monotonic()
        modules = _scan_module_files(output_dir)
        status = STATUS_SUCCESS if modules else STATUS_NOT_EXPORTED
        return ExtractionResult(
            db_path=str(db_path),
            status=status,
            extraction_method=self.name,
            modules=modules,
            output_dir=str(output_dir),
            error=None if modules else "No pre-exported .bas/.cls modules found; source database was not inspected",
            elapsed_s=time.monotonic() - t0,
        )


class DirectAdapter:
    """Extract VBA from the database file with jetdb, without Access automation."""

    name = "direct"

    def extract(self, db_path: Path, output_dir: Path, timeout_s: float = 30.0) -> ExtractionResult:
        started = time.monotonic()
        folder_adapter = FolderAdapter()
        executable = _find_jetdb()
        if executable is None:
            fallback = folder_adapter.extract(db_path, output_dir, timeout_s)
            fallback.error = "jetdb not found; install it with tools/install_jetdb.ps1 or add it to PATH"
            return fallback

        try:
            listed = subprocess.run(
                [executable, "vba", "list", str(db_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout_s, check=False,
            )
            if listed.returncode:
                raise RuntimeError(listed.stderr.strip() or "jetdb could not list VBA modules")

            names = [line.rstrip("\r") for line in listed.stdout.splitlines() if line.strip()]
            extracted = []
            for name in names:
                shown = subprocess.run(
                    [executable, "vba", "show", str(db_path), name],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=timeout_s, check=False,
                )
                if shown.returncode:
                    raise RuntimeError(
                        shown.stderr.strip() or f"jetdb could not read module {name!r}"
                    )
                extracted.append((name, shown.stdout))

            modules = _write_direct_modules(extracted, output_dir)
            if modules:
                return ExtractionResult(
                    db_path=str(db_path), status=STATUS_SUCCESS,
                    extraction_method=self.name, modules=modules,
                    output_dir=str(output_dir), elapsed_s=time.monotonic() - started,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("direct VBA extraction failed for %s: %s", db_path, exc)
            fallback = folder_adapter.extract(db_path, output_dir, timeout_s)
            if fallback.modules:
                fallback.error = f"Direct extraction failed; used exported modules: {exc}"
                return fallback
            return ExtractionResult(
                db_path=str(db_path), status=STATUS_ERROR,
                extraction_method=self.name, output_dir=str(output_dir),
                error=f"Direct VBA extraction failed: {exc}",
                elapsed_s=time.monotonic() - started,
            )

        fallback = folder_adapter.extract(db_path, output_dir, timeout_s)
        if fallback.modules:
            return fallback
        fallback.extraction_method = self.name
        fallback.error = (
            "No VBA modules were extracted directly or found in exported files; "
            "this Access database layout may not be supported by the direct parser"
        )
        fallback.elapsed_s = time.monotonic() - started
        return fallback


def _find_jetdb() -> str | None:
    configured = os.environ.get("JETDB")
    if configured:
        return configured
    found = shutil.which("jetdb")
    if found:
        return found
    root = Path(__file__).resolve().parents[1]
    for candidate in (root / "tools" / "jetdb" / "jetdb.exe", root / "tools" / "jetdb" / "jetdb"):
        if candidate.is_file():
            return str(candidate)
    return None


def _write_direct_modules(extracted: list[tuple[str, str]], output_dir: Path) -> list[dict]:
    """Persist jetdb module results as .bas/.cls files for offline analysis."""
    modules = []
    used_names: set[str] = set()
    output_dir.mkdir(parents=True, exist_ok=True)
    for name, source in extracted:
        stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "Module"
        if stem.upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
            stem = f"_{stem}"
        extension = ".cls" if stem.startswith(("Form_", "Report_")) else ".bas"
        candidate = stem
        index = 2
        while candidate.casefold() in used_names:
            candidate = f"{stem}_{index}"
            index += 1
        used_names.add(candidate.casefold())

        output_path = output_dir / f"{candidate}{extension}"
        raw = str(source).encode("utf-8")
        output_path.write_bytes(raw)
        lines = [line for line in raw.decode("utf-8").splitlines()
                 if line.strip() and not line.strip().startswith("'")]
        modules.append({
            "name": name,
            "type": "form" if name.startswith(("Form_", "Report_")) else "standard",
            "source_file": str(output_path),
            "line_count": len(lines),
            "hash": hashlib.sha256(raw).hexdigest(),
        })
    return modules


# ── Helpers ───────────────────────────────────────────────────────────────────

def _scan_module_files(folder: Path) -> list[dict]:
    """Return module metadata for .bas/.cls files in folder."""
    if not folder.is_dir():
        return []
    modules = []
    for f in sorted(folder.glob("*.bas")) + sorted(folder.glob("*.cls")):
        try:
            raw = f.read_bytes()
            text = _decode(raw)
            lines = [l for l in text.splitlines() if l.strip() and not l.strip().startswith("'")]
            h = hashlib.sha256(raw).hexdigest()
            mtype = "form" if f.stem.startswith(("Form_", "Report_")) else "standard"
            modules.append({
                "name": f.stem,
                "type": mtype,
                "source_file": str(f),
                "line_count": len(lines),
                "hash": h,
            })
        except OSError as exc:
            logger.warning("could not read module %s: %s", f, exc)
    return modules


def _decode(raw: bytes) -> str:
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw.decode("utf-8-sig")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1", errors="replace")


# ── Public extraction entry point ─────────────────────────────────────────────

def extract_vba(
    db_path: Path,
    vba_exports_dir: Path,
    adapter: VbaAdapter | None = None,
    timeout_s: float = 60.0,
) -> ExtractionResult:
    """Extract VBA for one database using the given adapter.

    Uses DirectAdapter by default, with FolderAdapter fallback.
    Never sends code to Bedrock; that is the caller's responsibility.
    """
    if adapter is None:
        adapter = DirectAdapter()

    stem = db_path.stem
    output_dir = vba_exports_dir / stem
    return adapter.extract(db_path, output_dir, timeout_s)
