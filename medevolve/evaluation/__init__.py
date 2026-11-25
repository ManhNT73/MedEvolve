"""Evaluation of the paper's configurations (§2 "Experimental Setup and Metrics").

`metrics` (N_con, N_rel, A_align), `relation_review` (blinded P_supp / R_conf protocol) and
`variants` (FULL, WO_ALIGNMENT, WO_VALIDATION; SINGLE_AGENT pending).
"""

from medevolve.evaluation.experiment import ExperimentRun, experiment_metrics, make_runner, run_experiment
from medevolve.evaluation.metrics import (
    AlignmentPrediction,
    GoldMention,
    alignment_accuracy,
    alignment_prediction,
    graph_counts,
)
from medevolve.evaluation.relation_review import (
    accepted_relations,
    build_review_sample,
    cohen_kappa,
    score_reviews,
)
from medevolve.evaluation.review_file import (
    FileReviewer,
    ReviewFile,
    ReviewFileError,
    experiment_identity,
)
from medevolve.evaluation.variants import Variant, lexical_aligner, validation_config_for

__all__ = [
    "AlignmentPrediction",
    "ExperimentRun",
    "FileReviewer",
    "GoldMention",
    "ReviewFile",
    "ReviewFileError",
    "experiment_identity",
    "Variant",
    "accepted_relations",
    "alignment_accuracy",
    "alignment_prediction",
    "build_review_sample",
    "cohen_kappa",
    "graph_counts",
    "lexical_aligner",
    "experiment_metrics",
    "make_runner",
    "run_experiment",
    "score_reviews",
    "validation_config_for",
]
