class _RawTypesHandler:
    def __init__(self, param_type: type):
        from pydantic import BaseModel, ConfigDict

        # Python action names can begin with an underscore; Pydantic field names
        # cannot. Keep validation and discovery independent of the public name.
        class Argument(BaseModel):
            model_config = ConfigDict(validate_by_name=True)
            __annotations__ = {"value": param_type}

        self._model = Argument

    def model_json_schema(self, **kwargs):
        from actions._remove_refs import replace_refs

        schema = self._model.model_json_schema(**kwargs)
        return replace_refs(schema, merge_props=True)["properties"]["value"]

    def model_validate(self, value, **kwargs):
        # Discovery emits field names, including names on nested models.
        kwargs.setdefault("by_name", True)
        model = self._model.model_validate({"value": value}, **kwargs)
        return getattr(model, "value")
