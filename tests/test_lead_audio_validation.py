from pathlib import Path

import numpy as np
import pytest
from music21 import harmony, note, stream, tempo

from audio_score_tool import lead_audio_validation as lead
from audio_score_tool import validation_api as api
from audio_score_tool.config import Settings
from audio_score_tool.settings_store import SettingsStore
from audio_score_tool.song_store_v2 import SongStoreV2


def score_xml(pitch="A5", chord="A"):
    score = stream.Score()
    part = stream.Part()
    part.partName = "Voice"
    part.insert(0, tempo.MetronomeMark(number=120))
    part.insert(0, harmony.ChordSymbol(chord))
    part.insert(0, note.Note(pitch, quarterLength=4))
    score.insert(0, part)
    return str(score.write("musicxml"))


def test_separate_melody_and_chord_evidence_use_actual_current_score(tmp_path, monkeypatch):
    xml = Path(score_xml()).read_text()
    times = np.arange(100) * 0.02
    monkeypatch.setattr(lead, "vocal_pitch_track", lambda *_a, **_k: (times, np.full(100, 69.0)))
    monkeypatch.setattr(lead, "_decode_to_wav", lambda source, target, cmd: target)
    # Original backing evidence is C minor; score A major should be flagged.
    chroma = np.zeros((12, 100))
    chroma[[0, 3, 7]] = 1 / np.sqrt(3)
    monkeypatch.setattr(lead, "_read_pcm16", lambda _path: (np.ones(22050), 22050))
    monkeypatch.setattr(lead, "_chroma", lambda *_a: chroma)
    report = lead.compare_lead_stems(vocal_audio=tmp_path / "vocals.wav",
                                    backing_audio=tmp_path / "backing.wav", xml_text=xml,
                                    ffmpeg_cmd="ffmpeg")
    assert report["melody"]["octave_suspects"] == 1
    assert report["chords"]["spectral_warnings"] == 1
    assert {x["source"] for x in report["issues"]} == {"vocal_acoustic", "chord_acoustic"}
    assert report["policy"]["auto_edit"] is False
    corrected = Path(score_xml("A4", "Cm")).read_text()
    report = lead.compare_lead_stems(vocal_audio=tmp_path / "vocals.wav",
                                    backing_audio=tmp_path / "backing.wav", xml_text=corrected,
                                    ffmpeg_cmd="ffmpeg")
    assert report["melody"]["consistent_notes"] == 1
    assert report["issues"] == []
    assert report["chords"]["wcsr"] is None


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    store = SongStoreV2(path=tmp_path / "db.sqlite", cache_root=tmp_path / "cache",
                        asset_root=tmp_path / "assets", export_root=tmp_path / "exports")
    xml_path = Path(score_xml())
    assert store.sync_completed_jobs([{"job_id": "test", "kind": "transcription", "status": "done",
                                       "filename": "test.wav", "score_mode": "lead_sheet",
                                       "result": {"musicxml": str(xml_path)}}]) == 1
    owner = store.asset_root / "test"
    owner.mkdir(exist_ok=True)
    (owner / "original-audio.wav").write_bytes(b"owned original")
    store.set_analysis("test", "music_structure", {"trimmed": True, "music_start_seconds": 3.0})
    monkeypatch.setattr(api, "_songs", store)
    monkeypatch.setattr(api, "_store", SettingsStore(tmp_path / "settings.json"))
    monkeypatch.setattr(api, "song_assets_dir", lambda: store.asset_root)
    monkeypatch.setattr(api, "runtime_settings", lambda **_k: Settings(validation_soundfont=None))
    return store


def test_product_validation_runs_without_soundfont_and_preserves_manual_edits(workspace, monkeypatch):
    store = workspace
    edit = store.checkout_current("test")
    edit.write_text(Path(score_xml("A4")).read_text())
    store.commit_edit_from_path("test", edit)
    before = store.score_xml("test")
    seen = []
    def compare(**kwargs):
        seen.append(kwargs)
        return {"issues": [{"source": "vocal_acoustic", "severity": "warning",
                             "category": "octave discrepancy", "message": "Review original"}]}
    monkeypatch.setattr(api, "validate_lead_audio", compare)
    report = api.validate_song("test", api.ValidateRequest(use_audio=True))
    assert len(seen) == 1
    assert seen[0]["origin_seconds"] == 3
    assert seen[0]["xml_text"] == before
    assert report["audio"] is None and "SoundFont" in report["audio_skipped"]
    assert report["review_required"] is True
    assert store.score_xml("test") == before
    assert store.get("test")["revision"] == 2
    assert store.analysis("test", "acoustic_validation") == report["acoustic"]


@pytest.mark.parametrize("structure", [None, {"trimmed": "false"}, {"trimmed": True, "music_start_seconds": float("nan")}])
def test_unknown_or_invalid_audio_clock_is_abstention_not_correctness(workspace, monkeypatch, structure):
    store = workspace
    store.set_analysis("test", "music_structure", structure)
    monkeypatch.setattr(api, "validate_lead_audio", lambda **_k: pytest.fail("Unknown clock"))
    report = api.validate_song("test", api.ValidateRequest(use_audio=True))
    assert report["acoustic"] is None
    assert report["acoustic_skipped"]


def test_missing_separator_is_reported_as_unmeasured_not_success():
    from audio_score_tool.audio_symbol_validation import AudioSymbolValidationError

    with pytest.raises(AudioSymbolValidationError, match="Demucs"):
        lead.validate_lead_audio(source_audio=Path("input.wav"), xml_text="",
                                  settings=Settings(demucs_cmd="definitely-missing-demucs"))


@pytest.mark.parametrize("saved,current,expected", [
    ("vocal_lead_v1", "sheetsage2", True), ("sheetsage2", "vocal_lead_v1", False),
])
def test_saved_engine_routes_pitch_after_job_removal(workspace, monkeypatch, tmp_path, saved, current, expected):
    workspace.set_analysis('test', 'model_evidence', {'selection': {'transcription_engine': saved}})
    job = tmp_path / 'jobs/test'
    job.mkdir(parents=True)
    import shutil
    shutil.rmtree(job)
    monkeypatch.setattr(api, 'runtime_settings', lambda **_k: Settings(transcription_engine=current))
    seen = []
    monkeypatch.setattr(api, 'validate_lead_audio', lambda **kwargs: seen.append(kwargs) or {'issues': []})
    api.validate_song('test', api.ValidateRequest(use_audio=True))
    assert not job.exists() and seen[0]['fixed_tiny'] is expected


def test_fixed_tiny_track_is_used_without_yin_reestimation(tmp_path, monkeypatch):
    monkeypatch.setattr(lead, 'vocal_pitch_track', lambda *_a, **_k: pytest.fail('unexpected YIN'))
    monkeypatch.setattr(lead, '_decode_to_wav', lambda source, target, cmd: target)
    monkeypatch.setattr(lead, '_read_pcm16', lambda _path: (np.ones(22050), 22050))
    monkeypatch.setattr(lead, '_chroma', lambda *_a: np.zeros((12, 100)))
    track = (np.arange(100) * .02, np.full(100, 69.0))
    report = lead.compare_lead_stems(vocal_audio=tmp_path / 'v.wav', backing_audio=tmp_path / 'b.wav',
                                    xml_text=Path(score_xml('A4')).read_text(), ffmpeg_cmd='ffmpeg',
                                    pitch_track=track, pitch_receipt={'model': 'tiny'})
    assert report['provider'] == 'separated_waveform_torchcrepe_tiny_chroma_v1'
    assert report['melody']['consistent_notes'] == 1
    assert report['pitch_provenance']['model'] == 'tiny'


def test_missing_fixed_tiny_is_error_without_yin_fallback(tmp_path, monkeypatch):
    from audio_score_tool.audio_symbol_validation import AudioSymbolValidationError

    monkeypatch.setattr(lead, 'demucs_ready', lambda _settings: True)
    monkeypatch.setattr(lead, 'prepare_demucs_audio', lambda _source, target, **_k: target)
    monkeypatch.setattr(lead, 'run_command', lambda *_a, **_k: None)
    monkeypatch.setattr(lead, '_stem', lambda root, name: root / f'{name}.wav')
    def missing(*_args, **_kwargs):
        raise ValueError('Tiny runtime unavailable')
    monkeypatch.setattr(lead, 'fixed_tiny_pitch_track', missing)
    monkeypatch.setattr(lead, 'vocal_pitch_track', lambda *_a, **_k: pytest.fail('unexpected YIN'))
    with pytest.raises(AudioSymbolValidationError, match='Tiny runtime unavailable'):
        lead.validate_lead_audio(source_audio=tmp_path / 'source.wav', xml_text='',
                                 settings=Settings(), fixed_tiny=True)


def test_no_chord_ends_previous_harmony_interval(tmp_path, monkeypatch):
    score = stream.Score()
    part = stream.Part()
    part.partName = 'Voice'
    part.insert(0, tempo.MetronomeMark(number=120))
    part.insert(0, harmony.ChordSymbol('A'))
    part.insert(2, harmony.NoChord())
    part.insert(0, note.Note('A4', quarterLength=4))
    score.insert(0, part)
    xml = Path(score.write('musicxml')).read_text()
    monkeypatch.setattr(lead, 'vocal_pitch_track', lambda *_a, **_k: (np.arange(100)*.02, np.full(100, 69.)))
    monkeypatch.setattr(lead, '_decode_to_wav', lambda source, target, cmd: target)
    monkeypatch.setattr(lead, '_read_pcm16', lambda _path: (np.ones(22050*3), 22050))
    chroma = np.zeros((12, 60))
    chroma[[9, 1, 4], :20] = 1 / np.sqrt(3)
    chroma[[0, 3, 7], 20:] = 1 / np.sqrt(3)
    monkeypatch.setattr(lead, '_chroma', lambda *_a: chroma)
    report = lead.compare_lead_stems(vocal_audio=tmp_path/'v.wav', backing_audio=tmp_path/'b.wav',
                                     xml_text=xml, ffmpeg_cmd='ffmpeg')
    assert report['chords']['compared_intervals'] == 1
    assert report['chords']['spectral_warnings'] == 0


def test_source_audio_http_is_authenticated_ranged_and_read_only(workspace, monkeypatch):
    import io
    import wave

    from fastapi.testclient import TestClient

    from audio_score_tool.api import app

    store = workspace
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b'\x00\x00' * 80)
    audio = buffer.getvalue()
    path = store.asset_root / 'test/original-audio.wav'
    path.write_bytes(audio)
    before = (store.score_xml('test'), store.get('test')['revision'], store.analysis('test', 'music_structure'))
    monkeypatch.setenv('AST_API_TOKEN', 'owned-test-token')
    client = TestClient(app)
    url = '/api/songs/test/source-audio?expected_revision=1'
    assert client.get(url).status_code == 401
    headers = {'X-AudioScore-Token': 'owned-test-token'}
    response = client.get(url, headers=headers)
    assert response.status_code == 200 and response.content == audio
    assert response.headers['content-type'] == 'audio/wav'
    assert response.headers['cache-control'] == 'private, no-store'
    partial = client.get(url, headers={**headers, 'Range': 'bytes=4-11'})
    assert partial.status_code == 206 and partial.content == audio[4:12]
    assert partial.headers['content-range'] == f'bytes 4-11/{len(audio)}'
    assert client.get('/api/songs/test/source-audio?expected_revision=2', headers=headers).status_code == 409
    assert client.get('/api/songs/missing/source-audio?expected_revision=1', headers=headers).status_code == 404
    assert client.get('/api/songs/test/source-audio', headers=headers).status_code == 422
    assert client.get('/api/songs/test/source-audio?expected_revision=0', headers=headers).status_code == 422
    assert (store.score_xml('test'), store.get('test')['revision'], store.analysis('test', 'music_structure')) == before


def test_source_audio_http_rejects_missing_symlink_and_ambiguous(workspace, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from audio_score_tool.api import app

    monkeypatch.delenv('AST_API_TOKEN', raising=False)
    client = TestClient(app)
    owner = workspace.asset_root / 'test'
    path = owner / 'original-audio.wav'
    url = '/api/songs/test/source-audio?expected_revision=1'
    (owner / 'original-audio.mp3').write_bytes(b'second')
    assert client.get(url).status_code == 404
    (owner / 'original-audio.mp3').unlink()
    path.unlink()
    assert client.get(url).status_code == 404
    outside = tmp_path / 'outside.wav'
    outside.write_bytes(b'external')
    path.symlink_to(outside)
    assert client.get(url).status_code == 404
    (owner / 'original-audio.mp3').write_bytes(b'second')
    assert client.get(url).status_code == 404


def test_source_audio_does_not_serve_partial_copy(workspace, tmp_path, monkeypatch):
    import io
    import shutil
    import wave
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from fastapi.testclient import TestClient

    from audio_score_tool import song_store_v2
    from audio_score_tool.api import app

    owner = workspace.asset_root / 'test'
    (owner / 'original-audio.wav').unlink()
    jobs = tmp_path / 'jobs'
    source = jobs / 'test/input.wav'
    source.parent.mkdir(parents=True)
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b'\x00\x00' * 800)
    source.write_bytes(buffer.getvalue())
    monkeypatch.setattr(song_store_v2, 'jobs_dir', lambda: jobs)
    real_copy = shutil.copyfileobj
    started, release = Event(), Event()

    def paused_copy(src, dst, *args, **kwargs):
        if str(dst.name).endswith('.copying'):
            dst.write(src.read(56))
            dst.flush()
            started.set()
            assert release.wait(10)
        return real_copy(src, dst, *args, **kwargs)

    monkeypatch.setattr(song_store_v2.shutil, 'copyfileobj', paused_copy)
    client = TestClient(app)
    url = '/api/songs/test/source-audio?expected_revision=1'
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(workspace._preserve_original_audio, 'test')
        assert started.wait(10)
        try:
            assert client.get(url).status_code == 404
        finally:
            release.set()
        assert pending.result(timeout=10) is not None
    response = client.get(url)
    assert response.status_code == 200 and response.content == source.read_bytes()
    assert response.headers['content-type'] == 'audio/wav'


@pytest.mark.parametrize('range_header', [None, 'bytes=4-11'])
def test_source_audio_in_flight_survives_authenticated_song_delete(workspace, monkeypatch, tmp_path, range_header):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    import anyio
    from fastapi.testclient import TestClient

    from audio_score_tool import song_delete_api
    from audio_score_tool.api import app
    from audio_score_tool.song_tombstones import SongTombstoneStore

    store = workspace
    path = store.asset_root / 'test/original-audio.wav'
    audio = b'0123456789abcdefghijklmnopqrstuvwxyz'
    path.write_bytes(audio)
    monkeypatch.setenv('AST_API_TOKEN', 'owned-test-token')
    monkeypatch.setattr(song_delete_api, '_song_store', store)
    monkeypatch.setattr(song_delete_api, '_tombstones', SongTombstoneStore(tmp_path / 'tombstones.sqlite'))
    monkeypatch.setattr(song_delete_api, '_require_song', lambda song_id: store.get(song_id))
    client = TestClient(app)
    auth = {'X-AudioScore-Token': 'owned-test-token'}
    headers = {**auth, **({'Range': range_header} if range_header else {})}
    url = '/api/songs/test/source-audio?expected_revision=1'
    expected = client.get(url, headers=headers)
    assert expected.status_code == (206 if range_header else 200)
    entered, release = Event(), Event()
    from contextlib import asynccontextmanager
    original_open = api._source_reader
    @asynccontextmanager
    async def paused_open(file):
        entered.set()
        assert await anyio.to_thread.run_sync(release.wait, 10)
        async with original_open(file) as reader:
            yield reader
    monkeypatch.setattr(api, '_source_reader', paused_open)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.get, url, headers=headers)
        assert entered.wait(10)
        try:
            deleted = client.delete('/api/songs/test', headers=auth)
            assert deleted.status_code == 200, deleted.text
            assert not path.exists()
        finally:
            release.set()
        actual = pending.result(timeout=10)
    assert actual.status_code == expected.status_code
    assert actual.content == expected.content == (audio[4:12] if range_header else audio)
    for header in ('content-type', 'content-length', 'etag', 'last-modified', 'accept-ranges', 'cache-control'):
        assert actual.headers[header] == expected.headers[header]
    if range_header:
        assert actual.headers['content-range'] == expected.headers['content-range']
    assert client.get(url, headers=auth).status_code == 404
    assert not list(store.asset_root.glob('.source-audio-*'))


@pytest.mark.parametrize('link_error', ['EXDEV', 'EPERM', 'EACCES'])
def test_source_audio_cross_device_copy_preserves_range_validators_and_cleans_errors(workspace, monkeypatch, link_error):
    import errno

    from fastapi.testclient import TestClient

    from audio_score_tool.api import app

    client = TestClient(app)
    url = '/api/songs/test/source-audio?expected_revision=1'
    original = client.get(url)
    assert original.status_code == 200
    def cross_device(*args, **kwargs):
        raise OSError(getattr(errno, link_error), 'link unavailable')
    monkeypatch.setattr(api.os, 'link', cross_device)
    copied = client.get(url, headers={'Range': 'bytes=1-4', 'If-Range': original.headers['etag']})
    assert copied.status_code == 206 and copied.content == original.content[1:5]
    assert copied.headers['etag'] == original.headers['etag']
    assert copied.headers['last-modified'] == original.headers['last-modified']
    assert copied.headers['content-range'] == f'bytes 1-4/{len(original.content)}'
    assert client.get(url, headers={'Range': 'bytes=1-4', 'If-Range': '"other"'}).content == original.content
    assert client.get(url, headers={'Range': 'bytes=999-1000'}).status_code == 416
    assert client.get(url, headers={'Range': 'bytes=invalid'}).status_code == 400
    assert client.head(url).status_code == 405
    assert not list(workspace.asset_root.glob('.source-audio-*'))


def test_source_audio_disables_pathsend_and_cleans_on_cancel(workspace, monkeypatch):
    import anyio
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(api.router)
    scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'GET',
             'scheme': 'http', 'path': '/api/songs/test/source-audio',
             'raw_path': b'/api/songs/test/source-audio', 'query_string': b'expected_revision=1',
             'root_path': '', 'headers': [], 'client': ('test', 1), 'server': ('test', 80),
             'extensions': {'http.response.pathsend': {}}}
    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}
    async def check(cancel):
        messages = []
        async def send(message):
            messages.append(message)
            if cancel and message['type'] == 'http.response.start':
                raise anyio.get_cancelled_exc_class()()
        if cancel:
            with pytest.raises(anyio.get_cancelled_exc_class()):
                await app(scope, receive, send)
        else:
            await app(scope, receive, send)
            assert not any(message['type'] == 'http.response.pathsend' for message in messages)
            assert b''.join(message.get('body', b'') for message in messages) == b'owned original'
        assert not list(workspace.asset_root.glob('.source-audio-*'))
    anyio.run(check, False)
    anyio.run(check, True)
    async def cancel_before_response(*args):
        raise anyio.get_cancelled_exc_class()()
    monkeypatch.setattr(api._SourceAudioResponse, '__call__', cancel_before_response)
    anyio.run(check, True)


@pytest.mark.parametrize('cancel_kind', ['scope', 'native', 'delete'])
def test_source_snapshot_worker_keeps_http_responsive_and_cleans_after_cancellation(workspace, monkeypatch, tmp_path, cancel_kind):
    import asyncio
    import errno
    from threading import Event

    import anyio
    import httpx
    from fastapi import FastAPI

    from audio_score_tool import song_delete_api
    from audio_score_tool.api_token import ApiTokenMiddleware
    from audio_score_tool.song_tombstones import SongTombstoneStore

    app = FastAPI()
    app.add_middleware(ApiTokenMiddleware)
    app.include_router(api.router)
    app.include_router(song_delete_api.router)
    monkeypatch.setattr(song_delete_api, '_song_store', workspace)
    monkeypatch.setattr(song_delete_api, '_tombstones', SongTombstoneStore(tmp_path / 'tombstones.sqlite'))
    monkeypatch.setattr(song_delete_api, '_require_song', lambda song_id: workspace.get(song_id))
    @app.get('/ping')
    def ping():
        return {'ok': True}
    monkeypatch.setenv('AST_API_TOKEN', 'owned-test-token')
    entered, release = Event(), Event()
    original_open = api._open_source
    def cross_device(*args, **kwargs):
        raise OSError(errno.EXDEV, 'cross-device')
    class BlockedReader:
        def __init__(self, wrapped):
            self.wrapped = wrapped
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.wrapped.close()
        def fileno(self):
            return self.wrapped.fileno()
        def read(self, size):
            entered.set()
            if not release.wait(10):
                raise TimeoutError('copy did not resume')
            return self.wrapped.read(size)
    monkeypatch.setattr(api.os, 'link', cross_device)
    monkeypatch.setattr(api, '_open_source', lambda path: BlockedReader(original_open(path)))
    async def run():
        done = anyio.Event()
        scope = anyio.CancelScope()
        response = []
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
                                     headers={'X-AudioScore-Token': 'owned-test-token'}) as client:
            async def transfer():
                try:
                    with scope:
                        response.append(await client.get('/api/songs/test/source-audio?expected_revision=1'))
                finally:
                    done.set()
            async with anyio.create_task_group() as tasks:
                if cancel_kind != 'native':
                    tasks.start_soon(transfer)
                    task = None
                else:
                    task = asyncio.create_task(transfer())
                assert await anyio.to_thread.run_sync(entered.wait, 5)
                try:
                    with anyio.fail_after(2):
                        other = await client.get('/ping')
                    assert other.status_code == 200 and other.json() == {'ok': True}
                    if cancel_kind == 'delete':
                        deleted = await client.delete('/api/songs/test')
                        assert deleted.status_code == 200
                        assert not (workspace.asset_root / 'test/original-audio.wav').exists()
                    elif task is None:
                        scope.cancel()
                    else:
                        task.cancel()
                    await anyio.sleep(.05)
                    if task is not None:
                        task.cancel()
                        await anyio.sleep(.05)
                    assert not done.is_set()
                    assert list(workspace.asset_root.glob('.source-audio-*'))
                finally:
                    release.set()
                with anyio.fail_after(5):
                    await done.wait()
                if task is not None:
                    await asyncio.gather(task, return_exceptions=True)
                if cancel_kind == 'delete':
                    assert response[0].status_code == 200 and response[0].content == b'owned original'
                    assert (await client.get('/api/songs/test/source-audio?expected_revision=1')).status_code == 404
            assert not list(workspace.asset_root.glob('.source-audio-*'))
    anyio.run(run)


@pytest.mark.parametrize('range_header', [None, 'bytes=0-4', 'bytes=0-1,4-5'])
@pytest.mark.parametrize('cancel_kind', ['scope', 'native'])
def test_source_reader_closes_on_body_cancellation(workspace, monkeypatch, range_header, cancel_kind):
    import asyncio

    import anyio
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(api.router)
    original_open = api._open_source
    readers = []
    def capture(path):
        reader = original_open(path)
        readers.append(reader)
        return reader
    monkeypatch.setattr(api, '_open_source', capture)
    headers = [(b'range', range_header.encode())] if range_header else []
    scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'GET',
             'scheme': 'http', 'path': '/api/songs/test/source-audio',
             'raw_path': b'/api/songs/test/source-audio', 'query_string': b'expected_revision=1',
             'root_path': '', 'headers': headers, 'client': ('test', 1), 'server': ('test', 80)}
    async def run():
        cancel_scope = anyio.CancelScope()
        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        async def send(message):
            if message['type'] == 'http.response.body':
                if cancel_kind == 'scope':
                    cancel_scope.cancel()
                else:
                    asyncio.current_task().cancel()
                await anyio.sleep(0)
        with cancel_scope:
            try:
                await app(scope, receive, send)
            except asyncio.CancelledError:
                if cancel_kind != 'native':
                    raise
        assert readers and readers[0].closed
        assert not list(workspace.asset_root.glob('.source-audio-*'))
    anyio.run(run)


@pytest.mark.parametrize('operation,range_header', [('read', None), ('seek', 'bytes=0-4')])
@pytest.mark.parametrize('cancel_kind', ['scope', 'native'])
def test_source_reader_joins_blocked_io_before_close(workspace, monkeypatch, operation, range_header, cancel_kind):
    import asyncio
    from threading import Event

    import anyio
    import httpx
    from fastapi import FastAPI

    from audio_score_tool.api_token import ApiTokenMiddleware

    app = FastAPI()
    app.add_middleware(ApiTokenMiddleware)
    app.include_router(api.router)
    @app.get('/ping')
    def ping():
        return {'ok': True}
    monkeypatch.setenv('AST_API_TOKEN', 'owned-test-token')
    entered, release, finished = Event(), Event(), Event()
    readers = []
    original_open = api._open_source
    class Reader:
        def __init__(self, file):
            self.file = file
        def __enter__(self):
            return self
        def __exit__(self, *args):
            assert finished.is_set()
            self.file.close()
        def read(self, size):
            return self.io('read', size)
        def seek(self, offset):
            return self.io('seek', offset)
        def io(self, name, value):
            if name == operation:
                entered.set()
                assert release.wait(10)
                finished.set()
            return getattr(self.file, name)(value)
    def capture(path):
        reader = Reader(original_open(path))
        readers.append(reader)
        return reader
    monkeypatch.setattr(api, '_open_source', capture)
    async def run():
        cancel_scope = anyio.CancelScope()
        done = anyio.Event()
        headers = {'X-AudioScore-Token': 'owned-test-token'}
        if range_header:
            headers['Range'] = range_header
        messages = []
        scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'GET',
                 'scheme': 'http', 'path': '/api/songs/test/source-audio',
                 'raw_path': b'/api/songs/test/source-audio', 'query_string': b'expected_revision=1',
                 'root_path': '', 'headers': [(k.lower().encode(), v.encode()) for k, v in headers.items()],
                 'client': ('test', 1), 'server': ('test', 80)}
        async def receive():
            return {'type': 'http.request', 'body': b'', 'more_body': False}
        async def send(message):
            messages.append(message)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test', headers=headers) as client:
            async def transfer():
                try:
                    with cancel_scope:
                        await app(scope, receive, send)
                finally:
                    done.set()
            task = asyncio.create_task(transfer())
            assert await anyio.to_thread.run_sync(entered.wait, 5)
            try:
                with anyio.fail_after(2):
                    assert (await client.get('/ping')).status_code == 200
                sent_before_cancel = len(messages)
                if cancel_kind == 'scope':
                    cancel_scope.cancel()
                else:
                    task.cancel()
                    await anyio.sleep(.05)
                    task.cancel()
                await anyio.sleep(.05)
                assert not done.is_set() and not readers[0].file.closed
            finally:
                release.set()
            with anyio.fail_after(5):
                await done.wait()
            await asyncio.gather(task, return_exceptions=True)
            assert finished.is_set() and readers[0].file.closed
            assert len(messages) == sent_before_cancel
            assert not list(workspace.asset_root.glob('.source-audio-*'))
    anyio.run(run)


@pytest.mark.parametrize('range_header', [None, 'bytes=0-8', 'bytes=0-5,8-13'])
def test_source_audio_delete_after_first_streamed_chunk(workspace, monkeypatch, tmp_path, range_header):
    import anyio
    import httpx
    from fastapi import FastAPI

    from audio_score_tool import song_delete_api
    from audio_score_tool.api_token import ApiTokenMiddleware
    from audio_score_tool.song_tombstones import SongTombstoneStore

    app = FastAPI()
    app.add_middleware(ApiTokenMiddleware)
    app.include_router(api.router)
    app.include_router(song_delete_api.router)
    monkeypatch.setattr(song_delete_api, '_song_store', workspace)
    monkeypatch.setattr(song_delete_api, '_tombstones', SongTombstoneStore(tmp_path / 'tombstones.sqlite'))
    monkeypatch.setattr(song_delete_api, '_require_song', lambda song_id: workspace.get(song_id))
    monkeypatch.setattr(api._SourceAudioResponse, 'chunk_size', 4)
    monkeypatch.setenv('AST_API_TOKEN', 'owned-test-token')
    headers = [(b'x-audioscore-token', b'owned-test-token')]
    if range_header:
        headers.append((b'range', range_header.encode()))
    scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'GET',
             'scheme': 'http', 'path': '/api/songs/test/source-audio',
             'raw_path': b'/api/songs/test/source-audio', 'query_string': b'expected_revision=1',
             'root_path': '', 'headers': headers, 'client': ('test', 1), 'server': ('test', 80)}
    async def run():
        messages = []
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
                                     headers={'X-AudioScore-Token': 'owned-test-token'}) as client:
            baseline = await client.get('/api/songs/test/source-audio?expected_revision=1',
                                        headers={'Range': range_header} if range_header else {})
            async def receive():
                return {'type': 'http.request', 'body': b'', 'more_body': False}
            async def send(message):
                messages.append(message)
                if message['type'] == 'http.response.body' and message.get('body') == b'owne':
                    assert (await client.delete('/api/songs/test')).status_code == 200
                    assert not (workspace.asset_root / 'test').exists()
            await app(scope, receive, send)
            actual_headers = dict(messages[0]['headers'])
            actual = b''.join(m.get('body', b'') for m in messages)
            expected = baseline.content
            if range_header and ',' in range_header:
                old_boundary = baseline.headers['content-type'].split('boundary=')[1].encode()
                new_boundary = actual_headers[b'content-type'].split(b'boundary=')[1]
                expected = expected.replace(old_boundary, new_boundary)
            assert actual == expected
            assert actual_headers[b'etag'].decode() == baseline.headers['etag']
            assert (await client.get('/api/songs/test/source-audio?expected_revision=1')).status_code == 404
            assert not list(workspace.asset_root.glob('.source-audio-*'))
    anyio.run(run)


def test_source_open_closes_descriptor_if_fdopen_fails(workspace, monkeypatch):
    import os

    opened = []
    def fail(fd, mode):
        opened.append(fd)
        raise OSError('fdopen failed')
    monkeypatch.setattr(api.os, 'fdopen', fail)
    with pytest.raises(OSError, match='fdopen failed'):
        api._open_source(workspace.asset_root / 'test/original-audio.wav')
    with pytest.raises(OSError):
        os.fstat(opened[0])
