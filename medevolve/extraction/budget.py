"""Atomic shared pilot reservations. Unknown remote outcomes retain their charge."""
import math
from decimal import Decimal, ROUND_CEILING

from medevolve.ingestion.models import canonical, digest, uid
from .errors import ExtractionError
from .repository import profile_hash

PILOT_ID = "module2-small-pilot-v1"


def money(value):
    return float(Decimal(str(value)).quantize(Decimal("0.000000001"), rounding=ROUND_CEILING))


def request_reservation(body, backend):
    # Same conservative UTF-8 + framing bound used in M1, NOT an exact tokenizer.
    inputs = len(canonical(body)) + 1024
    output = backend.max_output_tokens
    cost = (Decimal(inputs) * Decimal(str(backend.input_price_per_million)) + Decimal(output) * Decimal(str(backend.output_price_per_million))) / Decimal(1000000)
    return inputs + output, money(cost)


class BudgetLedger:
    def __init__(self, execution, profile):
        self.execution, self.profile = execution, profile
        self.state, self.artifacts = execution.state, execution.artifacts

    def snapshot(self, run_id):
        rows = self.state.rows("SELECT * FROM extraction_attempts WHERE run_id=? AND kind NOT IN ('REVIEW','RULE')", (run_id,))
        reused = sum(r["accounting_status"] == "REUSED" for r in rows)  # lineage responses replayed, no model call
        return {"calls": len(rows) - reused, **({"reused_calls": reused} if reused else {}), "spent_usd": money(sum(Decimal(str(r["accounted_cost"])) for r in rows)), "reserved_usd": money(sum(Decimal(str(r["reserved_cost"])) for r in rows if r["accounting_status"] != "SETTLED")), "tokens_used": sum(r["accounted_tokens"] for r in rows), "tokens_reserved": sum(r["reserved_tokens"] for r in rows if r["accounting_status"] != "SETTLED"), "unknown_usage_calls": sum(r["accounting_status"] == "UNKNOWN_USAGE" for r in rows)}

    def _update_snapshot(self, run_id):
        self.state.db.execute("UPDATE extraction_runs SET budget=? WHERE run_id=?", (canonical(self.snapshot(run_id)).decode(), run_id))

    def reserve(self, lease, unit_id, kind, logical_key, body):
        tokens, cost = request_reservation(body, self.profile.config.backend)
        request_uri = self.artifacts.json(body)
        limits = self.profile.config.limits
        with self.state.transaction():
            run = self.execution.assert_current(lease)
            if run["profile_hash"] != profile_hash(self.profile, run["variant"]):
                raise ExtractionError("EXTRACTION_PROFILE_CHANGED")
            if run["deadline"] <= self.execution.clock():
                raise ExtractionError("DEADLINE_EXCEEDED")
            policy = self.state.one("SELECT config_hash FROM sources WHERE source_id=(SELECT d.source_id FROM documents d JOIN document_versions v ON v.document_id=d.document_id WHERE v.document_version_id=?)", (run["document_version_id"],))
            if not policy or policy["config_hash"] != run["source_policy_hash"]:
                raise ExtractionError("INPUT_POLICY_CHANGED")
            current = self.snapshot(lease.run_id)
            if current["calls"] >= limits.max_model_calls_per_run or current["tokens_used"] + current["tokens_reserved"] + tokens > limits.max_total_model_tokens_per_run or money(current["spent_usd"] + current["reserved_usd"] + cost) > limits.max_cost_usd_per_run:
                raise ExtractionError("BUDGET_EXHAUSTED")
            self.state.db.execute("INSERT OR IGNORE INTO extraction_pilot_budgets(pilot_id,cap_usd) VALUES(?,?)", (limits.pilot_id, limits.pilot_cost_cap_usd))
            pilot = self.state.one("SELECT * FROM extraction_pilot_budgets WHERE pilot_id=?", (limits.pilot_id,))
            if pilot["cap_usd"] != limits.pilot_cost_cap_usd:
                raise ExtractionError("PILOT_BUDGET_POLICY_CHANGED")
            if money(pilot["spent_usd"] + pilot["reserved_usd"] + cost) > pilot["cap_usd"]:
                raise ExtractionError("BUDGET_EXHAUSTED")
            number = self.state.one("SELECT COALESCE(MAX(attempt_no),0)+1 AS n FROM extraction_attempts WHERE unit_id=?", (unit_id,))["n"]
            attempt_id = uid("ext_call")
            self.state.db.execute("INSERT INTO extraction_attempts(attempt_id,run_id,unit_id,attempt_no,request_hash,request_uri,status,reserved_tokens,reserved_cost,created_at,kind,logical_key,pilot_id,fencing_token) VALUES(?,?,?,?,?,?,'PREPARED',?,?,?,?,?,?,?)", (attempt_id, lease.run_id, unit_id, number, digest(body), request_uri, tokens, cost, self.execution.clock(), kind, logical_key, limits.pilot_id, lease.token))
            self.state.db.execute("UPDATE extraction_pilot_budgets SET reserved_usd=? WHERE pilot_id=?", (money(Decimal(str(pilot["reserved_usd"])) + Decimal(str(cost))), limits.pilot_id))
            self._update_snapshot(lease.run_id)
            return self.state.one("SELECT * FROM extraction_attempts WHERE attempt_id=?", (attempt_id,))

    def start(self, lease, attempt_id):
        with self.state.transaction():
            self.execution.assert_current(lease)
            row = self.state.one("SELECT * FROM extraction_attempts WHERE attempt_id=? AND run_id=?", (attempt_id, lease.run_id))
            if not row or row["status"] != "PREPARED":
                raise ExtractionError("ATTEMPT_ALREADY_STARTED")
            self.state.db.execute("UPDATE extraction_attempts SET status='IN_FLIGHT',fencing_token=? WHERE attempt_id=?", (lease.token, attempt_id))

    def settle(self, attempt_id, response_uri, response):
        # Late responses still settle accounting even after a worker lost its lease.
        usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
        tokens, cost = usage.get("total_tokens"), usage.get("cost")
        known = type(tokens) is int and tokens >= 0 and type(cost) in (int, float) and math.isfinite(cost) and cost >= 0
        with self.state.transaction():
            row = self.state.one("SELECT * FROM extraction_attempts WHERE attempt_id=?", (attempt_id,))
            if row is None:
                raise ExtractionError("ATTEMPT_NOT_FOUND")
            if row["response_uri"]:
                if row["response_uri"] != response_uri:
                    raise ExtractionError("RESPONSE_CONFLICT")
                return
            pilot = self.state.one("SELECT * FROM extraction_pilot_budgets WHERE pilot_id=?", (row["pilot_id"],))
            if known:
                self.state.db.execute("UPDATE extraction_pilot_budgets SET reserved_usd=?,spent_usd=? WHERE pilot_id=?", (money(max(Decimal(0), Decimal(str(pilot["reserved_usd"])) - Decimal(str(row["reserved_cost"])))), money(Decimal(str(pilot["spent_usd"])) + Decimal(str(cost))), row["pilot_id"]))
            self.state.db.execute("UPDATE extraction_attempts SET status='RECEIVED',response_uri=?,usage=?,accounting_status=?,accounted_tokens=?,accounted_cost=? WHERE attempt_id=?", (response_uri, canonical(usage).decode(), "SETTLED" if known else "UNKNOWN_USAGE", tokens if known else 0, money(cost) if known else 0, attempt_id))
            self._update_snapshot(row["run_id"])
            if known and (tokens > row["reserved_tokens"] or cost > row["reserved_cost"]):
                self.state.db.execute("UPDATE extraction_attempts SET error_code='PROVIDER_USAGE_EXCEEDS_RESERVATION' WHERE attempt_id=?", (attempt_id,))
