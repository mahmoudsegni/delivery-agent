"""Pure mapping tests for the Azure DevOps / TFS provider's created date.

No network, no fixtures — feed crafted work-item JSON into the mapper and
assert the contract the unplanned-work share depends on: System.CreatedDate
must be both fetched (FETCH_FIELDS) and mapped (external_created_at).
"""

from app.integrations.tfs_task_provider import FETCH_FIELDS, TFSTaskProvider

P = TFSTaskProvider(org_url="https://dev.azure.com/northwind", project="Storefront", pat="t")


def test_created_date_is_mapped():
    t = P._to_external({"id": 7, "fields": {"System.Title": "x", "System.CreatedDate": "2026-10-05T09:00:00Z"}})
    assert t.external_created_at.day == 5
    assert P._to_external({"id": 7, "fields": {"System.Title": "x"}}).external_created_at is None


def test_created_date_is_fetched():
    # The live batch API only returns fields we ask for; dumps save them all.
    assert "System.CreatedDate" in FETCH_FIELDS
