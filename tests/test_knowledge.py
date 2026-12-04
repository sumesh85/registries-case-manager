from __future__ import annotations

import pytest

from core.knowledge import KnowledgeError, load_bundle
from tests.conftest import REPO


def test_repo_knowledge_is_valid(bundle):
    assert bundle.primer.name == "payments-primer"
    assert "investigate-case" in bundle.core_skills
    assert "cfs-paid-means-paydb-paid" in bundle.checks and "no-flip-flop" in bundle.checks
    assert len(bundle.hash) == 64


def test_bundle_hash_is_stable():
    assert load_bundle(REPO, "payments").hash == load_bundle(REPO, "payments").hash


def test_knowledge_for_a_check_is_the_primer_and_its_topic_only(bundle):
    for check in ("cfs-paid-means-paydb-paid", "no-flip-flop"):
        names = [s.name for s in bundle.knowledge_for_check(check)]
        assert names == ["payments-primer", "payments-settlement-reconciliation"]


def test_see_also_is_no_longer_part_of_a_topic(repo_copy):
    topic = repo_copy / "domains/payments/knowledge/payments-settlement-reconciliation/topic.yaml"
    text = topic.read_text()
    topic.write_text(text.replace("  - id: no-flip-flop\n", "  - id: no-flip-flop\n    see_also: [no-nsf-on-refunded-invoice]\n", 1))
    assert topic.read_text() != text
    with pytest.raises(KnowledgeError):
        load_bundle(repo_copy, "payments")


def test_script_in_a_skill_is_refused(repo_copy):
    scripts = repo_copy / "domains/payments/knowledge/payments-nsf-handling/scripts"
    scripts.mkdir()
    (scripts / "x.sh").write_text("echo hi")
    with pytest.raises(KnowledgeError, match="no scripts"):
        load_bundle(repo_copy, "payments")


def test_check_without_why_is_refused(repo_copy):
    topic = repo_copy / "domains/payments/knowledge/payments-settlement-reconciliation/topic.yaml"
    text = topic.read_text()
    line = "    why: A missing or half-applied file means payments CAS has settled never reach pay-db.\n"
    assert line in text
    topic.write_text(text.replace(line, ""))
    with pytest.raises(KnowledgeError, match="why"):
        load_bundle(repo_copy, "payments")


def test_name_must_match_folder(repo_copy):
    skill = repo_copy / "domains/payments/knowledge/payments-nsf-handling/SKILL.md"
    skill.write_text(skill.read_text().replace("name: payments-nsf-handling", "name: nsf"))
    with pytest.raises(KnowledgeError, match="must equal the folder name"):
        load_bundle(repo_copy, "payments")


def test_code_location_in_a_topic_is_refused(repo_copy):
    topic = repo_copy / "domains/payments/knowledge/payments-nsf-handling/topic.yaml"
    topic.write_text(topic.read_text().replace("A returned PAD debit arrives", "See payment_reconciliations.py. A returned PAD debit arrives"))
    with pytest.raises(KnowledgeError, match="code-like text"):
        load_bundle(repo_copy, "payments")


def test_duplicate_cause_id_is_refused(repo_copy):
    topic = repo_copy / "domains/payments/knowledge/payments-settlement-reconciliation/topic.yaml"
    topic.write_text(topic.read_text().replace("id: file-not-applied", "id: cc-guard"))
    with pytest.raises(KnowledgeError, match="cfs-paid-means-paydb-paid: duplicate cause ID"):
        load_bundle(repo_copy, "payments")
