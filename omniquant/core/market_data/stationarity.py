"""Stationarity tests: Augmented Dickey-Fuller with MacKinnon (1994/2010) p-values, and the Hurst exponent."""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy.stats import norm

# MacKinnon (1994) response-surface coefficients for the constant-only ADF regression, one series
# (as tabulated in statsmodels.tsa.adfvalues).
_TAU_MAX = 2.74
_TAU_MIN = -18.83
_TAU_STAR = -1.61
_SMALLP = np.array([2.1659, 1.4412, 3.8269]) * np.array([1.0, 1.0, 1e-2])
_LARGEP = np.array([1.7339, 9.3202, -1.2745, -1.0368]) * np.array([1.0, 1e-1, 1e-1, 1e-2])


def mackinnon_p(tau: float) -> float:
    if tau > _TAU_MAX:
        return 1.0
    if tau < _TAU_MIN:
        return 0.0
    coeffs = _SMALLP if tau <= _TAU_STAR else _LARGEP
    return float(norm.cdf(np.polyval(coeffs[::-1], tau)))


@dataclass(frozen=True, slots=True)
class AdfResult:
    statistic: float
    pvalue: float
    lags: int
    nobs: int


def _ols_t_and_aic(X: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ beta
    n, k = X.shape
    ssr = float(resid @ resid)
    sigma2 = ssr / (n - k)
    cov = sigma2 * np.linalg.inv(X.T @ X)
    t = float(beta[1] / math.sqrt(cov[1, 1]))
    llf = -n / 2 * (math.log(2 * math.pi) + math.log(ssr / n) + 1)
    return t, -2 * llf + 2 * k


def adf(series: np.ndarray, maxlag: int | None = None) -> AdfResult:
    """ADF test with constant; lag order chosen by AIC on a common sample (as statsmodels ``autolag='AIC'``)."""
    x = np.asarray(series, dtype=np.float64)
    nobs = len(x)
    if nobs < 20 or not np.all(np.isfinite(x)):
        raise ValueError("ADF needs at least 20 finite observations")
    if maxlag is None:
        maxlag = int(math.ceil(12.0 * (nobs / 100.0) ** 0.25))
        maxlag = min(nobs // 2 - 2, maxlag)
    dx = np.diff(x)

    def design(lag: int, start: int) -> tuple[np.ndarray, np.ndarray]:
        y = dx[start:]
        cols = [np.ones(len(y)), x[start:-1]]
        for i in range(1, lag + 1):
            cols.append(dx[start - i:len(dx) - i])
        return np.column_stack(cols), y

    best_aic, best_lag = math.inf, 0
    for lag in range(maxlag + 1):
        X, y = design(lag, maxlag)
        _, aic = _ols_t_and_aic(X, y)
        if aic < best_aic:
            best_aic, best_lag = aic, lag
    X, y = design(best_lag, best_lag)
    t, _ = _ols_t_and_aic(X, y)
    return AdfResult(t, mackinnon_p(t), best_lag, len(y))


def hurst(series: np.ndarray, max_lag: int = 100) -> float:
    """Hurst exponent from the scaling of lagged-difference dispersion: std(x_{t+τ} − x_t) ∝ τ^H."""
    x = np.asarray(series, dtype=np.float64)
    max_lag = min(max_lag, len(x) // 4)
    if max_lag < 4:
        raise ValueError("series too short for Hurst estimation")
    lags = np.arange(2, max_lag)
    tau = np.array([np.std(x[lag:] - x[:-lag]) for lag in lags])
    mask = tau > 0
    if mask.sum() < 3:
        return 0.5
    slope, _ = np.polyfit(np.log(lags[mask]), np.log(tau[mask]), 1)
    return float(slope)
