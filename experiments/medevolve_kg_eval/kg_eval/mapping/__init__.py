"""Mapping precision: LLM judges score a stratified random sample of the alignment links an update added to the
KG (alias → MeSH / local concept, BROADER / NARROWER / RELATED between concepts).

Kept from MedKGent's triple assessment (`kg_eval.claims`): the four-level scale (valid = score ≥ 2), the
two-line answer ('Analysis: …', then the scores joined by ' $ '), several items per call, judges not of the
pipeline's model family, pairwise agreement.

Changes, because a link is not stated in the article (Modules 3/4 decide it by comparing the mention with the
target concept):
- Per item the judge sees the excerpt around the head term and the target concept (names, definition, tree
  position), not the whole article.
- Items are numbered and the score line names them ('[1] 3.0 $ [2] 2.0'), so an answer with a score missing
  keeps the scores it has; the missing items are asked again, regrouped, in a later round.
- The population is the links of Δ = G_T − G_0 that are alignment decisions (an alias that only repeats the
  label of the concept created for it is left out), sampled by stratum; population validity = Σ W_h p_h with
  a 95% CI.
"""
