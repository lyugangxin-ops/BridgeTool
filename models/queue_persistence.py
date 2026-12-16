"""Durable, versioned storage for committed analysis-task snapshots (no solver state)."""
from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from dataclasses import asdict

from .damping import RayleighDamping

VERSION = 1
KINDS = {"cases", "convergence", "search", "lm71"}
STATUSES = {"Bereit", "Wartend", "Läuft", "Abgeschlossen", "Fehler", "Gestoppt", "Nicht gestartet", "Unterbrochen"}
REQUIRED = {"kind", "train", "speed", "track", "axles", "spacing", "load", "speed_step", "types", "case", "search", "step", "damping", "damping_hash", "dt_count", "dt_sync"}


def pending_task_ids(order, states):
    """Completed jobs stay completed until the user explicitly resets/edits them."""
    return [ident for ident in order if states.get(ident) != "Abgeschlossen"]


def save_queue(path, tasks, order, states, serial, active, *, model="", output=""):
    records = []
    for ident, task in tasks.items():
        data = copy.deepcopy(task)
        damping = data.get("damping")
        data["damping"] = asdict(damping) if damping is not None else None
        records.append({"id": ident, "snapshot": data, "status": states.get(ident, "Bereit")})
    payload = {"version": VERSION, "tasks": records, "order": list(order), "serial": serial,
               "active": active, "model": model, "output": output}
    # Serialize before touching the destination; replace only after a full flush.
    raw = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def load_queue(path):
    def invalid_constant(value):
        raise ValueError(f"Ungültige JSON-Zahl: {value}")
    with Path(path).open(encoding="utf-8") as handle:
        payload = json.load(handle, parse_constant=invalid_constant)
    if not isinstance(payload, dict) or payload.get("version") != VERSION:
        raise ValueError("Unbekannte Auftragslisten-Version.")
    tasks, states = {}, {}
    for entry in payload["tasks"]:
        ident, data = entry["id"], entry["snapshot"]
        if type(ident) is not int or ident < 1 or ident in tasks:
            raise ValueError("Ungültige oder doppelte Auftrags-ID.")
        if not isinstance(data, dict) or not REQUIRED <= data.keys() or data["kind"] not in KINDS:
            raise ValueError(f"Ungültiger Auftrag {ident}.")
        if not isinstance(data["case"], dict) or not isinstance(data["search"], list) or not data["search"] or not all(isinstance(s, dict) for s in data["search"]):
            raise ValueError(f"Ungültige Profile für Auftrag {ident}.")
        if type(data["step"]) is not int or not 0 <= data["step"] < len(data["search"]):
            raise ValueError(f"Ungültiger Suchschritt für Auftrag {ident}.")
        if not isinstance(data["types"], list) or not all(t in ("static", "transient") for t in data["types"]):
            raise ValueError(f"Ungültige Analyseart für Auftrag {ident}.")
        for key in ("train", "speed", "damping_hash", "dt_sync"):
            if not isinstance(data[key], str):
                raise ValueError(f"Ungültiger Parameter {key} für Auftrag {ident}.")
        for key in ("track", "axles", "dt_count"):
            if type(data[key]) is not int:
                raise ValueError(f"Ungültiger Parameter {key} für Auftrag {ident}.")
        for key in ("spacing", "load", "speed_step"):
            if type(data[key]) not in (int, float):
                raise ValueError(f"Ungültiger Parameter {key} für Auftrag {ident}.")
        data["types"] = tuple(data["types"])
        if data["damping"] is not None:
            data["damping"] = RayleighDamping(**data["damping"])
        status = entry["status"]
        if status not in STATUSES:
            raise ValueError(f"Ungültiger Status für Auftrag {ident}.")
        # Never resume a process or trust an in-flight job as completed.
        states[ident] = {"Läuft": "Unterbrochen", "Gestoppt": "Unterbrochen",
                         "Wartend": "Bereit", "Nicht gestartet": "Bereit"}.get(status, status)
        tasks[ident] = data
    order = payload["order"]
    if not isinstance(order, list) or len(order) != len(tasks) or set(order) != set(tasks):
        raise ValueError("Ungültige Auftragsreihenfolge.")
    if any(st["kind"] == "lm71" for st in tasks.values()):
        from .lm71_queue import valid_order
        if not valid_order(tasks, order):
            raise ValueError("Ungültige LM71-Abhängigkeit.")
    serial = payload["serial"]
    if type(serial) is not int or serial < max(tasks, default=0):
        raise ValueError("Ungültige Auftragsnummer.")
    active = payload.get("active")
    if active not in tasks or tasks[active]["kind"] == "lm71":
        active = next((i for i in order if tasks[i]["kind"] != "lm71"), None)
    model, output = payload.get("model", ""), payload.get("output", "")
    if not isinstance(model, str) or not isinstance(output, str):
        raise ValueError("Ungültige Projektpfade.")
    return dict(tasks=tasks, order=order, states=states, serial=serial, active=active, model=model, output=output)
