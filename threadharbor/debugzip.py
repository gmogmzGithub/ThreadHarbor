from __future__ import annotations

import zipfile
from pathlib import Path


class DebugZipError(RuntimeError):
    pass


def _zip_member_is_symlink(info: zipfile.ZipInfo) -> bool:
    return ((info.external_attr >> 16) & 0o170000) == 0o120000


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> list[Path]:
    resolved_dest = dest_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    try:
        with zipfile.ZipFile(zip_path) as archive:
            for info in archive.infolist():
                if _zip_member_is_symlink(info):
                    raise DebugZipError(f"Refusing to extract symlink from debug zip: {info.filename}")
                member_target = (dest_dir / info.filename).resolve()
                if member_target != resolved_dest and resolved_dest not in member_target.parents:
                    raise DebugZipError(f"Refusing to extract path outside target directory: {info.filename}")
            archive.extractall(dest_dir)
            for info in archive.infolist():
                if info.is_dir():
                    continue
                extracted.append((dest_dir / info.filename).resolve())
    except zipfile.BadZipFile as exc:
        raise DebugZipError(f"Debug log file is not a valid zip: {zip_path}") from exc
    return extracted


def extraction_dir_for(debug_logs_dir: Path, channel_id: str, root_ts: str, file_id: str) -> Path:
    return debug_logs_dir / channel_id / root_ts.replace(".", "_") / file_id


def summarize_extraction(extracted: list[Path], base: Path, *, limit: int = 50) -> str:
    lines: list[str] = []
    for path in extracted[:limit]:
        try:
            rel = path.relative_to(base)
        except ValueError:
            rel = path
        size = path.stat().st_size if path.exists() and path.is_file() else 0
        lines.append(f"- {rel} ({size} bytes)")
    remaining = len(extracted) - limit
    if remaining > 0:
        lines.append(f"... and {remaining} more file(s)")
    return "\n".join(lines) if lines else "No files extracted."
