"""Budgets de temps des tests : valeurs du plan sur la machine de référence, élargies en CI (machines partagées)."""
from __future__ import annotations

import os

#: Facteur appliqué en CI (``CI`` posé par GitHub Actions) : machines partagées 2 à 4 fois plus lentes.
CI_FACTOR = 3.0


def budget_s(seconds: float) -> float:
    """Budget ``seconds`` de la machine de référence, élargi en CI."""
    return seconds * (CI_FACTOR if os.environ.get("CI", "").strip().lower() in ("1", "true") else 1.0)
