"""Tests for the wrapper without a GPU: a fake model stands in for Qwen3-TTS.

    pip install fastapi httpx numpy lameenc soundfile pytest
    pytest gpu-host/qwen3-tts/
"""

import struct

import numpy as np
import pytest
from fastapi.testclient import TestClient

import qwen3_tts_server as srv

SR = 24000


class FakeModel:
    def __init__(self):
        self.calls = []

    def generate_custom_voice(self, text, language, speaker, instruct=None):
        self.calls.append({"text": text, "language": language, "speaker": speaker, "instruct": instruct})
        n = int(SR * 0.05 * max(1, len(text) // 10))
        return [np.sin(np.linspace(0, 200, n)).astype(np.float32) * 0.3], SR


@pytest.fixture
def setup():
    s = srv.Settings(default_voice="Ryan", default_language="Auto")
    eng = srv.Engine(s)
    eng.model = FakeModel()
    eng.speakers = ["vivian", "ryan", "aiden"]   # the model lists them lowercase
    eng.languages = ["Auto", "German", "English"]
    eng.loaded_at = 1.0
    return TestClient(srv.create_app(s, eng, load=False)), eng


def test_sentences_are_cut_merged_and_never_lost():
    text = "Ja. Das ist ein Satz! Und noch einer? " + "Wort " * 200 + "Ende."
    chunks = srv.split_sentences(text)
    assert chunks[0] == "Ja. Das ist ein Satz!"          # "Ja." alone would sound clipped
    assert all(len(c) <= 401 for c in chunks)
    assert " ".join(chunks).split() == text.split()


def test_mp3_streams_sentence_by_sentence(setup):
    client, eng = setup
    r = client.post("/v1/audio/speech", json={"model": "qwen3-tts", "input": "Erster Satz hier. Zweiter Satz da. Dritter Satz dort.",
                                              "voice": "Ryan", "language": "german"})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg"
    assert r.content[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2") or r.content[:3] == b"ID3"
    assert [c["speaker"] for c in eng.model.calls] == ["ryan"] * len(eng.model.calls)
    assert eng.model.calls[0]["language"] == "German"
    assert len(eng.model.calls) == 2  # first two sentences merged (short), third alone


def test_wav_is_valid_and_complete_when_not_streamed(setup):
    client, _ = setup
    r = client.post("/v1/audio/speech", json={"input": "Hallo Welt.", "response_format": "wav", "stream": False})
    assert r.content[:4] == b"RIFF" and r.content[8:12] == b"WAVE"
    rate = struct.unpack("<I", r.content[24:28])[0]
    size = struct.unpack("<I", r.content[40:44])[0]
    assert rate == SR and size == len(r.content) - 44


def test_openai_voice_names_and_instructions(setup):
    client, eng = setup
    client.post("/v1/audio/speech", json={"input": "Test eins.", "voice": "alloy", "instructions": "ruhig",
                                          "response_format": "pcm"})
    assert eng.model.calls[-1]["speaker"] == "ryan" and eng.model.calls[-1]["instruct"] == "ruhig"


def test_speed_changes_length(setup):
    client, _ = setup
    normal = client.post("/v1/audio/speech", json={"input": "Ein Satz zum Testen.", "response_format": "pcm"})
    fast = client.post("/v1/audio/speech", json={"input": "Ein Satz zum Testen.", "response_format": "pcm", "speed": 2.0})
    assert 0.4 < len(fast.content) / len(normal.content) < 0.6


def test_errors_and_metadata(setup):
    client, eng = setup
    assert client.post("/v1/audio/speech", json={"input": "  "}).status_code == 400
    assert client.post("/v1/audio/speech", json={"input": "x", "response_format": "aac"}).status_code == 400
    assert client.get("/health").json()["status"] == "ok"
    assert {m["id"] for m in client.get("/v1/models").json()["data"]} >= {"qwen3-tts"}
    assert "ryan" in client.get("/v1/audio/voices").json()["voices"]
    eng.loaded_at = None
    assert client.get("/health").status_code == 503
    assert client.post("/v1/audio/speech", json={"input": "x"}).status_code == 503


class FakeClone:
    def __init__(self):
        self.prompts, self.calls = [], []

    def create_voice_clone_prompt(self, ref_audio, ref_text=None, x_vector_only_mode=False):
        self.prompts.append((ref_audio, ref_text, x_vector_only_mode))
        return [f"prompt:{ref_audio}"]

    def generate_voice_clone(self, text, language=None, voice_clone_prompt=None):
        self.calls.append((text, language, voice_clone_prompt))
        return [np.zeros(2400, dtype=np.float32)], SR


def test_own_voice_from_the_folder_is_cloned_and_its_prompt_cached(setup, tmp_path, monkeypatch):
    client, eng = setup
    eng.settings.voices_dir = str(tmp_path)
    (tmp_path / "Alice.wav").write_bytes(b"RIFF")
    (tmp_path / "Alice.txt").write_text("Das ist meine Stimme.", encoding="utf-8")
    fake = FakeClone()
    monkeypatch.setattr(eng, "_from_pretrained", lambda repo: fake)
    for _ in range(2):
        r = client.post("/v1/audio/speech", json={"input": "Hallo zusammen.", "voice": "alice",
                                                  "language": "German", "response_format": "pcm"})
        assert r.status_code == 200
    assert fake.prompts == [(str(tmp_path / "Alice.wav"), None, True)]  # built once, xvector by default
    assert len(fake.calls) == 2 and fake.calls[0][1] == "German"
    assert eng.model.calls == []                               # the preset model was not used
    assert client.get("/v1/audio/voices").json()["own_voices"] == ["Alice"]


def test_icl_mode_feeds_the_transcript(setup, tmp_path, monkeypatch):
    client, eng = setup
    eng.settings.voices_dir = str(tmp_path)
    eng.settings.clone_mode = "icl"
    (tmp_path / "bob.wav").write_bytes(b"RIFF")
    (tmp_path / "bob.txt").write_text("Das ist meine Stimme.", encoding="utf-8")
    fake = FakeClone()
    monkeypatch.setattr(eng, "_from_pretrained", lambda repo: fake)
    client.post("/v1/audio/speech", json={"input": "Hallo.", "voice": "bob", "response_format": "pcm"})
    assert fake.prompts == [(str(tmp_path / "bob.wav"), "Das ist meine Stimme.", False)]


def test_own_voice_without_transcript_uses_the_embedding_only(setup, tmp_path, monkeypatch):
    client, eng = setup
    eng.settings.voices_dir = str(tmp_path)
    (tmp_path / "anna.wav").write_bytes(b"RIFF")
    fake = FakeClone()
    monkeypatch.setattr(eng, "_from_pretrained", lambda repo: fake)
    client.post("/v1/audio/speech", json={"input": "Hallo.", "voice": "anna", "response_format": "pcm"})
    assert fake.prompts == [(str(tmp_path / "anna.wav"), None, True)]


def test_own_voice_chunks_are_large():
    text = " ".join(f"Das ist Satz Nummer {i}, er hat ein paar Wörter." for i in range(12))
    assert len(srv.split_sentences(text)) == 12
    big = srv.split_sentences(text, min_chars=300, max_chars=400)
    assert len(big) == 2 and len(big[0]) >= 300
    assert " ".join(big) == text


def test_own_voices_only_loads_just_the_clone_model(tmp_path, monkeypatch):
    (tmp_path / "alice.wav").write_bytes(b"RIFF")
    s = srv.Settings(model="", default_voice="Ryan", default_language="German", voices_dir=str(tmp_path))
    eng = srv.Engine(s)
    loaded = []
    fake = FakeClone()
    monkeypatch.setattr(eng, "_from_pretrained", lambda repo: loaded.append(repo) or fake)
    eng.load()
    assert loaded == [s.clone_model] and eng.model is fake and eng.speakers == []
    client = TestClient(srv.create_app(s, eng, load=False))
    for voice in (None, "ryan", "alloy"):   # presets and OpenAI names fall back to the own voice
        body = {"input": "Hallo.", "response_format": "pcm"} | ({"voice": voice} if voice else {})
        assert client.post("/v1/audio/speech", json=body).status_code == 200
    assert len(fake.calls) == 4             # warm-up + 3 requests, all cloned


def test_re_recorded_voice_gets_a_new_prompt_without_restart(setup, tmp_path, monkeypatch):
    import os
    client, eng = setup
    eng.settings.voices_dir = str(tmp_path)
    wav = tmp_path / "alice.wav"
    wav.write_bytes(b"RIFF")
    (tmp_path / "alice.txt").write_text("Gleicher Text.", encoding="utf-8")
    fake = FakeClone()
    monkeypatch.setattr(eng, "_from_pretrained", lambda repo: fake)
    body = {"input": "Hallo.", "voice": "alice", "response_format": "pcm"}
    client.post("/v1/audio/speech", json=body)
    client.post("/v1/audio/speech", json=body)
    assert len(fake.prompts) == 1                      # cached
    wav.write_bytes(b"RIFF2")                          # new take, same text
    os.utime(wav, (wav.stat().st_atime, wav.stat().st_mtime + 10))
    client.post("/v1/audio/speech", json=body)
    assert len(fake.prompts) == 2                      # rebuilt from the new recording


def test_edge_silence_is_trimmed_inner_pauses_kept():
    tone = np.sin(np.linspace(0, 400, SR // 2)).astype(np.float32) * 0.3
    gap = np.zeros(SR // 4, np.float32)
    wav = np.concatenate([np.zeros(SR // 2, np.float32), tone, gap, tone, np.zeros(SR, np.float32)])
    out = srv.trim_silence(wav, SR, lead_ms=40, trail_ms=220)
    assert abs(len(out) / SR - (0.04 + 0.5 + 0.25 + 0.5 + 0.22)) < 0.05   # smoothing: +-20 ms
    assert srv.trim_silence(wav, SR, -1, -1) is wav           # -1 = off
    assert len(srv.trim_silence(np.zeros(SR, np.float32), SR)) == SR   # all silence: untouched
    tight = srv.trim_silence(tone, SR, lead_ms=40, trail_ms=220)          # no silence at all: padded
    assert abs(len(tight) / SR - (0.04 + 0.5 + 0.22)) < 0.02


def test_stage_directions_are_not_read_out():
    s = srv.strip_tags
    assert s("Das war lustig [laughing] ich kann nicht mehr.") == "Das war lustig ich kann nicht mehr."
    assert s("[laughing]Lass uns rausgehen!") == "Lass uns rausgehen!"
    assert s("Entschuldigung (hustet), ich bin erkältet.") == "Entschuldigung, ich bin erkältet."
    assert s("Na gut *seufzt* dann eben morgen. <laugh/>") == "Na gut dann eben morgen."
    # content stays: normal parentheses, markdown bold, emphasis
    assert s("Der Server (siehe oben) läuft.") == "Der Server (siehe oben) läuft."
    assert s("Das ist **wichtig** und *sehr* gut.") == "Das ist **wichtig** und *sehr* gut."
    assert s("5 * 3 = 15 und 2 * 4 = 8") == "5 * 3 = 15 und 2 * 4 = 8"


def test_only_a_tag_gives_silence_not_an_error(setup):
    client, eng = setup
    r = client.post("/v1/audio/speech", json={"input": "[laughing]", "response_format": "wav"})
    assert r.status_code == 200 and r.content[:4] == b"RIFF"
    assert eng.model.calls == []
    client.post("/v1/audio/speech", json={"input": "[cough] Hallo zusammen, wie geht's?", "response_format": "wav"})
    assert eng.model.calls[-1]["text"] == "Hallo zusammen, wie geht's?"


def test_background_hiss_at_the_edges_is_trimmed_too():
    rng = np.random.default_rng(0)
    tone = np.sin(np.linspace(0, 400, SR // 2)).astype(np.float32) * 0.5
    hiss = lambda sec: (rng.standard_normal(int(SR * sec)) * 0.005).astype(np.float32)   # ~ -40 dB
    out = srv.trim_silence(np.concatenate([hiss(3.5), tone, hiss(1.8)]), SR, 40, 220)
    assert abs(len(out) / SR - (0.04 + 0.5 + 0.22)) < 0.05
