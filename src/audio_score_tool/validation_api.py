from __future__ import annotations

import asyncio
import errno
import math
import os
import stat
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import token_hex
from urllib.parse import urlparse

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator
from starlette.datastructures import MutableHeaders

from .audio_symbol_validation import AudioSymbolValidationError, validate_audio_symbol
from .lead_audio_validation import validate_lead_audio
from .paths import song_assets_dir
from .runtime_settings import runtime_settings
from .score_validation import deterministic_validate, llm_validate
from .settings_store import SettingsStore
from .song_store_v2 import SongStoreV2
from .visual_validation import VisualValidationError, validate_omr_visual

router = APIRouter(tags=["score-validation"])
_store = SettingsStore()
_songs = SongStoreV2()

_AUDIO_MEDIA_TYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".flac": "audio/flac",
                      ".m4a": "audio/mp4", ".mp4": "audio/mp4", ".aac": "audio/aac",
                      ".ogg": "audio/ogg", ".opus": "audio/ogg", ".webm": "audio/webm",
                      ".audio": "application/octet-stream"}

_DEFAULT_BASE_URL = "http://127.0.0.1:11434/v1"
_DEFAULT_MODEL = "qwen3.5:9b"
_DEFAULT_VISION_MODEL = "qwen2.5vl:7b"


def _validated_base_url(value: str) -> str:
    value = value.strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("base_url must be an http(s) URL")
    if parsed.scheme == "http" and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("non-local LLM endpoints must use https")
    return value


class ValidationSettingsPayload(BaseModel):
    enabled: bool = False
    base_url: str = Field(default=_DEFAULT_BASE_URL, max_length=500)
    model: str = Field(default=_DEFAULT_MODEL, min_length=1, max_length=200)
    api_key_env: str | None = Field(default=None, max_length=100)
    visual_enabled: bool = False
    visual_model: str = Field(default=_DEFAULT_VISION_MODEL, min_length=1, max_length=200)
    visual_max_pages: int = Field(default=4, ge=1, le=8)
    audio_enabled: bool = False
    audio_threshold: float = Field(default=0.42, ge=0.1, le=0.9)
    validation_soundfont: str | None = Field(default=None, max_length=1000)
    ffmpeg_cmd: str | None = Field(default=None, max_length=1000)
    fluidsynth_cmd: str | None = Field(default=None, max_length=1000)

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return _validated_base_url(value)


class ValidateRequest(BaseModel):
    use_llm: bool | None = None
    use_visual: bool | None = None
    use_audio: bool | None = None


def _bool_setting(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _settings() -> dict:
    saved = _store.read()
    runtime = runtime_settings(store=_store)
    try:
        visual_max_pages = max(1, min(8, int(saved.get("visual_validation_max_pages") or "4")))
    except ValueError:
        visual_max_pages = 4
    try:
        audio_threshold = max(0.1, min(0.9, float(saved.get("audio_validation_threshold") or "0.42")))
    except ValueError:
        audio_threshold = 0.42

    configured_base = str(saved.get("llm_validation_base_url") or _DEFAULT_BASE_URL)
    configuration_warning = None
    try:
        base_url = _validated_base_url(configured_base)
        endpoint_safe = True
    except ValueError as exc:
        # Treat settings.json as untrusted input too. A stale/manual remote HTTP value
        # must not bypass the same policy enforced by the settings API.
        base_url = _DEFAULT_BASE_URL
        endpoint_safe = False
        configuration_warning = f"저장된 LLM endpoint를 비활성화했습니다: {exc}"

    return {
        "enabled": _bool_setting(saved.get("llm_validation_enabled"), False) and endpoint_safe,
        "base_url": base_url,
        "model": str(saved.get("llm_validation_model") or _DEFAULT_MODEL)[:200],
        "api_key_env": str(saved.get("llm_validation_api_key_env") or "")[:100] or None,
        "llm_required": False,
        "llm_transport": "openai_compatible_api",
        "remote_api_supported": True,
        "visual_enabled": _bool_setting(saved.get("visual_validation_enabled"), False) and endpoint_safe,
        "visual_model": str(saved.get("visual_validation_model") or _DEFAULT_VISION_MODEL)[:200],
        "visual_max_pages": visual_max_pages,
        "audio_enabled": _bool_setting(saved.get("audio_validation_enabled"), False),
        "audio_threshold": audio_threshold,
        "validation_soundfont": saved.get("validation_soundfont") or None,
        "ffmpeg_cmd": saved.get("ffmpeg_cmd") or runtime.ffmpeg_cmd,
        "fluidsynth_cmd": saved.get("fluidsynth_cmd") or runtime.fluidsynth_cmd,
        "configuration_warning": configuration_warning,
        "audio_tools": {
            "soundfont_configured": bool(runtime.validation_soundfont and runtime.validation_soundfont.is_file()),
        },
    }


def _analysis_context(song_id: str) -> dict:
    result = {}
    for kind in ("automatic_chords", "lyric_alignment"):
        value = _songs.analysis(song_id, kind)
        if value is not None:
            result[kind] = value
    transcript = _songs.analysis(song_id, "lyrics_transcript")
    if transcript is not None:
        if isinstance(transcript, dict) and isinstance(transcript.get("segments"), list):
            result["lyrics_transcript_sample"] = {
                **{key: value for key, value in transcript.items() if key != "segments"},
                "segments": transcript["segments"][:12],
            }
        else:
            result["lyrics_transcript_sample"] = transcript
    return result


def _source_audio(song_id: str) -> Path | None:
    root = song_assets_dir() / song_id
    if root.is_symlink() or root.resolve().parent != song_assets_dir().resolve():
        return None
    candidates = [p for p in root.glob("original-audio.*") if p.suffix.lower() in _AUDIO_MEDIA_TYPES]
    if len(candidates) != 1:
        return None
    candidate = candidates[0]
    return candidate if (not candidate.is_symlink() and candidate.is_file()
                         and candidate.resolve().parent == root.resolve()) else None


def _open_source(path: Path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    else:
        fd = _open_windows_source(path)
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _open_windows_source(path: Path):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = create(str(path), 0x80000000, 7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    return fd


async def _joined_worker(func, *args):
    worker = asyncio.create_task(anyio.to_thread.run_sync(func, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if worker.done() and not worker.cancelled():
                worker.exception()
        raise


@asynccontextmanager
async def _source_reader(path):
    await anyio.lowlevel.checkpoint()
    with _open_source(path) as reader:
        yield reader


class _SourceAudioResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        # A server-owned pathsend can outlive the request-scoped snapshot.
        scope = {**scope, "extensions": {k: v for k, v in scope.get("extensions", {}).items()
                                         if k != "http.response.pathsend"}}
        await super().__call__(scope, receive, send)

    # Adapted from Starlette FileResponse (BSD-3-Clause; see NOTICE) for owned file I/O.
    async def _handle_simple(self, send, send_header_only, send_pathsend):
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        async with _source_reader(self.path) as reader:
            more = True
            while more:
                chunk = await _joined_worker(reader.read, self.chunk_size)
                more = len(chunk) == self.chunk_size
                await send({"type": "http.response.body", "body": chunk, "more_body": more})

    async def _handle_single_range(self, send, start, end, file_size, send_header_only):
        headers = MutableHeaders(raw=list(self.raw_headers))
        headers["content-range"] = f"bytes {start}-{end - 1}/{file_size}"
        headers["content-length"] = str(end - start)
        await send({"type": "http.response.start", "status": 206, "headers": headers.raw})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        async with _source_reader(self.path) as reader:
            await _joined_worker(reader.seek, start)
            more = True
            while more:
                chunk = await _joined_worker(reader.read, min(self.chunk_size, end - start))
                start += len(chunk)
                more = len(chunk) == self.chunk_size and start < end
                await send({"type": "http.response.body", "body": chunk, "more_body": more})

    async def _handle_multiple_ranges(self, send, ranges, file_size, send_header_only):
        boundary = token_hex(13)
        length, header = self.generate_multipart(ranges, boundary, file_size, self.headers["content-type"])
        headers = MutableHeaders(raw=list(self.raw_headers))
        headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
        headers["content-length"] = str(length)
        await send({"type": "http.response.start", "status": 206, "headers": headers.raw})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        async with _source_reader(self.path) as reader:
            for start, end in ranges:
                await send({"type": "http.response.body", "body": header(start, end), "more_body": True})
                await _joined_worker(reader.seek, start)
                while start < end:
                    chunk = await _joined_worker(reader.read, min(self.chunk_size, end - start))
                    start += len(chunk)
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b"\r\n", "more_body": True})
            await send({"type": "http.response.body", "body": f"--{boundary}--".encode("latin-1"), "more_body": False})


def _snapshot_source(source: Path, destination: Path) -> os.stat_result:
    original = source.lstat()
    if not stat.S_ISREG(original.st_mode):
        raise FileNotFoundError(source)
    try:
        os.link(source, destination, follow_symlinks=False)
    except OSError as exc:
        if exc.errno not in {errno.EXDEV, errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EPERM, errno.EACCES}:
            raise
        with _open_source(source) as src:
            opened = os.fstat(src.fileno())
            if (not stat.S_ISREG(opened.st_mode)
                    or (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                        original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns)):
                raise FileNotFoundError(source)
            with destination.open("xb") as dst:
                remaining = original.st_size
                while remaining:
                    chunk = src.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise OSError("Source audio changed while copying")
                    dst.write(chunk)
                    remaining -= len(chunk)
                if src.read(1):
                    raise OSError("Source audio changed while copying")
            after = os.fstat(src.fileno())
            if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns
            ) or opened.st_size != original.st_size:
                raise OSError("Source audio changed while copying")
    else:
        linked = destination.lstat()
        if (not stat.S_ISREG(linked.st_mode)
                or (linked.st_dev, linked.st_ino) != (original.st_dev, original.st_ino)):
            raise FileNotFoundError(source)
    return original


async def _source_audio_snapshot(song_id: str, expected_revision: int = Query(..., ge=1)):
    song = _songs.get(song_id)
    if not song:
        raise HTTPException(404, "Song not found")
    if song["revision"] != expected_revision:
        raise HTTPException(409, "Song revision changed")
    source = _source_audio(song_id)
    if source is None:
        raise HTTPException(404, "Original audio not found")
    media_type = _AUDIO_MEDIA_TYPES[source.suffix.lower()]
    with tempfile.TemporaryDirectory(prefix=".source-audio-", dir=song_assets_dir()) as folder:
        snapshot = Path(folder) / "audio"
        try:
            original = await _joined_worker(_snapshot_source, source, snapshot)
        except FileNotFoundError as exc:
            raise HTTPException(404, "Original audio not found") from exc
        yield snapshot, original, media_type


@router.get("/api/songs/{song_id}/source-audio")
def get_source_audio(snapshot=Depends(_source_audio_snapshot, scope="request")) -> FileResponse:
    path, original, media_type = snapshot
    return _SourceAudioResponse(path, stat_result=original, media_type=media_type,
                                headers={"Cache-Control": "private, no-store"})


@router.get("/api/validation/settings")
def get_validation_settings() -> dict:
    return _settings()


@router.put("/api/validation/settings")
def update_validation_settings(payload: ValidationSettingsPayload) -> dict:
    _store.update(
        {
            "llm_validation_enabled": payload.enabled,
            "llm_validation_base_url": payload.base_url,
            "llm_validation_model": payload.model,
            "llm_validation_api_key_env": payload.api_key_env,
            "visual_validation_enabled": payload.visual_enabled,
            "visual_validation_model": payload.visual_model,
            "visual_validation_max_pages": payload.visual_max_pages,
            "audio_validation_enabled": payload.audio_enabled,
            "audio_validation_threshold": payload.audio_threshold,
            "validation_soundfont": payload.validation_soundfont,
            "ffmpeg_cmd": payload.ffmpeg_cmd,
            "fluidsynth_cmd": payload.fluidsynth_cmd,
        }
    )
    return get_validation_settings()


@router.post("/api/songs/{song_id}/validate")
def validate_song(song_id: str, payload: ValidateRequest | None = None) -> dict:
    song = _songs.get(song_id)
    if not song:
        raise HTTPException(404, "Song not found")
    try:
        xml_text = _songs.score_xml(song_id)
        deterministic = deterministic_validate(xml_text)
    except Exception as exc:
        raise HTTPException(422, f"Could not validate MusicXML: {exc}") from exc

    settings = _settings()
    use_llm = payload.use_llm if payload and payload.use_llm is not None else settings["enabled"]
    use_visual = payload.use_visual if payload and payload.use_visual is not None else settings["visual_enabled"]
    use_audio = payload.use_audio if payload and payload.use_audio is not None else settings["audio_enabled"]

    # Explicit request flags cannot override an unsafe persisted endpoint. This keeps
    # malformed legacy settings from turning into a remote plaintext API call.
    if settings["configuration_warning"]:
        if use_llm:
            use_llm = False
        if use_visual:
            use_visual = False

    llm_report = None
    llm_skipped = settings["configuration_warning"] if (payload and payload.use_llm) else None
    if use_llm:
        try:
            llm_report = llm_validate(
                deterministic_report=deterministic,
                analyses=_analysis_context(song_id),
                base_url=str(settings["base_url"]),
                model=str(settings["model"]),
                api_key_env=str(settings["api_key_env"]) if settings["api_key_env"] else None,
            )
        except RuntimeError as exc:
            llm_skipped = str(exc)

    visual_report = None
    visual_skipped = settings["configuration_warning"] if (payload and payload.use_visual) else None
    if use_visual:
        try:
            visual_report = validate_omr_visual(
                song_id=song_id,
                xml_text=xml_text,
                base_url=str(settings["base_url"]),
                model=str(settings["visual_model"]),
                api_key_env=str(settings["api_key_env"]) if settings["api_key_env"] else None,
                max_pages=int(settings["visual_max_pages"]),
            )
        except VisualValidationError as exc:
            visual_skipped = str(exc)

    audio_report = None
    audio_skipped = None
    acoustic_report = None
    acoustic_skipped = None
    if use_audio:
        source_audio = _source_audio(song_id)
        runtime = runtime_settings(store=_store)
        mode = (_songs.analysis(song_id, "score_request") or {}).get("score_mode")
        structure = _songs.analysis(song_id, "music_structure")
        if source_audio is None:
            acoustic_skipped = "보존된 원본 음원이 없습니다."
        elif mode not in {"lead_sheet", "guitar_vocal"}:
            acoustic_skipped = "보컬·코드 독립 대조는 보컬 파트가 식별된 악보에 적용합니다."
        elif not isinstance(structure, dict) or type(structure.get("trimmed")) is not bool:
            acoustic_skipped = "원음과 악보의 시작 시각 근거가 없어 독립 대조를 건너뜁니다."
        else:
            try:
                origin = float(structure["music_start_seconds"]) if structure["trimmed"] else 0.0
                if not math.isfinite(origin) or origin < 0:
                    raise ValueError("Invalid audio origin")
                evidence = _songs.analysis(song_id, "model_evidence") or {}
                fixed_tiny = (isinstance(evidence, dict) and isinstance(evidence.get("selection"), dict)
                              and evidence["selection"].get("transcription_engine") == "vocal_lead_v1")
                acoustic_report = validate_lead_audio(source_audio=source_audio, xml_text=xml_text,
                                                       settings=runtime, origin_seconds=origin,
                                                       fixed_tiny=fixed_tiny)
            except (AudioSymbolValidationError, KeyError, TypeError, ValueError) as exc:
                acoustic_skipped = str(exc)
        if source_audio is None:
            audio_skipped = "보존된 원본 음원이 없습니다. 기존 곡은 다시 채보하면 이후 audio-symbol 검증이 가능합니다."
        elif runtime.validation_soundfont is None:
            audio_skipped = "audio-symbol 검증용 SoundFont(.sf2/.sf3)를 설정하세요."
        else:
            try:
                audio_report = validate_audio_symbol(
                    source_audio=source_audio,
                    xml_text=xml_text,
                    working_musicxml=_songs.checkout_current(song_id),
                    ffmpeg_cmd=runtime.ffmpeg_cmd,
                    fluidsynth_cmd=runtime.fluidsynth_cmd,
                    soundfont_path=runtime.validation_soundfont,
                    threshold=float(settings["audio_threshold"]),
                )
            except AudioSymbolValidationError as exc:
                audio_skipped = str(exc)

    deterministic_issues = list(deterministic["issues"])
    advisory_issues = [
        *((llm_report or {}).get("issues", [])),
        *((visual_report or {}).get("issues", [])),
        *((audio_report or {}).get("issues", [])),
        *((acoustic_report or {}).get("issues", [])),
    ]
    combined_issues = [*deterministic_issues, *advisory_issues]
    review_required = any(
        issue.get("severity") in {"error", "warning"}
        for issue in advisory_issues
    )

    result = {
        "song_id": song_id,
        "revision": song.get("revision", 1),
        "ok": deterministic["ok"],
        "review_required": review_required,
        "advisory_issue_count": sum(
            1 for issue in advisory_issues if issue.get("severity") in {"error", "warning"}
        ),
        "deterministic": deterministic,
        "llm": llm_report,
        "llm_skipped": llm_skipped,
        "visual": visual_report,
        "visual_skipped": visual_skipped,
        "audio": audio_report,
        "audio_skipped": audio_skipped,
        "acoustic": acoustic_report,
        "acoustic_skipped": acoustic_skipped,
        "issues": combined_issues,
        "policy": {
            "llm_required": False,
            "llm_is_advisory": True,
            "llm_api_transport": "openai_compatible",
            "visual_is_advisory": True,
            "audio_symbol_is_evidence": True,
            "optional_critics_can_set_ok_false": False,
            "auto_edit": False,
            "omr_visual_compare_uses_original_score_evidence": True,
            "audio_compare_uses_original_audio_evidence": True,
            "vocal_compare_is_octave_sensitive": True,
            "persisted_endpoint_revalidated": True,
        },
    }
    _songs.set_analysis(song_id, "validation_report", result)
    if visual_report:
        _songs.set_analysis(song_id, "omr_visual_validation", visual_report)
    if audio_report:
        _songs.set_analysis(song_id, "audio_symbol_validation", audio_report)
    if acoustic_report:
        _songs.set_analysis(song_id, "acoustic_validation", acoustic_report)
    return result


@router.get("/api/songs/{song_id}/validation")
def get_last_validation(song_id: str) -> dict:
    if not _songs.get(song_id):
        raise HTTPException(404, "Song not found")
    report = _songs.analysis(song_id, "validation_report")
    return {"report": report}
