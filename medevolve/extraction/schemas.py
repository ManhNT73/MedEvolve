from pathlib import Path
from typing import Annotated

from pydantic import Field, TypeAdapter

from medevolve.ingestion.storage import atomic_json
from .models import ControllerDraft, ExtractionCompleted, ExtractionDecision, ExtractionDraft, ExtractionPlan, ExtractionProblem, ExtractionResult, SupportCheck


def schema_documents():
    events = TypeAdapter(Annotated[ExtractionCompleted | ExtractionProblem, Field(discriminator="event_type")])
    return {"draft.v1.schema.json": ExtractionDraft.model_json_schema(), "result.v2.schema.json": ExtractionResult.model_json_schema(), "events.v2.schema.json": events.json_schema(), "decisions.v1.schema.json": ExtractionDecision.model_json_schema(), "plan.v1.schema.json": ExtractionPlan.model_json_schema(), "support-check.v1.schema.json": SupportCheck.model_json_schema(), "controller.v1.schema.json": ControllerDraft.model_json_schema()}


def export_schemas(destination):
    destination = Path(destination)
    for name, schema in schema_documents().items():
        atomic_json(destination / name, schema)
    return sorted(schema_documents())
