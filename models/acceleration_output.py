"""Shared RST output policy for generation, reuse and postprocessing."""

DIRECT_ACCELERATION = "DPF acceleration"
NO_ACCELERATION = "Nicht ausgewählt"
STATIC_ACCELERATION = "Nicht definiert (statische Analyse)"


def needs_acceleration(parameters: dict) -> bool:
    if str(parameters.get("analysis_type", "transient")).strip().lower() == "static":
        return False
    selected = {str(v).strip().lower() for v in parameters.get("selected_results", []) if str(v).strip()}
    # Existing speed-search algorithms always evaluate Uz and Az. The convergence
    # archive also stores both independently, irrespective of its retention metric.
    return (
        not selected or "acceleration" in selected
        or bool(parameters.get("direct_acceleration_required", False))
        or str(parameters.get("analysis_workflow", "")).lower() == "search"
        or str(parameters.get("analysis_scope", "")).lower() == "range"
        or bool(parameters.get("dt_convergence_mode", False))
        or str(parameters.get("time_step_mode", "")).lower() == "convergence"
    )


def output_categories(parameters: dict, base_categories) -> tuple[str, ...]:
    categories = [str(x).upper() for x in base_categories if str(x).upper() != "A"]
    if needs_acceleration(parameters):
        categories.insert(1 if "NSOL" in categories else 0, "A")
    return tuple(dict.fromkeys(categories))
