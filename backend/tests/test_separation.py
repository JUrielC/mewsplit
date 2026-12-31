"""El mapeo de stems y la mezcla instrumental, sin cargar modelos."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

from mewsplit import separation
from mewsplit.separation import _capture_raw_stems, _map_stems, build_instrumental, ensure_ffmpeg, reconcile_stems


def test_maps_absolute_paths_and_bare_names(tmp_path: Path, tone):
    """audio-separator devuelve una u otra forma según la versión."""
    absolute = tone("song_(Vocals)_htdemucs.wav")
    bare = tone("song_(Bass)_htdemucs.wav")

    stems = _map_stems([str(absolute), bare.name], tmp_path)

    assert stems["vocals"] == absolute
    assert stems["bass"] == bare


def test_skips_missing_files(tmp_path: Path):
    assert _map_stems(["ghost_(Drums).wav"], tmp_path) == {}


def test_instrumental_sums_non_vocal_stems(tmp_path: Path, tone):
    stems = {
        "vocals": tone("v_(Vocals).wav", frequency=440.0),
        "bass": tone("b_(Bass).wav", frequency=110.0, amplitude=0.3),
        "drums": tone("d_(Drums).wav", frequency=150.0, amplitude=0.3),
    }

    instrumental = build_instrumental(stems, tmp_path)

    assert instrumental is not None and instrumental.name == "instrumental.wav"
    mix, _ = sf.read(str(instrumental), always_2d=True)
    bass, _ = sf.read(str(stems["bass"]), always_2d=True)
    # La voz no entra en la mezcla, así que el pico no puede ser el de los tres juntos.
    assert np.max(np.abs(mix)) <= 1.0
    assert len(mix) == len(bass)


def test_instrumental_normalizes_clipping(tmp_path: Path, tone):
    stems = {
        "bass": tone("b_(Bass).wav", frequency=110.0, amplitude=0.9),
        "drums": tone("d_(Drums).wav", frequency=110.0, amplitude=0.9),
        "other": tone("o_(Other).wav", frequency=110.0, amplitude=0.9),
    }

    instrumental = build_instrumental(stems, tmp_path)
    mix, _ = sf.read(str(instrumental), always_2d=True)

    assert np.max(np.abs(mix)) <= 1.0


def test_returns_none_without_non_vocal_stems(tmp_path: Path, tone):
    assert build_instrumental({"vocals": tone("v_(Vocals).wav")}, tmp_path) is None


def test_reuses_instrumental_when_model_provides_it(tmp_path: Path, tone):
    existing = tone("x_(Instrumental).wav")
    assert build_instrumental({"instrumental": existing}, tmp_path) == existing


def test_ensure_ffmpeg_falls_back_to_the_bundled_binary(tmp_path: Path, monkeypatch):
    """Quien instala mewsplit para tocar no tiene Homebrew: sin esto audio-separator no arranca."""
    monkeypatch.setattr(separation, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setenv("PATH", str(tmp_path / "vacio"))
    assert shutil.which("ffmpeg") is None

    ensure_ffmpeg()
    # La segunda vez reutiliza lo que dejó la primera.
    ensure_ffmpeg()

    found = Path(shutil.which("ffmpeg"))
    assert found.parent == tmp_path / "cache" / "bin"
    assert found.stem.lower() == "ffmpeg"


def test_ensure_ffmpeg_keeps_the_system_one(tmp_path: Path, monkeypatch):
    system = tmp_path / "sys"
    system.mkdir()
    fake = system / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setattr(separation, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setenv("PATH", str(system))

    ensure_ffmpeg()

    assert Path(shutil.which("ffmpeg")).parent == system
    assert not (tmp_path / "cache").exists()


def test_reconcile_stems_folds_residual_into_other():
    mix = np.array([[0.5, -0.4], [0.2, 0.3], [-0.1, 0.6]], dtype=np.float32)
    stems = {
        "vocals": np.array([[0.2, -0.1], [0.1, 0.1], [0.0, 0.2]], dtype=np.float32),
        "drums": np.array([[0.1, -0.1], [0.0, 0.1], [-0.1, 0.1]], dtype=np.float32),
        "bass": np.array([[0.1, 0.0], [0.0, 0.0], [0.0, 0.1]], dtype=np.float32),
        "other": np.array([[0.05, -0.1], [0.05, 0.0], [0.0, 0.05]], dtype=np.float32),
    }

    reconciled = reconcile_stems(mix, stems)
    assert np.allclose(sum(reconciled.values()), mix, atol=1e-6)
    assert np.allclose(reconciled["vocals"], stems["vocals"])
    assert np.allclose(reconciled["drums"], stems["drums"])
    assert np.allclose(reconciled["bass"], stems["bass"])


def test_reconcile_stems_scales_all_stems_uniformly_above_unity():
    mix = np.array([[1.2, -0.6], [0.4, 0.2]], dtype=np.float32)
    stems = {
        "drums": np.array([[1.5, -0.3], [0.2, 0.1]], dtype=np.float32),
        "bass": np.array([[0.3, -0.1], [0.2, 0.1]], dtype=np.float32),
        "other": np.array([[-0.6, -0.2], [0.0, 0.0]], dtype=np.float32),
    }

    reconciled = reconcile_stems(mix, stems)
    expected_scale = 1.0 / 1.5
    assert np.max(np.abs(reconciled["drums"])) == np.float32(1.0)
    assert np.max(np.abs(sum(reconciled.values()))) <= 1.0 + 1e-6
    assert np.allclose(reconciled["bass"], stems["bass"] * expected_scale, atol=1e-6)
    assert np.allclose(sum(reconciled.values()), mix * expected_scale, atol=1e-6)


def test_reconcile_stems_without_other_keeps_shared_scale_only():
    mix = np.array([[0.6, 0.6], [0.4, 0.4]], dtype=np.float32)
    stems = {
        "vocals": np.array([[1.2, 0.2], [0.2, 0.2]], dtype=np.float32),
        "instrumental": np.array([[0.2, 0.2], [0.2, 0.2]], dtype=np.float32),
    }

    reconciled = reconcile_stems(mix, stems)
    assert set(reconciled) == {"vocals", "instrumental"}
    assert np.allclose(reconciled["vocals"], stems["vocals"] / 1.4, atol=1e-6)
    assert np.allclose(reconciled["instrumental"], stems["instrumental"] / 1.4, atol=1e-6)
    assert reconcile_stems(mix, {}) == {}


def test_capture_raw_stems_writes_reconciled_wavs_and_restores_hooks(tmp_path: Path):
    mix_ch_first = np.array([[0.8, -0.5, 0.3], [0.4, -0.2, 0.1]], dtype=np.float32)

    class FakeModel:
        sample_rate = 44100
        input_bit_depth = 16

        def prepare_mix(self, _path):
            return mix_ch_first

        def final_process(self, _stem_path, _source, _stem_name):
            raise AssertionError("No debe escribir con normalización por stem cuando el hook está activo")

    class FakeSeparator:
        def __init__(self):
            self.model_instance = FakeModel()

    fake = FakeSeparator()
    orig_prepare = fake.model_instance.prepare_mix
    orig_final = fake.model_instance.final_process

    capture = _capture_raw_stems(fake, tmp_path)
    try:
        fake.model_instance.prepare_mix("song.wav")
        fake.model_instance.final_process(
            "song_(Vocals)_htdemucs.wav",
            np.array([[0.5, 0.2], [-0.2, -0.1], [0.1, 0.0]], dtype=np.float32),
            "Vocals",
        )
        fake.model_instance.final_process(
            "song_(Other)_htdemucs.wav",
            np.array([[0.2, 0.1], [-0.1, 0.0], [0.1, 0.0]], dtype=np.float32),
            "Other",
        )
        assert capture.active
        written = capture.write_reconciled()
    finally:
        capture.restore()

    assert fake.model_instance.prepare_mix == orig_prepare
    assert fake.model_instance.final_process == orig_final

    stems = _map_stems(written, tmp_path)
    assert set(stems) == {"vocals", "other"}
    vocals, sr = sf.read(str(stems["vocals"]), dtype="float32", always_2d=True)
    other, _ = sf.read(str(stems["other"]), dtype="float32", always_2d=True)
    assert sr == 44100
    assert np.allclose(vocals + other, mix_ch_first.T, atol=1e-4)
