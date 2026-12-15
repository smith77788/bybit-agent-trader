"""Kalman-filter dynamic hedge ratio and spread z-score for a pair (log prices).

Observation:  y_t = α_t + β_t · x_t + ε_t,      ε_t ~ N(0, R)
State:        [α_t, β_t] = [α_{t−1}, β_{t−1}] + w_t,  w_t ~ N(0, Q),  Q = δ/(1−δ) · I

The spread S_t = y_t − β_t·x_t is tracked with exponentially-weighted mean and variance; the z-score is
(S_t − μ_t)/σ_t. The innovation e_t and its variance give a second, filter-native z (e_t/√F_t).
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True, slots=True)
class KalmanState:
    alpha: float
    beta: float
    spread: float
    zscore: float
    innovation_z: float
    observations: int


class KalmanHedge:
    def __init__(self, delta: float = 1e-6, obs_var: float = 1e-4, ewm_halflife: float = 240.0,
                 warmup: int = 60) -> None:
        if not 0 < delta < 1:
            raise ValueError("delta must be in (0, 1)")
        self.Q = delta / (1 - delta) * np.eye(2)
        self.R = obs_var
        self.theta = np.zeros(2)
        self.P = np.eye(2)
        self._lam = 1 - math.exp(math.log(0.5) / ewm_halflife)
        self.warmup = warmup
        self.n = 0
        self._mu = 0.0
        self._var = 0.0

    def update(self, y: float, x: float) -> KalmanState:
        """Score the new observation against the *prior* hedge ratio, then update the filter.

        Scoring before the update matters: a dislocation must show up in the z-score of the bar that caused
        it, instead of being partly absorbed into α/β first.
        """
        H = np.array([1.0, x])
        P = self.P + self.Q
        prior_beta = float(self.theta[1])
        e = y - float(H @ self.theta)
        F = float(H @ P @ H) + self.R
        spread = y - prior_beta * x
        self.n += 1
        sd = math.sqrt(self._var)
        z = (spread - self._mu) / sd if self.n > self.warmup and sd > 0 else 0.0
        iz = e / math.sqrt(F) if F > 0 else 0.0
        if self.n == 1:
            self._mu, self._var = spread, 0.0
        else:
            d = spread - self._mu
            self._mu += self._lam * d
            self._var = (1 - self._lam) * (self._var + self._lam * d * d)
        K = (P @ H) / F
        self.theta = self.theta + K * e
        self.P = P - np.outer(K, H) @ P
        # adaptive observation noise (EW variance of innovations) keeps the filter calibrated
        self.R = (1 - self._lam) * self.R + self._lam * e * e
        return KalmanState(float(self.theta[0]), float(self.theta[1]), spread, z, iz, self.n)

    @property
    def spread_sd(self) -> float:
        """Exponentially weighted standard deviation of the spread (log units)."""
        return math.sqrt(max(self._var, 0.0))

    @property
    def ready(self) -> bool:
        return self.n >= self.warmup
