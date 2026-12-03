import pytest

import indexer.service as service_module
from indexer.service import IndexerService


def _insert(pk):
    return {
        "eventName": "INSERT",
        "dynamodb": {
            "NewImage": {
                "PK": {"S": pk},
                "SK": {"S": "META"},
                "id": {"S": "x"},
            }
        },
    }


def _remove(pk):
    return {
        "eventName": "REMOVE",
        "dynamodb": {"Keys": {"PK": {"S": pk}, "SK": {"S": "META"}}},
    }


class Calls(list):
    """Bulk requests made, plus the per-item errors the fake bulk reports."""

    errors: list


@pytest.fixture
def calls(monkeypatch):
    calls = Calls()
    calls.errors = []

    def fake_bulk(client, actions, **kwargs):
        actions = list(actions)
        calls.append(actions)
        return len(actions) - len(calls.errors), calls.errors

    monkeypatch.setattr(service_module, "bulk", fake_bulk)
    return calls


@pytest.fixture
def svc():
    return IndexerService(client=object(), index_name="idx")


def test_whole_batch_goes_in_one_bulk_request_in_order(svc, calls):
    svc.process_event(
        {"Records": [_insert("ROOM#1"), _remove("ROOM#2"), {"eventName": "X"}]}
    )

    assert len(calls) == 1
    assert [(a["_op_type"], a["_id"]) for a in calls[0]] == [
        ("index", "ROOM#1#META"),
        ("delete", "ROOM#2#META"),
    ]
    assert all(a["_index"] == "idx" for a in calls[0])


def test_import_job_records_are_not_indexed(svc, calls):
    record = _insert("IMPORT_JOB#1")
    record["dynamodb"]["Keys"] = {"PK": {"S": "IMPORT_JOB#1"}, "SK": {"S": "META"}}

    svc.process_event({"Records": [record]})

    assert calls == []


def test_empty_batch_makes_no_request(svc, calls):
    svc.process_event({"Records": []})

    assert calls == []


def test_delete_of_missing_document_is_ignored(svc, calls):
    calls.errors.append({"delete": {"_id": "ROOM#2#META", "status": 404}})

    svc.process_event({"Records": [_remove("ROOM#2")]})


def test_other_bulk_errors_fail_the_batch_so_it_is_retried(svc, calls):
    calls.errors.append({"index": {"_id": "ROOM#1#META", "status": 500}})

    with pytest.raises(RuntimeError, match="Bulk indexing failed"):
        svc.process_event({"Records": [_insert("ROOM#1")]})
