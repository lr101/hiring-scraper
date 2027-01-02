from __future__ import annotations

VERSION = 'v3-evidence-8'

COMPONENT_WEIGHTS: dict[str, float] = {
    'duties': 0.32,
    'must': 0.28,
    'nice': 0.06,
    'role': 0.17,
    'domain': 0.17,
}

SUPPORT_LOW = 0.02
SUPPORT_HIGH = 0.995
PRIOR_WEIGHT = 0.5
PRIOR = 0.25

DIRECT_SUPPORT = 0.65
PARTIAL_SUPPORT = 0.3

ROLE_SOURCE_FACTORS: dict[str, float] = {
    'desired': 1.0,
    'secondary': 0.85,
    'past': 0.7,
    'past_excluded': 0.4,
}

SENIORITY_STEP_UP: tuple[float, ...] = (0.0, 0.0, 7.0, 4.0, 5.0, 5.0)
SENIORITY_STEP_DOWN = 3.0

SOFT_PENALTIES: dict[str, float] = {
    'work_style_mismatch': 4.0,
    'employment_type_mismatch': 8.0,
    'formal_prerequisite_max': 6.0,
    'language_visa_flag_max': 5.0,
    'total_soft_penalty_cap': 20.0,
}

MUST_GAP_MIN_REQUIREMENTS = 3
MUST_GAP_MIN_COVERAGE = 0.5
MUST_GAP_BASE_PENALTY = 2.0
MUST_GAP_MAX_PENALTY = 50.0
MUST_GAP_SCORE_CEILINGS: tuple[float, float] = (45.0, 60.0)

CALIBRATION_KNOTS: tuple[tuple[float, float], ...] = (
    (-8.0, 0.0),
    (-2.0, 4.0),
    (0.0, 10.0),
    (1.0, 14.0),
    (2.0, 17.0),
    (3.0, 20.0),
    (5.0, 23.0),
    (7.5, 27.0),
    (16.32, 39.7),
    (32.54, 46.27),
    (58.35, 63.84),
    (70.0, 68.71),
    (78.55, 71.91),
    (86.1, 78.23),
    (89.95, 83.0),
    (91.63, 85.08),
    (98.39, 96.17),
    (100.0, 100.0),
)
CALIBRATION_TAIL_SLOPE = 0.5
LUNA_CALIBRATION_KNOTS: tuple[tuple[float, float], ...] = (
    (-8.0, 0.0), (-2.0, 3.0), (0.0, 5.0), (5.0, 10.0), (10.0, 16.0), (15.0, 22.0), (21.0, 30.0),
    (30.0, 45.0), (39.58, 60.97), (53.97, 68.17), (55.74, 69.62), (59.09, 76.62),
    (63.8, 86.45), (70.16, 90.97), (78.64, 96.51), (100.0, 100.0),
)

STATIC_CALIBRATION_KNOTS: tuple[tuple[float, float], ...] = (
    (-8.0, 0.0), (-2.0, 4.0), (0.0, 10.0), (1.0, 14.0), (2.0, 17.0), (3.0, 20.0), (5.0, 23.0), (7.5, 27.0),
    (21.25, 29.17), (26.94, 34.52), (38.3, 50.27), (52.55, 63.99), (57.07, 66.02), (71.65, 80.18),
    (74.42, 82.81), (80.91, 87.82), (91.09, 96.99), (100.0, 100.0),
)

LANGUAGE_BOOST_FLOOR = 80
DIRECTION_BOOST_FLOOR = 45

TIER_RECOMMENDED_MIN = 65
TIER_POSSIBLE_MIN = 30
