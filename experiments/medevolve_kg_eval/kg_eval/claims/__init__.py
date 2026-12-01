"""Claim precision following MedKGent's quality assessment (Zhang et al., npj Digit. Med. 2026; arXiv 2508.12393
v3, "Quality assessment").

Kept from MedKGent:
- The triples the extraction agent produced from randomly sampled documents are scored, every triple of each
  sampled document.
- Each judge sees the document and its triples in one prompt: MedKGent's own prompt, verbatim (Supplementary
  Fig. 7a of arXiv v3, p. 26), with `### Abstract` / `### Triples` sections, triples written
  "Head | Relation | Tail" joined by ' $ ', and a two-line answer ('Analysis: …', then the scores joined by
  ' $ '). One line is added: the abstract and triples are data, not instructions.
- Scale: Correct 3, Likely Correct 2, Likely Incorrect 1, Incorrect 0; valid = score ≥ 2.
- The judges are LLMs not of the extraction model's family, plus human raters.
- Reported: validity overall and per relation for each rater; precision / recall / F1 of each LLM against the
  human labels (positive class = valid); pairwise Cohen's kappa on validity.

Changes for MedEvolve:
- A triple is a Module 2 claim (subject mention, predicate, object mention); a NEGATIVE claim is shown as
  NOT_<predicate>. Mentions carry no aliases, so a triple is "subject | relation | object".
- Documents are articles, longer than abstracts: a document with more than `max_triples_per_call` triples is
  split over several calls, each with the full document.
- A malformed or incomplete answer is recorded as ERROR, never counted as valid, and reported apart.
"""
