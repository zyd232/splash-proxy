"""Model identifiers, aliases and capability metadata for the OpenAI router."""
from .config import ConfigError


_META_FIELDS = ("max_model_len", "context_length", "vision",
                "input_modalities", "limits", "reasoning")


class ModelRegistry:
    def __init__(self, instances):
        self._instances = tuple(instances)
        self._exact = {}
        self._folded = {}
        self._meta = {}
        for inst in self._instances:
            names = [inst.model_id, inst.name, inst.upstream_model,
                     *inst.served_model_names, *inst.aliases]
            for raw_name in names:
                if not isinstance(raw_name, str) or not raw_name.strip():
                    continue
                name = raw_name.strip()
                other = self._exact.get(name)
                if other is not None and other is not inst:
                    raise ConfigError("model alias %r is used by both %r and %r"
                                      % (name, other.name, inst.name))
                self._exact[name] = inst
                low = name.lower()
                other = self._folded.get(low)
                if other is not None and other is not inst:
                    raise ConfigError("model alias %r (case-insensitive) is used "
                                      "by both %r and %r"
                                      % (name, other.name, inst.name))
                self._folded[low] = inst

    @property
    def instances(self):
        return self._instances

    def resolve(self, model):
        if not isinstance(model, str):
            return None
        inst = self._exact.get(model)
        if inst is None:
            inst = self._folded.get(model.strip().lower())
        return inst

    def cached_metadata(self, model_id):
        return dict(self._meta.get(model_id, {}))

    def cache_from_models_payload(self, inst, payload):
        """Cache capability fields from an upstream /v1/models response."""
        models = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            return
        chosen = None
        for item in models:
            if isinstance(item, dict) and item.get("id") == inst.model_id:
                chosen = item
                break
        if chosen is None:
            for item in models:
                if isinstance(item, dict) and item.get("id") == inst.upstream_model:
                    chosen = item
                    break
        if chosen is None and models and isinstance(models[0], dict):
            chosen = models[0]
        if chosen is not None:
            self._meta[inst.model_id] = {k: chosen[k] for k in _META_FIELDS if k in chosen}

    def model_object(self, inst):
        obj = {
            "id": inst.model_id,
            "object": "model",
            "created": 0,
            "owned_by": "splash-proxy",
        }
        obj.update(self._meta.get(inst.model_id, {}))
        if inst.upstream_model and inst.upstream_model != inst.model_id:
            obj["upstream_id"] = inst.upstream_model
        aliases = []
        for candidate in (inst.upstream_model, *inst.served_model_names, *inst.aliases):
            if candidate and candidate != inst.model_id and candidate not in aliases:
                aliases.append(candidate)
        if aliases:
            obj["aliases"] = aliases
        if inst.description:
            obj["description"] = inst.description
        return obj

    def list_models(self):
        return {"object": "list", "data": [self.model_object(i) for i in self._instances]}
