"""Load, validate and pin a domain's knowledge (Agent Skill folders) as one bundle.

Layout (see docs/domain-pack.md):
  core/skills/<skill>/SKILL.md
  domains/<domain>/knowledge/<domain>-primer/SKILL.md
  domains/<domain>/knowledge/<domain>-<topic>/{SKILL.md,topic.yaml}
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import yaml

SKILL_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
# Code locations drift; topics describe behaviour, never code (file paths, private names, calls, line ranges, hashes).
CODE_LIKE = re.compile(
    r"\.py\b|\b_[a-z][a-z0-9_]*\b|\b[a-z]+_[a-z_]+\(|:\d+-\d+\b|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b"
)
ALLOWED_FRONT_MATTER = {"name", "description", "license", "compatibility", "metadata"}


class KnowledgeError(Exception):
    """The knowledge can't be loaded; a run must not start."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Skill:
    name: str
    body: str  # SKILL.md text after the front matter
    description: str


@dataclass(frozen=True)
class Topic:
    skill: Skill
    data: dict  # parsed topic.yaml

    @property
    def topic_id(self) -> str:
        return self.data["id"]

    @property
    def checks(self) -> list[dict]:
        return self.data["checks"]


@dataclass(frozen=True)
class Bundle:
    domain: str
    core_skills: dict[str, Skill]
    primer: Skill
    topics: dict[str, Topic]  # by skill name
    hash: str
    checks: dict[str, dict] = field(default_factory=dict)  # check ID -> check
    actions: list[dict] = field(default_factory=list)  # the domain's action catalogue (actions.yaml)
    topic_of_check: dict[str, str] = field(default_factory=dict)  # check ID -> topic skill name

    def check(self, check_id: str) -> dict:
        if check_id not in self.checks:
            raise KeyError(f"check {check_id} is not in the knowledge bundle")
        return self.checks[check_id]

    def knowledge_for_check(self, check_id: str) -> list[Skill]:
        """Primer and the check's topic, chosen by code from the check ID. Other topics are fetched by the model."""
        self.check(check_id)
        return [self.primer, self.topics[self.topic_of_check[check_id]].skill]


def _read_skill(folder: Path, problems: list[str]) -> Skill | None:
    path = folder / "SKILL.md"
    if not path.is_file():
        problems.append(f"{folder.name}: no SKILL.md")
        return None
    parts = path.read_text(encoding="utf-8").split("---", 2)
    front = yaml.safe_load(parts[1]) if len(parts) == 3 and parts[0] == "" else None
    if not isinstance(front, dict):
        problems.append(f"{folder.name}: SKILL.md front matter missing or invalid")
        return None
    name = front.get("name", "")
    if name != folder.name or not SKILL_NAME.match(name) or len(name) > 64:
        problems.append(f"{folder.name}: name {name!r} must equal the folder name and be lower-case-hyphenated")
    if extra := set(front) - ALLOWED_FRONT_MATTER:
        problems.append(f"{folder.name}: unexpected front matter fields {sorted(extra)}")
    description = front.get("description", "")
    if not description or len(description) > 1024:
        problems.append(f"{folder.name}: description must be 1-1024 characters")
    body = parts[2]
    for m in CODE_LIKE.finditer(body):
        problems.append(f"{folder.name}: code-like text in SKILL.md: {m.group(0)!r}")
    return Skill(name=name, body=body.strip(), description=description)


def _files_in(folder: Path) -> list[str]:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


def _hash(files: list[Path], root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def load_bundle(repo_root: Path, domain: str) -> Bundle:
    """Load and validate the core skills and one domain's knowledge. Raise KnowledgeError on any problem."""
    problems: list[str] = []
    schema = json.loads((repo_root / "docs/schemas/knowledge-topic.schema.json").read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    hashed: list[Path] = []

    core_skills: dict[str, Skill] = {}
    for folder in sorted((repo_root / "core/skills").iterdir()):
        if not folder.is_dir():
            continue
        if _files_in(folder) != ["SKILL.md"]:
            problems.append(f"{folder.name}: a core skill holds only SKILL.md")
        if skill := _read_skill(folder, problems):
            core_skills[skill.name] = skill
        hashed += [p for p in folder.rglob("*") if p.is_file()]

    knowledge = repo_root / "domains" / domain / "knowledge"
    primer: Skill | None = None
    topics: dict[str, Topic] = {}
    for folder in sorted(p for p in knowledge.iterdir() if p.is_dir()):
        files = _files_in(folder)
        hashed += [p for p in folder.rglob("*") if p.is_file()]
        is_primer = folder.name == f"{domain}-primer"
        expected = ["SKILL.md"] if is_primer else ["SKILL.md", "topic.yaml"]
        if files != expected:
            problems.append(f"{folder.name}: holds {files}, expected {expected} (no scripts or other files)")
        if not folder.name.startswith(f"{domain}-"):
            problems.append(f"{folder.name}: skill names start with the domain ({domain}-)")
        skill = _read_skill(folder, problems)
        if skill is None:
            continue
        if is_primer:
            primer = skill
            continue
        data = yaml.safe_load((folder / "topic.yaml").read_text(encoding="utf-8"))
        for err in validator.iter_errors(data):
            problems.append(f"{folder.name}: schema: {list(err.absolute_path)} {err.message[:160]}")
        if not isinstance(data, dict) or "checks" not in data:
            continue
        if data.get("domain") != domain or f"{domain}-{data.get('id')}" != folder.name:
            problems.append(f"{folder.name}: topic id and domain must match the folder")
        texts = [data.get("how_it_works", "")] + [
            v for c in data["checks"] for k in ("check", "why") for v in [c.get(k, "")]
        ] + [x for c in data["checks"] for k in c.get("causes", []) for x in (k["cause"], k["confirm"])]
        for text in texts:
            for m in CODE_LIKE.finditer(text):
                problems.append(f"{folder.name}: code-like text: {m.group(0)!r}")
        topics[folder.name] = Topic(skill=skill, data=data)

    if primer is None:
        problems.append(f"no {domain}-primer skill")

    actions_file = repo_root / "domains" / domain / "actions.yaml"
    actions: list[dict] = []
    if actions_file.exists():
        actions = (yaml.safe_load(actions_file.read_text(encoding="utf-8")) or {}).get("actions", [])
        hashed.append(actions_file)
        ids = [a.get("id") for a in actions]
        if None in ids or len(ids) != len(set(ids)):
            problems.append("actions.yaml: every action needs a unique id")
    else:
        problems.append(f"no domains/{domain}/actions.yaml")

    checks: dict[str, dict] = {}
    topic_of_check: dict[str, str] = {}
    for name, topic in topics.items():
        for check in topic.checks:
            cid = check["id"]
            if cid in checks:
                problems.append(f"{cid}: duplicate check ID")
            checks[cid] = check
            topic_of_check[cid] = name
            cause_ids = [c["id"] for c in check.get("causes", []) if "id" in c]
            if len(cause_ids) != len(set(cause_ids)):
                problems.append(f"{cid}: duplicate cause ID")

    bundle = Bundle(
        domain=domain,
        core_skills=core_skills,
        primer=primer,  # type: ignore[arg-type]
        topics=topics,
        hash=_hash(hashed, repo_root),
        checks=checks,
        actions=actions,
        topic_of_check=topic_of_check,
    )
    if problems:
        raise KnowledgeError(problems)
    return bundle

