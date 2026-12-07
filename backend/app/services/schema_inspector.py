from uuid import UUID

from app.services.dataset_manager import DatasetManager


class SchemaInspector:
    def __init__(self, dataset_manager: DatasetManager):
        self.dataset_manager = dataset_manager

    def inspect(
        self, workspace_id: UUID, table_names: list[str] | None = None
    ) -> list[dict[str, object]]:
        datasets = self.dataset_manager.list_datasets(workspace_id)
        if table_names is None:
            return datasets

        by_name = {dataset["table_name"]: dataset for dataset in datasets}
        missing = [name for name in table_names if name not in by_name]
        if missing:
            raise ValueError(
                f"Table(s) are not available in this workspace: {', '.join(missing)}"
            )
        return [by_name[name] for name in table_names]
