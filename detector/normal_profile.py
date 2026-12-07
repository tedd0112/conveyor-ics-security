"""A from-scratch novelty detector for numeric network-traffic windows.

Fit the feature profile on healthy training runs and calibrate the alert
threshold on separate healthy runs. Score and assess unseen windows after
calibration. The caller prepares the windows and keeps run splits disjoint.

For example, a window might contain poll_count, longest_inter_poll_gap_s,
and median_reply_ms. A window with no replies still has a poll count and a
gap measurement. Its missing reply time can be represented by None.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import ceil, isfinite
from numbers import Real
from pathlib import Path
from statistics import median


Window = Mapping[str, Real | None]
# Rescale raw MAD to approximate the standard deviation of a normal distribution.
NORMAL_MAD_SCALE = 1.4826


def _finite_number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite number.")
    try:
        number = float(value)
    except OverflowError as error:
        raise ValueError(f"{name} is outside the supported numeric range.") from error
    if not isfinite(number):
        raise ValueError(f"{name} must be a finite number.")
    return number


@dataclass(frozen=True)
class FeatureSpec:
    """A feature name and a minimum scoring scale, in the feature's own units."""

    name: str
    minimum_scale: float
    allow_missing: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("A feature name must be a non-empty string.")
        if _finite_number(self.minimum_scale, f"{self.name} minimum scale") <= 0:
            raise ValueError(f"{self.name} minimum scale must be positive.")


@dataclass(frozen=True)
class FeatureEvidence:
    name: str
    observed: float
    normal_center: float
    normal_scale: float
    signed_deviation: float


@dataclass(frozen=True)
class WindowScore:
    score: float
    evidence: tuple[FeatureEvidence, ...]
    missing_features: tuple[str, ...]


@dataclass(frozen=True)
class Assessment:
    window_score: WindowScore
    threshold: float
    is_anomaly: bool


@dataclass(frozen=True)
class _FittedFeature:
    spec: FeatureSpec
    center: float
    scale: float


def _feature_value(window: Window, feature: FeatureSpec) -> float | None:
    if feature.name not in window:
        raise ValueError(f"Window is missing the {feature.name!r} field.")
    value = window[feature.name]
    if value is None and feature.allow_missing:
        return None
    return _finite_number(value, feature.name)


class NormalProfileModel:
    """Score each window by its largest absolute deviation from healthy traffic."""

    def __init__(self, features: Iterable[FeatureSpec]) -> None:
        self.features = tuple(features)
        if not self.features:
            raise ValueError("Provide at least one feature.")
        if len({feature.name for feature in self.features}) != len(self.features):
            raise ValueError("Feature names must be unique.")
        self._profile: tuple[_FittedFeature, ...] = ()
        self._threshold: float | None = None

    @classmethod
    def from_fitted_parameters(
        cls, parameters: Iterable[Mapping[str, object]], threshold: object,
    ) -> NormalProfileModel:
        """Restore a saved model without fitting or recalibrating it."""
        profile = []
        for item in parameters:
            name, allow_missing = item["name"], item["allow_missing"]
            if not isinstance(name, str) or type(allow_missing) is not bool:
                raise ValueError("Saved feature has an invalid name or missing-value setting.")
            spec = FeatureSpec(name, _finite_number(item["minimum_scale"], f"{name} minimum scale"),
                               allow_missing)
            center = _finite_number(item["center"], f"{name} center")
            scale = _finite_number(item["scale"], f"{name} scale")
            if scale < spec.minimum_scale:
                raise ValueError(f"{name} saved scale is below its minimum.")
            profile.append(_FittedFeature(spec, center, scale))
        model = cls(item.spec for item in profile)
        cutoff = _finite_number(threshold, "Saved threshold")
        if cutoff < 0:
            raise ValueError("Saved threshold must be nonnegative.")
        model._profile = tuple(profile)
        model._threshold = cutoff
        return model

    @property
    def threshold(self) -> float | None:
        """The calibrated alert threshold, if calibration has been completed."""
        return self._threshold

    def fitted_parameters(self) -> list[dict[str, str | float | bool]]:
        """Return a fresh copy of the learned profile for a readable model artifact."""
        if not self._profile:
            raise RuntimeError("Fit the model before exporting its parameters.")
        return [
            {
                "name": item.spec.name,
                "minimum_scale": item.spec.minimum_scale,
                "allow_missing": item.spec.allow_missing,
                "center": item.center,
                "scale": item.scale,
            }
            for item in self._profile
        ]

    def fit(self, normal_windows: Iterable[Window]) -> NormalProfileModel:
        """Learn the median and median absolute deviation of each feature."""
        samples: dict[str, list[float]] = {feature.name: [] for feature in self.features}
        for window in normal_windows:
            for feature in self.features:
                value = _feature_value(window, feature)
                if value is not None:
                    samples[feature.name].append(value)

        profile = []
        for feature in self.features:
            values = samples[feature.name]
            if len(values) < 2:
                raise ValueError(f"Provide at least two observed values for {feature.name!r}.")
            center = _finite_number(median(values), f"{feature.name} median")
            mad = median(abs(value - center) for value in values)
            scale = _finite_number(
                max(feature.minimum_scale, NORMAL_MAD_SCALE * mad), f"{feature.name} scale"
            )
            profile.append(_FittedFeature(feature, center, scale))
        self._profile = tuple(profile)
        self._threshold = None
        return self

    def score(self, window: Window) -> WindowScore:
        """Return a score and the contributing features, strongest first."""
        if not self._profile:
            raise RuntimeError("Fit the model before scoring windows.")
        evidence = []
        missing = []
        for feature in self._profile:
            value = _feature_value(window, feature.spec)
            if value is None:
                missing.append(feature.spec.name)
                continue
            deviation = _finite_number(
                (value - feature.center) / feature.scale, f"{feature.spec.name} deviation"
            )
            evidence.append(FeatureEvidence(
                feature.spec.name, value, feature.center, feature.scale, deviation
            ))
        if not evidence:
            raise ValueError("The window contains no observed features to score.")
        evidence.sort(key=lambda item: abs(item.signed_deviation), reverse=True)
        return WindowScore(abs(evidence[0].signed_deviation), tuple(evidence), tuple(missing))

    def calibrate(self, normal_windows: Iterable[Window], *, quantile: float = 0.99) -> float:
        """Set an empirical cutoff using scores from separate healthy runs."""
        if not self._profile:
            raise RuntimeError("Fit the model before calibrating its threshold.")
        quantile = _finite_number(quantile, "Calibration quantile")
        if not 0 < quantile <= 1:
            raise ValueError("Calibration quantile must be greater than 0 and at most 1.")
        scores = sorted(self.score(window).score for window in normal_windows)
        if not scores:
            raise ValueError("Provide healthy calibration windows.")
        # Nearest rank uses an observed score. Ties at the cutoff remain unflagged.
        self._threshold = scores[ceil(quantile * len(scores)) - 1]
        return self._threshold

    def assess(self, window: Window) -> Assessment:
        """Flag scores above the calibrated cutoff without assigning a cause."""
        if self._threshold is None:
            raise RuntimeError("Calibrate the model before assessing windows.")
        result = self.score(window)
        return Assessment(result, self._threshold, result.score > self._threshold)


def load_profile(path: Path, window_ms: int) -> tuple[dict, NormalProfileModel]:
    artifact = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(artifact, dict) or artifact.get("format_version") != 1
            or artifact.get("model") != "normal_profile_max_deviation"
            or artifact.get("window_ms") != window_ms):
        raise ValueError("The saved model format or window duration is incompatible.")
    parameters = artifact.get("features")
    if not isinstance(parameters, list) or not all(isinstance(item, dict) for item in parameters):
        raise ValueError("The saved model must contain a list of feature parameters.")
    return artifact, NormalProfileModel.from_fitted_parameters(parameters, artifact.get("threshold"))
