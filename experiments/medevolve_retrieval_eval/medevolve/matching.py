"""Token matching and document evidence. Python standard library only."""
import collections
import re
import unicodedata

WORD = re.compile(r"\w+", re.UNICODE)
SOFT_GAP = re.compile(r"[\s\-‐‑‒–—]*\Z")
BARRIER = "\0"


def tokens(text):
    """NFC character offsets; punctuation prevents matches across clauses."""
    text = unicodedata.normalize("NFC", text)
    previous = 0
    for m in WORD.finditer(text):
        if previous and not SOFT_GAP.fullmatch(text[previous:m.start()]):
            yield BARRIER, previous, m.start()
        yield m.group().lower(), m.start(), m.end()
        previous = m.end()


def key(text):
    return tuple(t for t, _, _ in tokens(text))


class Matcher:
    """Aho-Corasick automaton over words, with longest non-overlapping hits."""
    def __init__(self, aliases):
        self.next = [{}]
        self.fail = [0]
        self.ends = [[]]
        self.aliases = collections.defaultdict(list)
        for row in aliases:
            k = key(row["alias"])
            if not k:
                continue
            self.aliases[k].append(row)
        for k in self.aliases:
            state = 0
            for word in k:
                if word not in self.next[state]:
                    self.next[state][word] = len(self.next)
                    self.next.append({})
                    self.fail.append(0)
                    self.ends.append([])
                state = self.next[state][word]
            self.ends[state].append(k)
        queue = collections.deque(self.next[0].values())
        while queue:
            state = queue.popleft()
            for word, child in self.next[state].items():
                queue.append(child)
                fallback = self.fail[state]
                while fallback and word not in self.next[fallback]:
                    fallback = self.fail[fallback]
                self.fail[child] = self.next[fallback].get(word, 0)
                self.ends[child].extend(self.ends[self.fail[child]])

    def find(self, text):
        ts = list(tokens(text))
        state = 0
        hits = []
        for pos, (word, _, end) in enumerate(ts):
            while state and word not in self.next[state]:
                state = self.fail[state]
            state = self.next[state].get(word, 0)
            for k in self.ends[state]:
                start = ts[pos - len(k) + 1][1]
                hits.append((start, end, k))
        # Resolve overlapping names once per span, retaining all candidate IDs
        # for a shared alias. Explicit CSV approvals control those IDs.
        hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
        boundary = -1
        for start, end, k in hits:
            if start < boundary:
                continue
            boundary = end
            for row in self.aliases[k]:
                yield start, end, row


def fields(doc, cfg):
    """Use sections OR text, so duplicated text is never counted twice."""
    md = doc.get("metadata") or {}
    is_book = doc.get("doc_type") == "book_chunk" or doc.get("category") == "books"
    if is_book:
        headings = md.get("heading_path") or []
        # Some OCR chunks store an entire table of contents here, not a path.
        if not isinstance(headings, list) or len(headings) > cfg.get("max_book_heading_depth", 8):
            headings = []
        for i, title in enumerate(headings):
            if isinstance(title, str):
                yield "heading", "metadata.heading_path[%d]" % i, title
        yield "body", "text", doc.get("text") or ""
        return
    yield "title", "title", doc.get("title") or ""
    skip = re.compile(cfg["skip_section_regex"], re.I)
    sections = md.get("sections") or []
    valid = [s for s in sections if isinstance(s, dict)]
    # Even if all sections are boilerplate, do not fall back to unclean text.
    if any(s.get("text") or s.get("title") for s in valid):
        for i, section in enumerate(sections):
            if not isinstance(section, dict):
                continue
            title = section.get("title") or ""
            if skip.search(title.strip()):
                continue
            yield "heading", "metadata.sections[%d].title" % i, title
            yield "body", "metadata.sections[%d].text" % i, section.get("text") or ""
    else:
        yield "body", "text", doc.get("text") or ""


def has_text(text):
    """Whitespace, control characters and invisible format characters are empty."""
    return isinstance(text, str) and any(
        not c.isspace() and unicodedata.category(c) not in ("Cf", "Cc") for c in text)


def rejection_reason(doc, cfg):
    """One shared gate for filtering and mapping; a title cannot rescue an empty body."""
    if doc.get("text") is not None and not isinstance(doc["text"], str):
        raise ValueError("text must be a string or null")
    if not has_text(doc.get("text")):
        return "empty_text"
    if not any(role == "body" and has_text(text) for role, _, text in fields(doc, cfg)):
        return "empty_body_after_cleanup"
    return None


def map_document(doc, matcher, cfg):
    if rejection_reason(doc, cfg):
        return [], False
    grouped = {}
    body_present = False
    body_fingerprints = set()
    for role, path, raw in fields(doc, cfg):
        text = unicodedata.normalize("NFC", raw)
        if role == "body" and has_text(text):
            body_present = True
        # Deduplicate repeated headings / paragraphs within this document.
        for paragraph_no, paragraph in enumerate(re.finditer(r"[^\n]+", text)):
            segment = paragraph.group()
            fingerprint = (role, " ".join(segment.lower().split()))
            if fingerprint in body_fingerprints:
                continue
            body_fingerprints.add(fingerprint)
            for start, end, row in matcher.find(segment):
                state = grouped.setdefault(row["vmk_id"], {"occurrences": 0, "body_occurrences": 0,
                    "paragraphs": set(), "strong": False, "accepted_alias": False,
                    "trusted_strong": False, "trusted_body_occurrences": 0, "trusted_paragraphs": set(),
                    "aliases": set(), "evidence": [], "review_reasons": set()})
                state["occurrences"] += 1
                state["aliases"].add(row["alias"])
                state["accepted_alias"] |= row["status"] == "accept"
                if row["status"] == "review":
                    state["review_reasons"].add("unapproved_alias:" + row.get("reason", ""))
                if role in ("title", "heading"):
                    state["strong"] = True
                    state["trusted_strong"] |= row["status"] == "accept"
                else:
                    state["body_occurrences"] += 1
                    state["paragraphs"].add((path, paragraph_no))
                    if row["status"] == "accept":
                        state["trusted_body_occurrences"] += 1
                        state["trusted_paragraphs"].add((path, paragraph_no))
                evidence = {"field": path, "role": role,
                    "start": paragraph.start() + start, "end": paragraph.start() + end,
                    "matched_text": segment[start:end], "alias": row["alias"],
                    "snippet": segment[max(0, start - 100):min(len(segment), end + 140)]}
                state["evidence"].append(evidence)
    links = []
    for nid, s in sorted(grouped.items()):
        accepted = s["accepted_alias"] and body_present
        strong = s["trusted_strong"] if accepted else s["strong"]
        count = s["trusted_body_occurrences"] if accepted else s["body_occurrences"]
        paragraphs = s["trusted_paragraphs"] if accepted else s["paragraphs"]
        about = strong or (count >= cfg["about_body_min_occurrences"]
            and len(paragraphs) >= cfg["about_body_min_paragraphs"])
        reasons = []
        if not s["accepted_alias"]:
            reasons.extend(sorted(s["review_reasons"]))
        if not body_present:
            reasons.append("title_or_heading_only")
        # Heading/title evidence is most useful to reviewers.
        evidence = sorted(s["evidence"], key=lambda e: e["role"] == "body")
        links.append({"vmk_id": nid, "doc_id": doc["doc_id"],
            "relation": "ABOUT" if about else "MENTIONS",
            "status": "accepted" if accepted else "review", "reasons": reasons,
            "aliases": sorted(s["aliases"]), "occurrences": s["occurrences"],
            "evidence": evidence[:cfg["max_evidence_per_link"]], "method": "alias_rules_v1"})
    return links, body_present
