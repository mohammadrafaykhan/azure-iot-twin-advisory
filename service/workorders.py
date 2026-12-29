"""Read the work orders the maintenance-system adapter (the Logic App) filed in Table storage."""

from __future__ import annotations

from typing import Any, Protocol

from azure.core.credentials import TokenCredential

TABLE = "workorders"
FIELDS = (
    "WorkOrder",
    "Status",
    "Priority",
    "PressId",
    "FaultMode",
    "Kit",
    "Parts",
    "DueBy",
    "Revision",
    "OpenedAt",
    "UpdatedAt",
    "ClosedAt",
    "Resolution",
    "Summary",
)


class WorkOrderReader(Protocol):
    def list(self, site_id: str, status: str | None) -> list[dict[str, Any]]: ...


def to_row(entity: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {"advisoryId": entity.get("RowKey")}
    row.update({name[0].lower() + name[1:]: entity.get(name) for name in FIELDS if entity.get(name) is not None})
    return row


class TableWorkOrders:
    def __init__(self, account: str, credential: TokenCredential) -> None:
        from azure.data.tables import TableClient

        self._table = TableClient(
            endpoint=f"https://{account}.table.core.windows.net", table_name=TABLE, credential=credential
        )

    def list(self, site_id: str, status: str | None) -> list[dict[str, Any]]:
        query = "PartitionKey eq @site"
        parameters = {"site": site_id}
        if status:
            query += " and Status eq @status"
            parameters["status"] = status
        rows = [to_row(dict(e)) for e in self._table.query_entities(query, parameters=parameters)]
        return sorted(rows, key=lambda r: r.get("openedAt") or "", reverse=True)
