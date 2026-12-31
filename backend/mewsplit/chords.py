"""
chords.py — detección de progresión armónica con BTC (`puar-playground/btc-chord`).

Corre en CPU y tarda ~1s por canción: no depende de la separación y no
necesita GPU. Ver la nota de licencia sobre los pesos en el README.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Callable

    from mewsplit.core import Stopwatch

MODEL = "puar-playground/btc-chord"

# 170 clases (séptimas, sus, disminuidos) frente a las 25 del vocabulario simple.
LARGE_VOCABULARY = True

# Costo de cambiar de acorde, en frames equivalentes de certeza 100% (~110 ms).
CHANGE_PENALTY = 1.2
# Una séptima tiene que pesar 3 veces lo que la tríada para mostrarse. Es
# conservador a propósito: una séptima inventada choca al tocar encima; una
# omitida solo suena más simple.
QUALITY_MARGIN = 3.0

_model_cache: dict[bool, object] = {}


def analyze_chords(
    audio_path: str | Path,
    large_vocabulary: bool = LARGE_VOCABULARY,
    timer: "Stopwatch | None" = None,
) -> tuple[list[dict], float]:
    """
    Acordes y afinación de la grabación.

    Devuelve ([{"start": 0.0, "end": 1.48, "chord": "C:maj7"}, ...], cents):
    los acordes en notación Harte ("N" es ausencia de armonía detectable) y el
    desvío de la grabación respecto a La 440, en cents.

    Siempre corre el modelo de 170 clases: raíz y tiempos salen de su masa
    sumada por familia y suavizada en espacio de probabilidad; la calidad se
    decide después, por segmento. `large_vocabulary=False` se queda en
    mayor/menor, pero sumando el grande, que en GuitarSet acierta más que el
    checkpoint de 25. Los números de cada decisión están en CLAUDE.md.
    """
    _load(True, timer)

    with _timed(timer, "chords"):
        wav = load_audio(audio_path)
        estimated = estimate_tuning(wav)
        # La estándar, la estimada y la estimada ± TUNING_SPREAD: se analiza
        # en las cuatro y se queda la que deja al modelo más seguro.
        tunings = {0.0, estimated, estimated - TUNING_SPREAD, estimated + TUNING_SPREAD}
        candidates = {
            t: frame_probabilities(wav, large_vocabulary=True, overlap=True, tuning=t)
            for t in tunings
        }
        probs = candidates[most_confident(candidates)]

    segments = decode_segments(to_families(probs), probs, large_vocabulary=large_vocabulary)
    return segments, round(estimated * 100, 1)


def analyze_chords_with_stems(
    audio_path: str | Path,
    stems: dict[str, Path],
    large_vocabulary: bool = LARGE_VOCABULARY,
    timer: Stopwatch | None = None,
) -> tuple[list[dict], float] | None:
    """
    Reanaliza la armonía combinando la mezcla original con los stems sin batería
    ni voz y el bajo aislado. Devuelve None si no hay stems armónicos.
    """
    upper = _sum_stems(stems, HARMONIC_STEMS)
    bass = load_audio(stems[BASS_STEM]) if BASS_STEM in stems else None
    if upper is None and bass is None:
        return None

    _load(True, timer)
    if upper is not None and bass is not None:
        length = min(len(upper), len(bass))
        harmonic = HARMONIC_UPPER_WEIGHT * upper[:length] + bass[:length]
    else:
        harmonic = upper if upper is not None else bass

    with _timed(timer, "chords_stems"):
        estimated = estimate_tuning(harmonic)
        tunings = {0.0, estimated, estimated - TUNING_SPREAD, estimated + TUNING_SPREAD}
        candidates = {
            t: frame_probabilities(harmonic, large_vocabulary=True, overlap=True, tuning=t)
            for t in tunings
        }
        best_tuning = most_confident(candidates)
        harm_probs = candidates[best_tuning]
        orig_probs = frame_probabilities(
            load_audio(audio_path), large_vocabulary=True, overlap=True, tuning=best_tuning
        )
        bass_probs = (
            frame_probabilities(bass, large_vocabulary=True, overlap=True, tuning=best_tuning)
            if bass is not None
            else None
        )
        families, quality_probs = fuse_family_probabilities(orig_probs, harm_probs, bass_probs)

    segments = decode_segments(families, quality_probs, large_vocabulary=large_vocabulary)
    return segments, round(estimated * 100, 1)


def detect_chords(
    audio_path: str | Path,
    large_vocabulary: bool = LARGE_VOCABULARY,
    timer: "Stopwatch | None" = None,
) -> list[dict]:
    """Solo los acordes de `analyze_chords`."""
    return analyze_chords(audio_path, large_vocabulary, timer)[0]


def _load(large_vocabulary: bool, timer: "Stopwatch | None"):
    """
    Cachea el modelo por vocabulario: en un servidor de larga vida releerlo
    en cada petición cuesta más que la propia inferencia.
    """
    if large_vocabulary in _model_cache:
        return _model_cache[large_vocabulary]

    from transformers.dynamic_module_utils import get_class_from_dynamic_module

    # NO usar AutoModel.from_pretrained: se queda `large_voca` como atributo de
    # la configuración y el from_pretrained de BTC nunca lo recibe, así que
    # siempre cargaba el de 170 clases. Llamar a la clase directamente sí lo pasa.
    with _timed(timer, "load_chord_model"):
        btc = get_class_from_dynamic_module("modeling_btc.BTCForChordRecognition", MODEL)
        model = btc.from_pretrained(MODEL, large_voca=large_vocabulary, device="cpu")

    _model_cache[large_vocabulary] = model
    return model


def condense(chords: list[dict]) -> list[str]:
    """Secuencia de acordes únicos consecutivos, sin los tramos 'N'."""
    output: list[str] = []
    previous = None
    for segment in chords:
        chord = segment.get("chord", "N")
        if chord != previous and chord != "N":
            output.append(chord)
        previous = chord
    return output


def chord_at(chords: list[dict], second: float) -> str:
    """Acorde activo en un instante dado."""
    for segment in chords:
        if segment["start"] <= second < segment["end"]:
            return segment["chord"]
    return chords[-1]["chord"] if chords else "N"


def _timed(timer, label: str):
    return timer.measure(label) if timer is not None else nullcontext()


# ---------------------------------------------------------------------------
# Decodificación
#
# `model.predict()` toma el argmax de cada frame de ~93 ms y tira las
# probabilidades: un frame que duda 51/49 entre C y Am se convierte en un
# segmento propio. Todo lo de abajo trabaja sobre las probabilidades.
# ---------------------------------------------------------------------------

# Hiperparámetros fijos de BTC (ver modeling_btc.py del repositorio del modelo).
TIMESTEP = 108
FRAME_SECONDS = 10.0 / TIMESTEP

ROOTS = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
# Orden de calidades del vocabulario grande: índice = raíz * 14 + calidad.
QUALITIES = [
    "min", "maj", "dim", "aug", "min6", "maj6", "min7",
    "minmaj7", "maj7", "7", "dim7", "hdim7", "sus2", "sus4",
]
# Calidades con tercera menor: es la regla del modo "simples" (mayor/menor).
# Los sus no tienen tercera; se cuentan como mayores, la convención de MIREX.
MINOR_THIRD = {"min", "dim", "min6", "min7", "minmaj7", "dim7", "hdim7"}
LARGE_X, LARGE_N = 168, 169

# Familias de la decodificación. Aumentado y disminuido tienen familia propia:
# dentro de la mayor y la menor, Viterbi nunca los separaba del acorde vecino
# y desaparecían (el F#aug de "Evidencias" quedaba absorbido en un F# de 4 s).
KIND_OF = {
    "maj": "maj", "maj6": "maj", "maj7": "maj", "7": "maj", "sus2": "maj", "sus4": "maj",
    "min": "min", "min6": "min", "min7": "min", "minmaj7": "min",
    "aug": "aug",
    "dim": "dim", "dim7": "dim", "hdim7": "dim",
}
# Índices: los 24 primeros son raíz * 2 + (0 mayor, 1 menor), el mismo orden
# que el vocabulario reducido; luego 12 aumentados, 12 disminuidos y "sin acorde".
AUG_OFFSET, DIM_OFFSET = 24, 36
FAMILIES = 49
FAMILY_N = 48
# La familia disminuida junta 3 calidades frente a las 6 de la mayor, así que
# parte con desventaja; ×3 la compensa. Medido en GuitarSet y Billboard: con
# ×1 casi no aparecen disminuidos y con ×3 la raíz no empeora. El aumentado
# con peso extra gana algo de detección pero pierde precisión, así que va ×1.
DIM_WEIGHT = 3.0


SAMPLE_RATE = 22050

# Las afinaciones que se prueban alrededor de la estimada, en semitonos.
# Estimar la afinación no es exacto: en vez de fiarse de un número (o de un
# umbral, que con una copia justo en el borde decidía por azar), se prueban
# varias y se queda la que deja al modelo más seguro. Medido en
# tests/tuning/experiment.py contra el umbral de 20 cents que había antes.
TUNING_SPREAD = 0.10
# BTC resta una media fija al log-CQT; masters comprimidos (>0.20 RMS) salen de su rango.
MAX_RMS = 0.20
HARMONIC_UPPER_WEIGHT = 0.35
FUSION_WEIGHTS = (0.5, 1.0, 0.5)


def load_audio(audio_path: str | Path) -> np.ndarray:
    import librosa

    wav, _ = librosa.load(str(audio_path), sr=SAMPLE_RATE, mono=True)
    return wav


def cap_rms(wav: np.ndarray, max_rms: float = MAX_RMS) -> np.ndarray:
    rms = float(np.sqrt(np.mean(wav ** 2))) if len(wav) else 0.0
    return wav * (max_rms / rms) if rms > max_rms else wav


def _sum_stems(stems: dict[str, Path], names: tuple[str, ...]) -> np.ndarray | None:
    total = None
    for name in names:
        if name not in stems:
            continue
        wav = load_audio(stems[name])
        if total is None:
            total = wav
        else:
            length = min(len(total), len(wav))
            total = total[:length] + wav[:length]
    return total


def estimate_tuning(wav: np.ndarray) -> float:
    """Desvío de la grabación respecto a La 440, en semitonos (-0.5 a 0.5)."""
    import librosa

    return float(librosa.estimate_tuning(y=wav, sr=SAMPLE_RATE))


def cqt_features(audio: str | Path | np.ndarray, tuning: float = 0.0) -> np.ndarray:
    """
    Log-CQT [bins, T] con la misma ventana y parámetros que BTC
    (`btc_src.features.audio_to_features`), más la afinación.

    BTC aprendió con grabaciones afinadas a 440 Hz y calcula sus casillas de
    frecuencia (un cuarto de tono cada una) contando con eso. Una grabación
    desplazada ~45 cents pone cada nota entre dos casillas y el modelo duda
    entre semitonos vecinos (G#/A, C#/D…). `tuning` (en semitonos) corre las
    casillas esa cantidad; con 0.0 el resultado es idéntico al de BTC.
    """
    import librosa

    wav = cap_rms(audio if isinstance(audio, np.ndarray) else load_audio(audio))

    def cqt(chunk: np.ndarray) -> np.ndarray:
        # La CQT de BTC tiene 2 casillas por semitono.
        return librosa.cqt(
            chunk, sr=SAMPLE_RATE, n_bins=144, bins_per_octave=24, hop_length=2048,
            tuning=tuning * 2,
        )

    # Bloques de 10 s sin solapar, como el original: el modelo se entrenó así.
    window = int(SAMPLE_RATE * 10.0)
    blocks = []
    start = 0
    while len(wav) > start + window:
        blocks.append(cqt(wav[start:start + window]))
        start += window
    blocks.append(cqt(wav[start:]))
    return np.log(np.abs(np.concatenate(blocks, axis=1)) + 1e-6)


def confidence(probs: np.ndarray) -> float:
    """Qué tan seguro está el modelo, en promedio: la masa de la familia ganadora."""
    return float(to_families(probs).max(axis=1).mean())


def most_confident(candidates: dict[float, np.ndarray]) -> float:
    """La afinación cuyas probabilidades dejan al modelo más seguro."""
    return max(candidates, key=lambda tuning: confidence(candidates[tuning]))


def frame_probabilities(
    audio: str | Path | np.ndarray, large_vocabulary: bool, overlap: bool = False,
    tuning: float = 0.0,
) -> np.ndarray:
    """
    Probabilidades por frame [T, clases], una fila cada FRAME_SECONDS.

    BTC ve el audio en bloques de 108 frames (10 s) sin contexto entre ellos.
    Con `overlap` se evalúan también bloques desplazados medio bloque y se
    promedian con peso triangular, para que cada frame lo decida un bloque en
    el que no está pegado al borde.
    """

    import torch

    model = _load(large_vocabulary, timer=None)
    feat = cqt_features(audio, tuning).T
    feat = (feat - model._mean) / model._std
    frames = feat.shape[0]

    hop = TIMESTEP // 2 if overlap else TIMESTEP
    padded = int(np.ceil(frames / TIMESTEP)) * TIMESTEP + (hop if overlap else 0)
    feat = np.pad(feat, ((0, padded - frames), (0, 0)))
    x = torch.tensor(feat, dtype=torch.float32).unsqueeze(0)

    weights = np.bartlett(TIMESTEP + 2)[1:-1] if overlap else np.ones(TIMESTEP)
    total = None
    norm = np.zeros(padded)
    with torch.no_grad():
        for start in range(0, padded - TIMESTEP + 1, hop):
            hidden, _ = model.model.self_attn_layers(x[:, start:start + TIMESTEP, :])
            logits = model.model.output_layer.output_projection(hidden)
            probs = torch.softmax(logits, dim=-1).squeeze(0).numpy()
            if total is None:
                total = np.zeros((padded, probs.shape[1]))
            total[start:start + TIMESTEP] += probs * weights[:, None]
            norm[start:start + TIMESTEP] += weights

    return (total / norm[:, None])[:frames]


def family_of(root: int, kind: str) -> int:
    if kind == "aug":
        return AUG_OFFSET + root
    if kind == "dim":
        return DIM_OFFSET + root
    return root * 2 + (kind == "min")


def kind_of_family(family: int) -> tuple[int, str]:
    """(raíz, tipo) de una familia. No acepta FAMILY_N."""
    if family >= DIM_OFFSET:
        return family - DIM_OFFSET, "dim"
    if family >= AUG_OFFSET:
        return family - AUG_OFFSET, "aug"
    root, minor = divmod(family, 2)
    return root, "min" if minor else "maj"


def to_families(probs: np.ndarray) -> np.ndarray:
    """
    Suma las probabilidades del vocabulario grande por familia.

    Con 170 clases, "do mayor" se reparte entre C, C:7, C:maj7, C:maj6...
    Cada una tiene poca masa y el argmax salta entre ellas aunque la armonía
    no cambie. Sumadas, recuperan la masa completa.
    """
    families = np.zeros((probs.shape[0], FAMILIES))
    for index in range(LARGE_X):
        root, quality = divmod(index, len(QUALITIES))
        families[:, family_of(root, KIND_OF[QUALITIES[quality]])] += probs[:, index]
    # "X" (acorde desconocido) no dice nada de la raíz: cuenta como ausencia.
    families[:, FAMILY_N] += probs[:, LARGE_X] + probs[:, LARGE_N]

    families[:, DIM_OFFSET:DIM_OFFSET + 12] *= DIM_WEIGHT
    return families / families.sum(axis=1, keepdims=True)


def _project_bass_root(poly_families: np.ndarray, bass_families: np.ndarray) -> np.ndarray:
    projected = np.zeros_like(poly_families)
    projected[:, FAMILY_N] = bass_families[:, FAMILY_N]
    for root in range(12):
        idx = [2 * root, 2 * root + 1, AUG_OFFSET + root, DIM_OFFSET + root]
        bass_mass = bass_families[:, idx].sum(axis=1)
        # El bajo monofónico fija la raíz; el modo (maj/min/aug/dim) viene de la mezcla polifónica.
        ratio = poly_families[:, idx] + 0.02 * bass_families[:, idx] + 1e-9
        ratio /= ratio.sum(axis=1, keepdims=True)
        projected[:, idx] = bass_mass[:, None] * ratio
    return projected


def fuse_family_probabilities(
    orig_probs: np.ndarray,
    harm_probs: np.ndarray,
    bass_probs: np.ndarray | None = None,
    weights: tuple[float, float, float] = FUSION_WEIGHTS,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Combina probabilidades por frame ponderadas por confianza cuadrática.

    Si la mezcla original es globalmente más incierta que la armónica (p. ej.
    por batería fuerte), su peso baja por razón de incertidumbre al cuadrado.
    El bajo solo aporta raíz (proyectada sobre el modo polifónico) y nunca entra
    en las probabilidades de calidad, para no diluir séptimas hacia tríadas.
    """
    length = min(
        len(orig_probs),
        len(harm_probs),
        len(bass_probs) if bass_probs is not None else len(orig_probs),
    )
    if length == 0:
        return np.zeros((0, FAMILIES)), np.zeros((0, orig_probs.shape[1]))

    orig = orig_probs[:length]
    harm = harm_probs[:length]
    w_orig, w_harm, w_bass = weights

    f_orig = to_families(orig)
    f_harm = to_families(harm)
    err_orig = max(1.0 - float(f_orig.max(axis=1).mean()), 1e-4)
    err_harm = max(1.0 - float(f_harm.max(axis=1).mean()), 1e-4)
    w_orig_eff = w_orig * min(1.0, (err_harm / err_orig) ** 2)

    harm_silent = f_harm[:, FAMILY_N] > 0.7
    c_orig = np.where(harm_silent, f_orig.max(axis=1), np.maximum(f_orig[:, :FAMILY_N].max(axis=1), 1e-4))
    c_harm = np.where(harm_silent, f_harm.max(axis=1), np.maximum(f_harm[:, :FAMILY_N].max(axis=1), 1e-4))

    poly_parts = [f_orig, f_harm]
    poly_weights = [w_orig_eff * (c_orig ** 2), w_harm * (c_harm ** 2)]
    poly_sum = np.sum(poly_weights, axis=0)[:, None]
    poly_families = sum(w[:, None] * f for w, f in zip(poly_weights, poly_parts)) / poly_sum

    parts = list(poly_parts)
    part_weights = list(poly_weights)
    if bass_probs is not None and w_bass > 0:
        f_bass = to_families(bass_probs[:length])
        c_bass = np.where(harm_silent, 0.0, np.maximum(f_bass[:, :FAMILY_N].max(axis=1), 1e-4))
        parts.append(_project_bass_root(poly_families, f_bass))
        part_weights.append(w_bass * (c_bass ** 2))

    weight_sum = np.sum(part_weights, axis=0)[:, None]
    families = sum(w[:, None] * f for w, f in zip(part_weights, parts)) / weight_sum
    quality_probs = (w_orig_eff * orig + w_harm * harm) / max(w_orig_eff + w_harm, 1e-9)
    return families, quality_probs


def decode_segments(
    families: np.ndarray,
    large_probs: np.ndarray,
    large_vocabulary: bool = LARGE_VOCABULARY,
) -> list[dict]:
    path = smooth(families, CHANGE_PENALTY)
    if not large_vocabulary:
        return path_to_segments(path, lambda family, _: simple_label(family))
    return path_to_segments(
        path, lambda family, frames: assign_quality(family, large_probs[frames], QUALITY_MARGIN)
    )


def smooth(probs: np.ndarray, change_penalty: float = CHANGE_PENALTY) -> np.ndarray:
    """
    Camino óptimo en espacio de probabilidad sobre [T, estados].

    Maximiza la probabilidad acumulada menos `change_penalty` por cada cambio
    de acorde. En [0, 1] el costo no depende del número de estados y ningún
    frame aislado aporta más de 1.0, así que un blip no vence a `change_penalty > 1`
    mientras los acordes reales cortos con notas compartidas sí sobreviven.
    """
    frames, states = probs.shape
    if frames == 0:
        return np.empty(0, dtype=np.int64)

    dp = np.empty((frames, states), dtype=np.float64)
    back = np.empty((frames, states), dtype=np.int32)
    dp[0] = probs[0]
    indices = np.arange(states, dtype=np.int32)

    for t in range(1, frames):
        prev = dp[t - 1]
        best = int(prev.argmax())
        switch = prev[best] - change_penalty
        stay = prev >= switch
        dp[t] = np.where(stay, prev, switch) + probs[t]
        back[t] = np.where(stay, indices, best)

    path = np.empty(frames, dtype=np.int64)
    path[-1] = int(dp[-1].argmax())
    for t in range(frames - 2, -1, -1):
        path[t] = back[t + 1, path[t + 1]]
    return path


def beat_pool(probs: np.ndarray, beats: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """
    Promedia las probabilidades dentro de cada intervalo entre beats.

    Devuelve (probabilidades por beat [B, estados], índice de beat por frame [T])
    para poder decodificar por beats y volver a expandir a frames.
    """
    times = np.arange(probs.shape[0]) * FRAME_SECONDS
    owner = np.searchsorted(beats, times, side="right")
    pooled = np.zeros((owner.max() + 1, probs.shape[1]))
    np.add.at(pooled, owner, probs)
    counts = np.bincount(owner, minlength=pooled.shape[0])
    used = counts > 0
    pooled[used] /= counts[used, None]
    # Un intervalo sin frames (beats más juntos que un frame) hereda uniforme.
    pooled[~used] = 1.0 / probs.shape[1]
    return pooled, owner


def family_label(family: int) -> str:
    if family == FAMILY_N:
        return "N"
    root, kind = kind_of_family(family)
    return ROOTS[root] if kind == "maj" else f"{ROOTS[root]}:{kind}"


def simple_label(family: int) -> str:
    """Solo mayor o menor, según la tercera: el aumentado es mayor, el disminuido menor."""
    if family == FAMILY_N:
        return "N"
    root, kind = kind_of_family(family)
    return f"{ROOTS[root]}:min" if kind in ("min", "dim") else ROOTS[root]


def assign_quality(family: int, large_probs: np.ndarray, margin: float) -> str:
    """
    Calidad de un segmento cuya familia ya está decidida.

    Suma la masa de cada calidad compatible (misma raíz, misma familia) en
    todo el segmento. La tríada gana salvo que otra la supere por `margin`:
    así una séptima necesita evidencia sostenida, no un par de frames.
    """
    if family == FAMILY_N:
        return "N"
    root, kind = kind_of_family(family)
    mass = large_probs.sum(axis=0)

    # La tríada de cada familia se llama igual que la familia: maj, min, aug, dim.
    triad = kind
    compatible = [q for q in QUALITIES if KIND_OF[q] == kind]
    scores = {q: mass[root * len(QUALITIES) + QUALITIES.index(q)] for q in compatible}
    best = max(scores, key=scores.get)

    quality = best if scores[best] > margin * scores[triad] else triad
    return ROOTS[root] if quality == "maj" else f"{ROOTS[root]}:{quality}"


def path_to_segments(
    path: np.ndarray, label: "Callable[[int, slice], str]"
) -> list[dict]:
    """Agrupa frames consecutivos del mismo estado en segmentos etiquetados."""
    segments: list[dict] = []
    start = 0
    for i in range(1, len(path) + 1):
        if i == len(path) or path[i] != path[start]:
            chord = label(int(path[start]), slice(start, i))
            if segments and segments[-1]["chord"] == chord:
                segments[-1]["end"] = round(i * FRAME_SECONDS, 3)
            else:
                segments.append(
                    {
                        "start": round(start * FRAME_SECONDS, 3),
                        "end": round(i * FRAME_SECONDS, 3),
                        "chord": chord,
                    }
                )
            start = i
    return segments



# ---------------------------------------------------------------------------
# Repaso con los stems: quinta aumentada de paso y nota del bajo
#
# BTC no distingue una quinta aumentada sin tercera (D–A#) de un mayor sin
# quinta (A#–D): son las mismas notas, y siempre dice A#. Las notas del tramo
# tampoco bastan: un A# en primera inversión (A#/D) suena igual. Lo que lo
# decide es el contexto, la línea cromática D# → D → C# de un acorde de paso.
#
# Medido en tests/powerchords/: las quintas solas (power chords) NO se pueden
# sacar así. En GuitarSet las tríadas reales tienen la tercera tan débil en el
# cromagrama como los power chords distorsionados, y cualquier umbral que los
# encontrara convertía el 25–40% de las tríadas. Hace falta transcribir notas.
# ---------------------------------------------------------------------------

# Stems donde está la armonía. Con 4 stems es "other"; con 6, guitarra y
# piano salen de "other" y se vuelven a sumar.
HARMONIC_STEMS = ("guitar", "piano", "other")
CHROMA_HOP = 512

# Sobre el perfil de notas del tramo, relativo a su nota más fuerte.
SHARP_FIFTH_ROOT_MIN = 0.4
SHARP_FIFTH_FIFTH_MAX = 0.3

# El bajo se muestra (A#/D) solo si es la tercera o la quinta del acorde y
# suena en el 75% del tramo. Medido en tests/bass/ contra Billboard: muestra
# 49 s de inversiones con 71% de acierto y encuentra el 15% de las reales;
# majmin_inv .710 → .729, la raíz no cambia. Conservador, como las séptimas:
# un bajo inventado choca al tocar encima. La nota más grave de guitarra y
# piano cuando el bajo calla no sirve: inventaba inversiones en GuitarSet.
BASS_STEM = "bass"
BASS_LOUD = 0.1  # fracción del percentil 90 de energía del stem: por debajo, calla
BASS_SHARE = 0.75
BASS_DEGREES = {"maj": {4: "3", 7: "5"}, "min": {3: "b3", 7: "5"}}


def harmonic_chroma(stems: dict[str, Path], tuning_cents: float | None) -> np.ndarray | None:
    """
    Cromagrama [12, T] de la suma de los stems armónicos, sin normalizar por
    frame: cada stem pesa según su energía, así un piano en silencio no
    aporta ruido amplificado. Sin voz ni batería, que meten notas que el
    acompañamiento no toca.
    """
    import librosa

    total = None
    for name in HARMONIC_STEMS:
        if name not in stems:
            continue
        chroma = librosa.feature.chroma_cqt(
            y=load_audio(stems[name]), sr=SAMPLE_RATE, hop_length=CHROMA_HOP,
            tuning=(tuning_cents or 0.0) / 100, norm=None,
        )
        if total is None:
            total = chroma
        else:
            frames = min(total.shape[1], chroma.shape[1])
            total = total[:, :frames] + chroma[:, :frames]
    return total


def bass_notes(stems: dict[str, Path], tuning_cents: float | None) -> np.ndarray | None:
    """
    La nota del bajo por frame (clase de altura, -1 si calla), con el mismo
    paso que `harmonic_chroma`.

    Del CQT entre E1 y E4, no del cromagrama: el cromagrama suma octavas y
    ahí los armónicos del bajo (la quinta es el tercero) pesan como notas.
    """
    import librosa

    if BASS_STEM not in stems:
        return None
    magnitude = np.abs(librosa.cqt(
        load_audio(stems[BASS_STEM]), sr=SAMPLE_RATE, hop_length=CHROMA_HOP,
        fmin=librosa.note_to_hz("E1"), n_bins=36, bins_per_octave=12,
        tuning=(tuning_cents or 0.0) / 100,
    ))
    energy = magnitude.sum(axis=0)
    notes = (magnitude.argmax(axis=0) + ROOTS.index("E")) % 12
    return np.where(energy >= BASS_LOUD * np.percentile(energy, 90), notes, -1)


def with_bass(chord: str, notes: np.ndarray) -> str:
    """La etiqueta con su bajo ("A#/3") si el bajo del tramo es su tercera o su quinta."""
    name, _, quality = chord.partition(":")
    notes = notes[notes >= 0]
    if name not in ROOTS or "(" in quality or len(notes) == 0:
        return chord
    counts = np.bincount(notes, minlength=12)
    bass = int(counts.argmax())
    if counts[bass] < BASS_SHARE * len(notes):
        return chord
    kind = "min" if quality in MINOR_THIRD else "maj"
    degree = BASS_DEGREES[kind].get((bass - ROOTS.index(name)) % 12)
    return f"{chord}/{degree}" if degree else chord


def sharp_fifth_root(chord: str, profile: np.ndarray) -> int | None:
    """
    Si el tramo puede ser una quinta aumentada sin tercera, su raíz.

    Un mayor cuya tercera es la nota dominante y sin quinta: A# con D al
    frente y sin F son D y La#. Solo es candidato; falta el contexto.
    """
    if chord not in ROOTS or profile.max() <= 0:
        return None
    level = profile / profile.max()
    root = ROOTS.index(chord)
    third = (root + 4) % 12
    if (
        int(level.argmax()) == third
        and level[root] >= SHARP_FIFTH_ROOT_MIN
        and level[(root + 7) % 12] <= SHARP_FIFTH_FIFTH_MAX
    ):
        return third
    return None


def _root(chord: str) -> int | None:
    name = chord.partition(":")[0]
    return ROOTS.index(name) if name in ROOTS else None


def refine_with_stems(
    segments: list[dict], chroma: np.ndarray | None, bass: np.ndarray | None = None
) -> list[dict]:
    """
    Marca como X:(1,#5) los acordes de paso en una línea cromática y añade el
    bajo a los acordes invertidos.

    El candidato a quinta aumentada tiene que estar a medio tono de sus dos
    vecinos, uno por arriba y otro por abajo (D# → D(#5) → C#). Sin esa línea,
    las mismas notas son un mayor en primera inversión y se dejan como estaban.
    """
    frames_per_second = SAMPLE_RATE / CHROMA_HOP

    def frames(segment: dict) -> slice:
        start = int(segment["start"] * frames_per_second)
        return slice(start, max(start + 1, int(segment["end"] * frames_per_second)))

    output = [dict(s) for s in segments]
    if chroma is not None and chroma.shape[1] > 0:
        voiced = [i for i, s in enumerate(segments) if s["chord"] != "N"]
        for k, i in enumerate(voiced[1:-1], start=1):
            window = chroma[:, frames(segments[i])]
            if window.shape[1] == 0:
                continue
            root = sharp_fifth_root(segments[i]["chord"], window.mean(axis=1))
            if root is None:
                continue
            neighbours = {_root(segments[voiced[k - 1]]["chord"]), _root(segments[voiced[k + 1]]["chord"])}
            if neighbours == {(root + 1) % 12, (root - 1) % 12}:
                output[i]["chord"] = f"{ROOTS[root]}:(1,#5)"

    if bass is not None:
        for segment in output:
            segment["chord"] = with_bass(segment["chord"], bass[frames(segment)])
    return output
