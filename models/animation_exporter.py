"""
BridgeTool Animation Export

Erzeugt eine schematische GIF- oder MP4-Animation aus dem gespeicherten
Ergebnisverlauf. Die numerischen Werte und Zeiten stammen aus der RST-Datei;
die dargestellte Brückenform ist die gleiche vereinfachte Vorschau wie im GUI.

Benötigte Pakete:
    python -m pip install matplotlib pillow
Optional für MP4:
    ffmpeg
"""

from __future__ import annotations

from pathlib import Path

from models.result_reader import ResultSummary


class AnimationExportError(RuntimeError):
    pass


def export_animation(
    summary: ResultSummary,
    parameters: dict,
    output_file: Path,
    *,
    maximum_frames: int = 300,
    frames_per_second: int = 20,
) -> Path:
    try:
        import matplotlib.pyplot as plt
        import numpy as np
        from matplotlib.animation import FuncAnimation, PillowWriter
    except ImportError as exc:
        raise AnimationExportError(
            "matplotlib oder Pillow ist nicht installiert. "
            "Installation: python -m pip install matplotlib pillow"
        ) from exc

    output_file = Path(output_file)
    output_file.parent.mkdir(parents=True, exist_ok=True)

    mode = str(parameters.get("displacement_mode", "TOTAL")).upper()
    history = summary.displacement_history_mm.get(mode)

    if not history:
        raise AnimationExportError(
            f"Kein Verschiebungsverlauf für {mode} vorhanden."
        )

    times = summary.result_times_s
    number_of_sets = min(len(history), len(times))

    if number_of_sets < 2:
        raise AnimationExportError(
            "Für eine Animation sind mindestens zwei Ergebnissätze erforderlich."
        )

    frame_count = min(maximum_frames, number_of_sets)
    frame_indices = np.linspace(
        0,
        number_of_sets - 1,
        frame_count,
        dtype=int,
    )

    span = 1.0
    deck_x = np.linspace(0.0, span, 160)
    deck_y = np.zeros_like(deck_x)
    arch_y = 0.34 * (1.0 - (2.0 * deck_x - 1.0) ** 2)

    maximum_displacement = max(abs(float(value)) for value in history) or 1.0

    figure, axis = plt.subplots(figsize=(10, 4.8))
    axis.set_xlim(-0.15, 1.15)
    axis.set_ylim(-0.24, 0.48)
    axis.set_aspect("equal", adjustable="box")
    axis.set_xlabel("Normierte Brückenlänge")
    axis.set_ylabel("Schematische Darstellung")
    axis.grid(True, linewidth=0.5, alpha=0.25)

    axis.plot(deck_x, deck_y, linewidth=3.0, label="Fahrbahn")
    axis.plot(deck_x, arch_y, linewidth=3.0, label="Bogen")

    hanger_positions = np.linspace(0.07, 0.93, 13)
    for position in hanger_positions:
        arch_value = 0.34 * (1.0 - (2.0 * position - 1.0) ** 2)
        axis.plot(
            [position, position],
            [0.0, arch_value],
            linewidth=0.8,
            alpha=0.65,
        )

    deformed_line, = axis.plot(
        deck_x,
        deck_y,
        linestyle="--",
        linewidth=2.0,
        label="Verformt (überhöht)",
    )
    train_marker, = axis.plot(
        [],
        [],
        marker="s",
        markersize=12,
        linestyle="None",
        label="Zugposition",
    )
    info_text = axis.text(
        0.02,
        0.95,
        "",
        transform=axis.transAxes,
        va="top",
        fontsize=10,
    )
    axis.legend(loc="lower center", ncol=3)

    train_name = str(parameters.get("train", "HSLM"))
    speed = float(parameters.get("speed_kmh", 0.0))

    def update(frame_number: int):
        set_index = int(frame_indices[frame_number])
        displacement = float(history[set_index])
        time_value = float(times[set_index])

        normalized_amplitude = displacement / maximum_displacement
        deformation = -0.10 * normalized_amplitude * (
            4.0 * deck_x * (1.0 - deck_x)
        )
        deformed_line.set_data(deck_x, deformation)

        progress = set_index / max(number_of_sets - 1, 1)
        train_x = -0.08 + 1.16 * progress
        train_marker.set_data([train_x], [0.035])

        info_text.set_text(
            f"{train_name} | {speed:.1f} km/h\n"
            f"Set {set_index + 1}/{number_of_sets} | "
            f"t = {time_value:.4f} s | "
            f"{mode} = {displacement:.3f} mm"
        )

        return deformed_line, train_marker, info_text

    animation = FuncAnimation(
        figure,
        update,
        frames=frame_count,
        interval=1000 / max(frames_per_second, 1),
        blit=False,
    )

    suffix = output_file.suffix.lower()

    try:
        if suffix == ".mp4":
            try:
                from matplotlib.animation import FFMpegWriter
                writer = FFMpegWriter(fps=frames_per_second, bitrate=1800)
                animation.save(str(output_file), writer=writer, dpi=130)
            except Exception as exc:
                raise AnimationExportError(
                    "MP4-Export ist fehlgeschlagen. "
                    "Bitte ffmpeg installieren oder GIF auswählen. "
                    f"Details: {exc}"
                ) from exc
        else:
            if suffix != ".gif":
                output_file = output_file.with_suffix(".gif")
            writer = PillowWriter(fps=frames_per_second)
            animation.save(str(output_file), writer=writer, dpi=110)
    finally:
        plt.close(figure)

    return output_file
