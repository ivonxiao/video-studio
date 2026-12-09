from collections import defaultdict, deque
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, model_validator


Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")]
Content = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Source(StrictModel):
    id: Identifier
    kind: Literal["dialogue", "fact"]
    text: Content
    fact_ids: list[Identifier] = Field(default_factory=list)
    episode_id: Identifier | None = None
    start_ms: int | None = Field(default=None, ge=0)
    end_ms: int | None = Field(default=None, ge=0)
    keyframes: list[HttpUrl] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def check_timing(self):
        if self.kind == "dialogue":
            if self.episode_id is None or self.start_ms is None or self.end_ms is None:
                raise ValueError("Dialogue requires an episode and time range")
            if self.start_ms >= self.end_ms:
                raise ValueError("Dialogue end must follow its start")
        elif self.fact_ids:
            raise ValueError("A story fact cannot depend on another story fact")
        return self


class Artifact(StrictModel):
    id: Identifier
    episode_id: Identifier
    kind: Literal["dub", "subtitle", "lip_sync", "screen_text", "shot_render", "episode_render"]
    inputs: list[Identifier] = Field(min_length=1)


class Market(StrictModel):
    show_id: Identifier
    market_id: Identifier
    country: str
    locale: str
    sources: list[Source]
    artifacts: list[Artifact]

    @model_validator(mode="after")
    def check_graph(self):
        dependencies = {source.id: source.fact_ids for source in self.sources}
        dependencies.update({artifact.id: artifact.inputs for artifact in self.artifacts})
        if len(dependencies) != len(self.sources) + len(self.artifacts):
            raise ValueError("Source and artifact IDs must be unique")
        fact_ids = {source.id for source in self.sources if source.kind == "fact"}
        for node_id, inputs in dependencies.items():
            if len(inputs) != len(set(inputs)) or set(inputs) - dependencies.keys():
                raise ValueError(f"Invalid dependencies for {node_id}")
        for source in self.sources:
            if set(source.fact_ids) - fact_ids:
                raise ValueError(f"Unknown story fact for {source.id}")
        ordered_nodes(dependencies)
        return self


def ordered_nodes(dependencies: dict[str, list[str]]) -> list[str]:
    remaining = {node: len(inputs) for node, inputs in dependencies.items()}
    consumers = defaultdict(list)
    for node, inputs in dependencies.items():
        for input_id in inputs:
            consumers[input_id].append(node)
    ready = deque(node for node, count in remaining.items() if count == 0)
    result = []
    while ready:
        node = ready.popleft()
        result.append(node)
        for consumer in consumers[node]:
            remaining[consumer] -= 1
            if remaining[consumer] == 0:
                ready.append(consumer)
    if len(result) != len(dependencies):
        raise ValueError("Artifact dependencies contain a cycle")
    return result


class RevisionRequest(StrictModel):
    show_id: Identifier
    market_id: Identifier
    base_version: int = Field(ge=1)
    line_id: Identifier
    new_text: Content


class FactChange(StrictModel):
    fact_id: str
    new_text: str


class Decision(StrictModel):
    kind: Literal["wording", "story_fact", "needs_review"]
    explanation: str
    fact_changes: list[FactChange]


class Job(StrictModel):
    artifact_id: Identifier
    episode_id: Identifier
    kind: str
    waits_for: list[Identifier]


class Proposal(StrictModel):
    decision: Decision
    source_updates: dict[Identifier, Content]
    unresolved_lines: list[Identifier]
    jobs: list[Job]


def decision_context(market: Market, request: RevisionRequest) -> tuple[Source, list[Source]]:
    line = next((source for source in market.sources if source.id == request.line_id), None)
    if line is None or line.kind != "dialogue":
        raise ValueError("The requested dialogue line does not exist")
    if line.text == request.new_text:
        raise ValueError("The dialogue is identical to the current version")
    return line, [source for source in market.sources if source.id in line.fact_ids]


def build_proposal(market: Market, request: RevisionRequest, decision: Decision) -> Proposal:
    line, facts = decision_context(market, request)
    known_facts = {fact.id: fact.text for fact in facts}
    fact_updates = {change.fact_id: change.new_text.strip() for change in decision.fact_changes}
    if len(fact_updates) != len(decision.fact_changes):
        raise ValueError("Story facts must be updated at most once")
    for fact_id, value in fact_updates.items():
        if fact_id not in known_facts or not value or value == known_facts[fact_id]:
            raise ValueError(f"Invalid story fact update for {fact_id}")
    if (decision.kind == "story_fact") != bool(fact_updates):
        raise ValueError("Only concrete story changes can include fact updates")
    if decision.kind == "needs_review":
        return Proposal(decision=decision, source_updates={}, unresolved_lines=[], jobs=[])

    source_updates = {line.id: request.new_text, **fact_updates}
    affected = set(source_updates)
    unresolved = [
        source.id for source in market.sources
        if source.id != line.id and affected.intersection(source.fact_ids)
    ]
    affected.update(unresolved)
    artifacts = {artifact.id: artifact for artifact in market.artifacts}
    dependencies = {artifact.id: artifact.inputs for artifact in market.artifacts}
    dependencies.update({source.id: [] for source in market.sources})
    jobs = []
    for node in ordered_nodes(dependencies):
        if node in artifacts and affected.intersection(dependencies[node]):
            artifact = artifacts[node]
            jobs.append(Job(
                artifact_id=node,
                episode_id=artifact.episode_id,
                kind=artifact.kind,
                waits_for=[
                    parent for parent in artifact.inputs if parent in artifacts and parent in affected
                ],
            ))
            affected.add(node)
    return Proposal(
        decision=decision, source_updates=source_updates, unresolved_lines=unresolved, jobs=jobs
    )
