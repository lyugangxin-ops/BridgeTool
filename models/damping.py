"""Rayleigh damping for the full transient solver (Hz, percent, s)."""
from __future__ import annotations
import hashlib
import math
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RayleighDamping:
    f1_hz: float
    f2_hz: float
    zeta_percent: float

    def __post_init__(self):
        if not all(math.isfinite(x) for x in (self.f1_hz, self.f2_hz, self.zeta_percent)):
            raise ValueError('Frequenzen und Dämpfungsmaß müssen endlich sein.')
        if not 0 < self.f1_hz < self.f2_hz:
            raise ValueError('Es muss 0 < f₁ < f₂ gelten.')
        if not 0 < self.zeta_percent < 100:
            raise ValueError('Das Dämpfungsmaß muss zwischen 0 und 100 % liegen.')

    @property
    def alpha(self) -> float:
        return 4 * math.pi * (self.zeta_percent / 100) * self.f1_hz * self.f2_hz / (self.f1_hz + self.f2_hz)

    @property
    def beta(self) -> float:
        return (self.zeta_percent / 100) / (math.pi * (self.f1_hz + self.f2_hz))

    def ratio_percent(self, f_hz: float) -> float:
        if not math.isfinite(f_hz) or f_hz <= 0:
            raise ValueError('Die Frequenz muss positiv und endlich sein.')
        omega = 2 * math.pi * f_hz
        return 50 * (self.alpha / omega + self.beta * omega)

    def parameters(self) -> dict:
        return dict(damping_alpha=self.alpha, damping_beta=self.beta,
                    damping_f1_hz=self.f1_hz, damping_f2_hz=self.f2_hz,
                    damping_zeta_percent=self.zeta_percent)


def model_digest(model: str | Path) -> str:
    return hashlib.sha256(Path(model).read_bytes()).hexdigest()


def damping_series_id(parameters: dict) -> str:
    model_hash = parameters.get('damping_model_hash', '')
    if all(k in parameters for k in ('damping_f1_hz','damping_f2_hz','damping_zeta_percent')):
        values = [parameters[k] for k in ('damping_f1_hz','damping_f2_hz','damping_zeta_percent')]
    else:
        values = list(solver_coefficients(parameters))
    identity = hashlib.sha256((str(model_hash)+'|'+'|'.join(f'{float(v):.17g}' for v in values)).encode()).hexdigest()[:16]
    return f'Rayleigh_{identity}'


def damping_output_base(base: str | Path, model_hash: str, damping: RayleighDamping) -> Path:
    """Logical series index; physical results live under the speed folder."""
    from .result_series import project_result_root
    from .result_paths import series_index_root
    return series_index_root(project_result_root(base), damping_series_id({**damping.parameters(),'damping_model_hash':model_hash}))


def solver_coefficients(parameters: dict) -> tuple[float, float]:
    if str(parameters.get('analysis_type', 'transient')).lower() == 'static':
        return 0., 0.
    a = float(parameters.get('damping_alpha', 0.))
    b = float(parameters.get('damping_beta', 0.))
    if not all(math.isfinite(x) and x >= 0 for x in (a, b)):
        raise ValueError('Rayleigh-Koeffizienten müssen endlich und nichtnegativ sein.')
    return a, b


def damping_compatible(apdl_file: Path, metadata: dict, parameters: dict) -> bool:
    """Reject differing coefficients; missing legacy metadata is not evidence of damping."""
    import re
    if str(parameters.get('analysis_type', 'transient')).lower() == 'static':
        return True
    expected = solver_coefficients(parameters)
    actual = []
    try:
        content = ''
        if Path(apdl_file).is_file():
            with Path(apdl_file).open(encoding='utf-8', errors='replace') as handle:
                # BridgeTool writes both commands in the solver header.
                content = handle.read(65536)
        for command, key in [('ALPHAD','damping_alpha'), ('BETAD','damping_beta')]:
            matches = re.findall(r'^\s*' + command + r'\s*,\s*([^,!\s]+)', content, re.I | re.M)
            value = float(matches[-1].replace('D','E').replace('d','e')) if matches else metadata.get(key)
            # Preserve compatibility with legacy undamped results only if neither value is requested.
            if value is None:
                if any(expected):
                    return False
                value = 0.
            actual.append(float(value))
    except (ValueError, TypeError, OSError):
        return False
    return all(math.isclose(x,y,rel_tol=1e-10,abs_tol=1e-14) for x,y in zip(actual,expected))
