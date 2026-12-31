"""
core.py — orquestación del pipeline. Lógica pura.

**No sabe dónde corre.** Sin FastAPI, Gradio, Modal, Tauri ni nada de
plataforma: recibe rutas de archivo y devuelve datos. `api.py` depende de
este módulo, nunca al revés.

Si una tarea parece requerir que este archivo importe algo de plataforma,
la solución está mal planteada.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

import soundfile as sf
import torch

from mewsplit.chords import (
    analyze_chords,
    analyze_chords_with_stems,
    bass_notes,
    harmonic_chroma,
    refine_with_stems,
)
from mewsplit.separation import (
    DEFAULT_MODEL,
    SIX_STEM_MODEL,
    build_instrumental,
    separate,
)

__all__ = [
    "DEFAULT_MODEL",
    "SIX_STEM_MODEL",
    "Analysis",
    "Chord",
    "Stopwatch",
    "analyze",
    "get_device",
]


@dataclass(frozen=True)
class Chord:
    start: float
    end: float
    chord: str


@dataclass
class Analysis:
    source: str
    device: str
    model: str
    duration: float | None
    stems: dict[str, str] = field(default_factory=dict)
    instrumental: str | None = None
    chords: list[Chord] = field(default_factory=list)
    # Desvío de la grabación respecto a La 440, en cents. None sin acordes.
    tuning_cents: float | None = None
    timings: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


class Stopwatch:
    """
    Mide etapas. Una instancia por análisis — nada de estado global, porque
    dos peticiones concurrentes se pisarían los tiempos.
    """

    def __init__(self, verbose: bool = True) -> None:
        self.timings: dict[str, float] = {}
        self.verbose = verbose

    @contextmanager
    def measure(self, label: str):
        start = time.perf_counter()
        try:
            yield
        finally:
            elapsed = time.perf_counter() - start
            self.timings[label] = round(elapsed, 2)
            if self.verbose:
                print(f"  [{label}] {elapsed:.2f}s")


def get_device() -> str:
    """Dispositivo preferido para separación: MPS en Apple Silicon, CUDA, o CPU."""
    if torch.backends.mps.is_available():
        return "mps"
    if torch.cuda.is_available():
        return "cuda"
    return "cpu"


def get_duration(audio_path: str | Path) -> float | None:
    try:
        info = sf.info(str(audio_path))
        return round(info.frames / info.samplerate, 2)
    except Exception:
        return None


def analyze(
    audio_path: str | Path,
    output_dir: str | Path,
    model: str = DEFAULT_MODEL,
    with_chords: bool = True,
    large_vocabulary: bool = True,
    model_cache_dir: str | Path | None = None,
    verbose: bool = True,
    on_progress=None,
    on_chords=None,
) -> Analysis:
    """
    Punto de entrada del pipeline.

    Separación y acordes corren **en paralelo**: está medido que detectar
    acordes sobre el instrumental no mejora la precisión (20 de 22 tramos
    idénticos), así que los acordes no esperan a los stems. Cuando los stems
    existen, un repaso ve en ellos lo que BTC no tiene en su vocabulario
    (la quinta aumentada de paso, la nota del bajo) y corrige esas etiquetas. El
    instrumental se sigue generando porque es una salida útil por sí misma.

    `on_progress(avance: float)` informa SOLO de la separación, que es ~92%
    del tiempo total y por tanto el único avance que significa algo. No
    recibe el nombre de la etapa a propósito: un progreso compartido entre
    las dos ramas paralelas se pisa a sí mismo, y la rama corta acaba
    marcando 100% mientras la larga sigue trabajando.

    `on_chords(acordes)` avisa en cuanto la armonía está lista —unos dos
    segundos— para que la capa de transporte pueda publicarla sin esperar a
    los stems. Son los de BTC sin el repaso; los definitivos van en el
    resultado.
    """
    audio_path = Path(audio_path).resolve()
    output_dir = Path(output_dir).resolve()

    if not audio_path.exists():
        raise FileNotFoundError(f"Archivo de audio no encontrado: {audio_path}")

    clock = Stopwatch(verbose=verbose)
    device = get_device()

    if verbose:
        print(f"\nIniciando análisis: {audio_path.name}")
        print(f"Dispositivo preferido: {device.upper()}")

    def report(progress: float) -> None:
        if on_progress is not None:
            on_progress(progress)

    def run_separation() -> dict[str, Path]:
        report(0.0)
        stems = separate(
            audio_path,
            output_dir,
            model=model,
            model_cache_dir=model_cache_dir,
            timer=clock,
            on_progress=report,
        )
        report(1.0)
        return stems

    def run_chords() -> tuple[list[Chord], float | None]:
        if not with_chords:
            return [], None
        # Sobre el audio original, no sobre el instrumental: no espera a los stems.
        raw, tuning = analyze_chords(audio_path, large_vocabulary=large_vocabulary, timer=clock)
        chords = [Chord(start=c["start"], end=c["end"], chord=c["chord"]) for c in raw]
        if on_chords is not None:
            on_chords(chords)
        return chords, tuning

    with clock.measure("total"):
        with ThreadPoolExecutor(max_workers=2) as pool:
            future_stems = pool.submit(run_separation)
            future_chords = pool.submit(run_chords)
            stems = future_stems.result()
            chords, tuning_cents = future_chords.result()

        if chords:
            chords, tuning_cents = refine_chords(
                audio_path, chords, stems, tuning_cents, large_vocabulary, clock
            )

        instrumental_path = build_instrumental(stems, output_dir, timer=clock)

    if verbose:
        print(f"  stems generados: {', '.join(sorted(stems))}")

    return Analysis(
        source=str(audio_path),
        device=device,
        model=model,
        duration=get_duration(audio_path),
        stems={name: str(path) for name, path in stems.items()},
        instrumental=str(instrumental_path) if instrumental_path else None,
        chords=chords,
        tuning_cents=tuning_cents,
        timings=clock.timings,
    )


def refine_chords(
    audio_path: Path,
    chords: list[Chord],
    stems: dict[str, Path],
    tuning_cents: float | None,
    large_vocabulary: bool,
    clock: Stopwatch,
) -> tuple[list[Chord], float | None]:
    with clock.measure("refine_chords"):
        reanalyzed = analyze_chords_with_stems(
            audio_path, stems, large_vocabulary=large_vocabulary
        )
        if reanalyzed is not None:
            raw, tuning_cents = reanalyzed
        else:
            raw = [asdict(c) for c in chords]
        chroma = harmonic_chroma(stems, tuning_cents)
        bass = bass_notes(stems, tuning_cents)
        refined = refine_with_stems(raw, chroma, bass)
    return [Chord(start=c["start"], end=c["end"], chord=c["chord"]) for c in refined], tuning_cents
