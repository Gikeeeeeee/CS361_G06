from __future__ import annotations

import os
from typing import Any

import boto3
from opensearchpy import (
    AWSV4SignerAuth,
    OpenSearch,
    RequestsHttpConnection,
)
from opensearchpy.helpers import bulk

from indexer.mapper import (
    deserialize_item,
    get_deleted_document_id,
    get_storage_document_id,
    map_stream_image,
)


class IndexerService:
    def __init__(
        self,
        *,
        client: OpenSearch | None = None,
        index_name: str | None = None,
    ) -> None:
        self.index_name = (
            index_name
            or os.getenv("OPENSEARCH_INDEX", "university")
        )
        self.client = client or self._create_client()

    @staticmethod
    def _create_client() -> OpenSearch:
        endpoint = os.environ["OPENSEARCH_ENDPOINT"]
        endpoint = (
            endpoint
            .replace("https://", "")
            .replace("http://", "")
            .rstrip("/")
        )

        region = os.getenv("AWS_REGION", "us-east-1")

        credentials = boto3.Session().get_credentials()
        if credentials is None:
            raise RuntimeError("AWS credentials are unavailable.")

        auth = AWSV4SignerAuth(
            credentials,
            region,
            service="aoss",
        )

        return OpenSearch(
            hosts=[
                {
                    "host": endpoint,
                    "port": 443,
                }
            ],
            http_auth=auth,
            use_ssl=True,
            verify_certs=True,
            connection_class=RequestsHttpConnection,
            timeout=10,
            max_retries=2,
            retry_on_timeout=True,
        )

    def _to_action(
        self,
        record: dict[str, Any],
    ) -> dict[str, Any] | None:
        event_name = record.get("eventName")
        dynamodb = record.get("dynamodb", {})

        # CSV import job bookkeeping (#241) is not searchable content.
        pk = dynamodb.get("Keys", {}).get("PK", {}).get("S", "")
        if pk.startswith("IMPORT_JOB#"):
            return None

        if event_name in {"INSERT", "MODIFY"}:
            new_image = dynamodb.get("NewImage")

            if not new_image:
                raise ValueError(
                    f"{event_name} record has no NewImage."
                )

            return {
                "_op_type": "index",
                "_index": self.index_name,
                "_id": get_storage_document_id(
                    deserialize_item(new_image)
                ),
                "_source": map_stream_image(new_image),
            }

        if event_name == "REMOVE":
            keys = dynamodb.get("Keys")

            if not keys:
                raise ValueError("REMOVE record has no Keys.")

            return {
                "_op_type": "delete",
                "_index": self.index_name,
                "_id": get_deleted_document_id(keys),
            }

        # Ignore events we do not currently support.
        if event_name:
            print(
                "Ignoring unsupported DynamoDB event: "
                f"{event_name}"
            )

        return None

    def process_event(
        self,
        event: dict[str, Any],
    ) -> None:
        records = event.get("Records", [])

        print(
            "Processing DynamoDB Stream batch: "
            f"{len(records)} record(s)"
        )

        actions = [
            action
            for action in map(self._to_action, records)
            if action is not None
        ]

        if not actions:
            return

        # One bulk request per batch instead of one HTTP call per record:
        # per-record calls held a Lambda slot for up to ~16 s per batch.
        # Bulk keeps record order, so the last change to an id wins.
        success, errors = bulk(
            self.client,
            actions,
            raise_on_error=False,
        )

        # A delete of a document that is already missing must not
        # break DynamoDB Stream processing; any other error must,
        # so the batch is retried instead of silently dropped.
        failed = [
            error
            for error in errors
            if error.get("delete", {}).get("status") != 404
        ]

        if failed:
            raise RuntimeError(
                f"Bulk indexing failed for {len(failed)} action(s): "
                f"{failed[:3]}"
            )

        print(
            "Bulk indexed batch: "
            f"ok={success}, already_missing={len(errors)}"
        )
