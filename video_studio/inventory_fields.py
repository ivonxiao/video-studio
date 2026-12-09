"""Recovery for descriptive fields in model-produced asset inventories."""
from pydantic import ValidationError, ValidationInfo, field_validator
from pydantic_core import PydanticUseDefault

from .domain import StrictModel


class InventoryFields(StrictModel):
    @field_validator("*", mode="wrap")
    @classmethod
    def recover_optional_field(cls, value, validate, info: ValidationInfo):
        try:
            return validate(value)
        except ValidationError as exc:
            field = cls.model_fields[info.field_name]
            # Look and merge references have conditional requirements downstream.
            if (field.is_required() or info.field_name in {"look", "look_name", "target"}
                    or not (info.context or {}).get("recover_optional_fields")):
                raise
            if isinstance(value, list) and field.default_factory is list:
                locations = [error["loc"] for error in exc.errors(include_input=False)]
                if all(loc and isinstance(loc[0], int) for loc in locations):
                    invalid = {loc[0] for loc in locations}
                    return validate([item for index, item in enumerate(value) if index not in invalid])
            raise PydanticUseDefault() from exc
