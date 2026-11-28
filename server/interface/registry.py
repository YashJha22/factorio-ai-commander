"""L9 唯一工具注册表（ToolRegistry）：公理二（信息公理）单一事实源。

将原本 65+ 扁平分散工具收敛为 14 个领域正交、动词清晰、强类型校验的原语工具，
同时同源生成 `mcp_server` 与 `agent_loop` 的工具定义、强类型子模型 Schema 与执行路由，
彻底杜绝工具漂移与 `spec` 黑盒字典静默吞参。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar, Union, get_args, get_origin
import types

from pydantic import BaseModel, ConfigDict, PrivateAttr, ValidationError, model_validator

from server.core.utils import CommandError

if TYPE_CHECKING:
    from server.execution.runtime import FactoryRuntime

_ModelT = TypeVar("_ModelT", bound=BaseModel)


def _annotation_allows_bool(ann: Any) -> bool:
    if ann is Any or ann is bool:
        return True
    origin = get_origin(ann)
    if origin in (Union, types.UnionType):
        return any(_annotation_allows_bool(a) for a in get_args(ann))
    return False


def _annotation_has_numeric(ann: Any) -> bool:
    if ann in (int, float):
        return True
    origin = get_origin(ann)
    if origin in (Union, types.UnionType):
        return any(_annotation_has_numeric(a) for a in get_args(ann))
    return False


def _annotation_list_elem_numeric_only(ann: Any) -> bool:
    origin = get_origin(ann)
    if origin in (Union, types.UnionType):
        return any(_annotation_list_elem_numeric_only(a) for a in get_args(ann))
    if origin in (list, tuple):
        args = get_args(ann)
        if args:
            elem = args[0]
            return _annotation_has_numeric(elem) and not _annotation_allows_bool(elem)
    return False


def _annotation_dict_val_numeric_only(ann: Any) -> bool:
    origin = get_origin(ann)
    if origin in (Union, types.UnionType):
        return any(_annotation_dict_val_numeric_only(a) for a in get_args(ann))
    if origin is dict:
        args = get_args(ann)
        if len(args) == 2:
            val_ann = args[1]
            return _annotation_has_numeric(val_ann) and not _annotation_allows_bool(val_ann)
    return False


def _reject_bool_for_numeric_payload(cls: type[BaseModel], data: Any) -> Any:
    """阻止 Python 中 bool 继承自 int 导致的静默强转（如 rate=True -> 1.0、x=True -> 1）。"""
    if not isinstance(data, dict):
        return data
    for fname, finfo in cls.model_fields.items():
        if fname not in data:
            continue
        val = data[fname]
        if val is None:
            continue
        ann = finfo.annotation
        if isinstance(val, bool) and _annotation_has_numeric(ann) and not _annotation_allows_bool(ann):
            raise ValueError(f"{fname} 须为数值类型，不能传布尔值 {val!r}")
        if isinstance(val, (list, tuple)) and _annotation_list_elem_numeric_only(ann):
            if any(isinstance(item, bool) for item in val):
                raise ValueError(f"{fname} 数组元素须为数值类型，不能包含布尔值")
        if isinstance(val, dict) and _annotation_dict_val_numeric_only(ann):
            if any(isinstance(v, bool) for v in val.values()):
                raise ValueError(f"{fname} 映射值须为数值类型，不能包含布尔值")
    return data


def strip_schema_titles(schema: Any) -> Any:
    """精简 Pydantic 生成的冗余 title 字段，大幅节省大模型工具 Schema Token。"""
    if isinstance(schema, list):
        return [strip_schema_titles(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    return {k: strip_schema_titles(v) for k, v in schema.items() if k != "title"}


def inline_schema_refs(schema: Any) -> Any:
    """递归展开局部 `#/$defs/<Name>` 引用并移除 `$defs`，确保 OpenAI/Anthropic/Gemini/MCP 均无悬空引用。"""
    if not isinstance(schema, dict):
        return schema
    defs = schema.get("$defs")
    defs_map: dict[str, Any] = defs if isinstance(defs, dict) else {}

    def _resolve(node: Any, seen: frozenset[str]) -> Any:
        if isinstance(node, list):
            return [_resolve(x, seen) for x in node]
        if not isinstance(node, dict):
            return node
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref[len("#/$defs/"):]
            if name in defs_map and name not in seen:
                target = _resolve(defs_map[name], seen | {name})
                if isinstance(target, dict):
                    merged = dict(target)
                    for k, v in node.items():
                        if k != "$ref":
                            merged[k] = _resolve(v, seen)
                    return merged
                return target
        return {k: _resolve(v, seen) for k, v in node.items() if k != "$defs"}

    return _resolve(schema, frozenset())


class StrictModel(BaseModel):
    """L9 强类型工具模型基类：禁止未知键、禁止 NaN/Inf、自动去首尾空白并禁止布尔值静默强转为数值。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)

    @model_validator(mode="before")
    @classmethod
    def _guard_numeric_bools(cls, data: Any) -> Any:
        return _reject_bool_for_numeric_payload(cls, data)


class StrictSpec(StrictModel):
    """判别分支强类型子模型基类：默认 `extra='forbid'` 杜绝未知键静默吞参。"""

    # 供紧凑 Schema 图例标注“多选一必填”字段（如 area / x0,y0,x1,y1 或 item）
    _schema_required_hints: ClassVar[tuple[str, ...]] = ()


class EmptySpec(StrictSpec):
    """不接受任何参数的空负载子模型（传入任意键均立即报错）。"""


def _fmt_default(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str):
        return f"'{val}'"
    if isinstance(val, float) and val.is_integer():
        return f"{val:.1f}"
    return repr(val)


def _normalize_const(node: dict[str, Any]) -> dict[str, Any]:
    out = dict(node)
    if "const" in out:
        val = out.pop("const")
        out["enum"] = [val]
        if "type" not in out:
            if isinstance(val, bool):
                out["type"] = "boolean"
            elif isinstance(val, int):
                out["type"] = "integer"
            elif isinstance(val, float):
                out["type"] = "number"
            elif isinstance(val, str):
                out["type"] = "string"
    return out


def _split_nullable(prop: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """拆出 JSON Schema 属性中的非 null 分支列表与是否可空标志。"""
    if "anyOf" in prop and isinstance(prop["anyOf"], list):
        non_null: list[dict[str, Any]] = []
        nullable = False
        for item in prop["anyOf"]:
            if isinstance(item, dict) and item.get("type") == "null":
                nullable = True
            elif isinstance(item, dict):
                non_null.append(_normalize_const(item))
        return non_null, nullable
    base = {k: v for k, v in prop.items() if k not in ("default", "description")}
    if base.get("type") == "null":
        return [], True
    return [_normalize_const(base)], False


def _merge_same_type_branches(typ: str | None, branches: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    if typ is not None:
        merged["type"] = typ
    # 若所有分支均声明了 enum，则取有序并集（例：rail_station.kind ∪ rail_segment.kind）
    if branches and all("enum" in b and isinstance(b["enum"], list) for b in branches):
        seen_vals: list[Any] = []
        for b in branches:
            for val in b["enum"]:
                if val not in seen_vals:
                    seen_vals.append(val)
        merged["enum"] = seen_vals
    # 数组元素类型与长度约束
    if typ == "array":
        item_schemas = [b["items"] for b in branches if isinstance(b.get("items"), dict)]
        if item_schemas:
            merged["items"] = _merge_property_types(item_schemas)
        if all("minItems" in b for b in branches):
            merged["minItems"] = min(int(b["minItems"]) for b in branches)
        if all("maxItems" in b for b in branches):
            merged["maxItems"] = max(int(b["maxItems"]) for b in branches)
    # 数值/字符串约束仅在所有分支均存在时保留最宽松边界，避免外层 Schema 误杀合法分支
    if typ in ("integer", "number"):
        if all("minimum" in b for b in branches):
            merged["minimum"] = min(b["minimum"] for b in branches)
        if all("exclusiveMinimum" in b for b in branches):
            merged["exclusiveMinimum"] = min(b["exclusiveMinimum"] for b in branches)
        if all("maximum" in b for b in branches):
            merged["maximum"] = max(b["maximum"] for b in branches)
        if all("exclusiveMaximum" in b for b in branches):
            merged["exclusiveMaximum"] = max(b["exclusiveMaximum"] for b in branches)
    if typ == "string":
        if all("minLength" in b for b in branches):
            merged["minLength"] = min(int(b["minLength"]) for b in branches)
        if all("maxLength" in b for b in branches):
            merged["maxLength"] = max(int(b["maxLength"]) for b in branches)
    if typ == "object":
        prop_maps = [b["properties"] for b in branches if isinstance(b.get("properties"), dict) and b["properties"]]
        if prop_maps:
            prop_entries: dict[str, list[dict[str, Any]]] = {}
            prop_descs: dict[str, list[str]] = {}
            for pm in prop_maps:
                for pk, pv in pm.items():
                    if not isinstance(pv, dict):
                        continue
                    prop_entries.setdefault(pk, []).append(pv)
                    d = str(pv.get("description") or "").strip()
                    if d and d not in prop_descs.setdefault(pk, []):
                        prop_descs[pk].append(d)
            merged_sub_props: dict[str, Any] = {}
            for pk, plist in prop_entries.items():
                mp = _merge_property_types(plist)
                descs = prop_descs.get(pk) or []
                if descs:
                    mp["description"] = "; ".join(descs)
                merged_sub_props[pk] = mp
            merged["properties"] = merged_sub_props
            if len(prop_maps) == len(branches):
                req_lists = [b.get("required") for b in branches]
                if all(isinstance(r, list) for r in req_lists):
                    common_req = [
                        k for k in req_lists[0]
                        if all(k in rl for rl in req_lists[1:])
                    ]
                    if common_req:
                        merged["required"] = common_req
        add_props = [b["additionalProperties"] for b in branches if "additionalProperties" in b]
        if len(add_props) == len(branches):
            if all(ap is False for ap in add_props):
                merged["additionalProperties"] = False
            elif all(isinstance(ap, dict) for ap in add_props):
                merged["additionalProperties"] = _merge_property_types(add_props)
        if all("minProperties" in b for b in branches):
            merged["minProperties"] = min(int(b["minProperties"]) for b in branches)
        if all("maxProperties" in b for b in branches):
            merged["maxProperties"] = max(int(b["maxProperties"]) for b in branches)
    return merged


def _merge_property_types(prop_schemas: list[dict[str, Any]]) -> dict[str, Any]:
    """合并同一字段名在多个分支子模型中的 JSON Schema 类型定义。"""
    by_type: dict[str | None, list[dict[str, Any]]] = {}
    nullable = False
    for ps in prop_schemas:
        branches, is_null = _split_nullable(ps)
        if is_null:
            nullable = True
        for b in branches:
            t = b.get("type") if isinstance(b.get("type"), str) else None
            by_type.setdefault(t, []).append(b)
    if not by_type:
        return {"type": "null"} if nullable else {}
    # 若同时出现 integer 和 number（例如某分支 int 某分支 float），统一合并为 number 更简洁
    if "integer" in by_type and "number" in by_type:
        by_type["number"] = by_type["number"] + by_type.pop("integer")
    merged_branches = [_merge_same_type_branches(t, bs) for t, bs in by_type.items()]
    if len(merged_branches) == 1 and not nullable:
        return merged_branches[0]
    any_of = list(merged_branches)
    if nullable:
        any_of.append({"type": "null"})
    return {"anyOf": any_of}


def format_allowed_keys(sub_model: type[BaseModel]) -> str:
    """格式化单个判别分支子模型的合法键清单（星号标注必填字段）。"""
    fields = sub_model.model_fields
    if not fields:
        return "无（请传 {} 或省略）"
    hints = set(getattr(sub_model, "_schema_required_hints", ()))
    parts: list[str] = []
    for k, f in fields.items():
        if f.is_required() or k in hints:
            parts.append(f"{k}*(必填)")
        else:
            parts.append(k)
    return ", ".join(parts)


def validate_variant_payload(
    tool_name: str,
    variant_label: str,
    payload_field: str,
    sub_model: type[BaseModel],
    raw_payload: dict[str, Any],
) -> BaseModel:
    """用分支专属 Pydantic 子模型严格校验 dict 负载：杜绝未知键静默吞参并给出精确合法键清单。"""
    fields = sub_model.model_fields
    allowed_desc = format_allowed_keys(sub_model)

    unknown_keys = [k for k in raw_payload if k not in fields]
    required_keys = [k for k, f in fields.items() if f.is_required()]
    missing_keys = [
        k for k in required_keys
        if k not in raw_payload
        or raw_payload[k] is None
        or (isinstance(raw_payload[k], str) and not raw_payload[k].strip())
    ]

    if unknown_keys and missing_keys:
        raise CommandError(
            f"{tool_name}({variant_label}) {payload_field} 包含未知键：{', '.join(unknown_keys)}，"
            f"且缺少必填 {payload_field} 字段：{', '.join(missing_keys)}；允许的键：{allowed_desc}"
        )
    if unknown_keys:
        if not fields:
            raise CommandError(
                f"{tool_name}({variant_label}) {payload_field} 不接受任何字段，"
                f"收到未知键：{', '.join(unknown_keys)}；允许的键：{allowed_desc}"
            )
        raise CommandError(
            f"{tool_name}({variant_label}) {payload_field} 包含未知键：{', '.join(unknown_keys)}；"
            f"允许的键：{allowed_desc}"
        )
    if missing_keys:
        raise CommandError(
            f"{tool_name}({variant_label}) 缺少必填 {payload_field} 字段：{', '.join(missing_keys)}"
            f"（必填：{', '.join(required_keys)}；允许的键：{allowed_desc}）"
        )

    try:
        return sub_model.model_validate(raw_payload)
    except ValidationError as ex:
        errs = [
            f"{'.'.join(str(x) for x in e['loc']) or payload_field}: {e['msg']}"
            for e in ex.errors()[:5]
        ]
        raise CommandError(
            f"{tool_name}({variant_label}) {payload_field} 参数校验失败：{'; '.join(errs)}；"
            f"允许的键：{allowed_desc}"
        ) from ex


@dataclass(frozen=True)
class VariantSchemaSpec:
    """声明判别字段与负载字典字段的强类型 Pydantic 子模型映射（公理二单一事实源）。"""

    payload_field: str
    variants: dict[str, type[BaseModel]]
    discriminator: str | None = None
    payload_discriminator: str | None = None
    default_variant: str | None = None

    def resolve_variant(
        self,
        tool_name: str,
        outer: BaseModel,
    ) -> tuple[str, str, type[BaseModel], dict[str, Any]]:
        raw_payload = getattr(outer, self.payload_field)
        if not isinstance(raw_payload, dict):
            raise CommandError(f"{tool_name} 的 {self.payload_field} 必须是对象字典")
        if self.discriminator is not None:
            vname = str(getattr(outer, self.discriminator))
            vlabel = f"{self.discriminator}={vname!r}"
        elif self.payload_discriminator is not None:
            raw_act = raw_payload.get(self.payload_discriminator)
            if raw_act is None:
                vname = str(self.default_variant or "")
                if self.payload_discriminator in raw_payload:
                    raw_payload = {**raw_payload, self.payload_discriminator: vname}
            elif isinstance(raw_act, str):
                vname = raw_act.strip()
                if vname != raw_act:
                    raw_payload = {**raw_payload, self.payload_discriminator: vname}
            else:
                vname = str(raw_act)
            vlabel = f"{self.payload_field}.{self.payload_discriminator}={vname!r}"
        else:
            raise ValueError(f"{tool_name} 的 VariantSchemaSpec 未配置 discriminator")
        sub_model = self.variants.get(vname)
        if sub_model is None:
            raise CommandError(
                f"{tool_name} 无效的分支 {vlabel}（可选：{', '.join(self.variants)}）"
            )
        return vname, vlabel, sub_model, raw_payload

    def validate_payload(self, tool_name: str, outer: BaseModel) -> BaseModel:
        _, vlabel, sub_model, raw_payload = self.resolve_variant(tool_name, outer)
        return validate_variant_payload(tool_name, vlabel, self.payload_field, sub_model, raw_payload)

    def build_variant_legend(self) -> str:
        """从全部强类型子模型自动合成紧凑分支参数图例（零手写漂移）。"""
        summaries: list[str] = []
        for vname, model_cls in self.variants.items():
            hints = set(getattr(model_cls, "_schema_required_hints", ()))
            parts: list[str] = []
            for fname, finfo in model_cls.model_fields.items():
                if self.payload_discriminator and fname == self.payload_discriminator:
                    continue
                if finfo.is_required() or fname in hints:
                    parts.append(f"{fname}*")
                elif finfo.default is not None:
                    parts.append(f"{fname}={_fmt_default(finfo.default)}")
                else:
                    parts.append(f"{fname}?")
            summaries.append(f"{vname}={{{', '.join(parts)}}}")
        if self.discriminator is not None:
            prefix = f"按 {self.discriminator} 严格校验（未知键报错，*必填）："
        else:
            prefix = (
                f"按 {self.payload_discriminator}（默认 {self.default_variant!r}）"
                "严格校验（未知键报错，*必填）："
            )
        return prefix + "; ".join(summaries)

    def build_payload_schema(self, *, nullable: bool = False) -> dict[str, Any]:
        """从全部强类型子模型自动合成带精确 properties 与紧凑分支图例的 JSON Schema。"""
        all_variants = list(self.variants.keys())
        field_entries: dict[str, list[tuple[str, dict[str, Any], str]]] = {}
        for vname, model_cls in self.variants.items():
            sub_schema = inline_schema_refs(strip_schema_titles(model_cls.model_json_schema()))
            props = sub_schema.get("properties") or {}
            for fname, pschema in props.items():
                if not isinstance(pschema, dict):
                    continue
                fdesc = str(pschema.get("description") or "").strip()
                field_entries.setdefault(fname, []).append((vname, pschema, fdesc))

        merged_props: dict[str, Any] = {}
        for fname, entries in field_entries.items():
            prop = _merge_property_types([ps for _, ps, _ in entries])
            # 合并字段说明，清晰标明该字段归属哪些分支
            by_desc: dict[str, list[str]] = {}
            for vname, _, fdesc in entries:
                by_desc.setdefault(fdesc, []).append(vname)
            if len(by_desc) == 1:
                only_desc, vlist = next(iter(by_desc.items()))
                if len(vlist) == len(all_variants):
                    desc_text = only_desc
                else:
                    tag = "/".join(vlist)
                    desc_text = f"[{tag}] {only_desc}" if only_desc else f"[{tag}]"
            else:
                chunks = [
                    f"[{'/'.join(vlist)}] {d}" if d else f"[{'/'.join(vlist)}]"
                    for d, vlist in by_desc.items()
                ]
                desc_text = "; ".join(chunks)
            if desc_text:
                prop["description"] = desc_text
            merged_props[fname] = prop

        legend = self.build_variant_legend()
        obj_schema: dict[str, Any] = {
            "type": "object",
            "additionalProperties": False,
            "properties": merged_props,
        }
        if nullable:
            return {
                "anyOf": [obj_schema, {"type": "null"}],
                "default": None,
                "description": legend,
            }
        obj_schema["description"] = legend
        return obj_schema


class VariantArgsModel(StrictModel):
    """带强类型判别分支负载字典的顶层工具参数模型基类。"""

    tool_name: ClassVar[str]
    variant_spec: ClassVar[VariantSchemaSpec]

    _parsed_payload: BaseModel | None = PrivateAttr(default=None)

    @model_validator(mode="before")
    @classmethod
    def _coerce_null_payload(cls, data: Any) -> Any:
        if isinstance(data, dict):
            pf = cls.variant_spec.payload_field
            if pf in data and data[pf] is None:
                copied = dict(data)
                copied[pf] = {}
                return copied
        return data

    @model_validator(mode="after")
    def _validate_variant_payload(self) -> VariantArgsModel:
        self._parsed_payload = type(self).variant_spec.validate_payload(type(self).tool_name, self)
        return self

    def parsed_payload(self, expected_type: type[_ModelT] | None = None) -> Any:
        payload = self._parsed_payload
        if payload is None:
            payload = type(self).variant_spec.validate_payload(type(self).tool_name, self)
            self._parsed_payload = payload
        if expected_type is not None and not isinstance(payload, expected_type):
            raise TypeError(f"期望子模型 {expected_type.__name__}，实际为 {type(payload).__name__}")
        return payload

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        schema = inline_schema_refs(super().model_json_schema(*args, **kwargs))
        props = schema.get("properties")
        if isinstance(props, dict):
            pf = cls.variant_spec.payload_field
            props[pf] = cls.variant_spec.build_payload_schema(nullable=False)
        return schema


@dataclass(frozen=True)
class ToolDef:
    """单个强类型领域原语工具定义。"""

    name: str
    description: str
    layer: str
    input_model: type[BaseModel]
    handler: Callable[[FactoryRuntime, Any], Any]

    def parameters_schema(self, *, nullable_default_factories: bool = False) -> dict[str, Any]:
        schema = inline_schema_refs(strip_schema_titles(self.input_model.model_json_schema()))
        if nullable_default_factories and isinstance(schema.get("properties"), dict):
            props = dict(schema["properties"])
            is_variant = issubclass(self.input_model, VariantArgsModel)
            vspec = self.input_model.variant_spec if is_variant else None
            for fname, finfo in self.input_model.model_fields.items():
                if finfo.default_factory is None or fname not in props:
                    continue
                if vspec is not None and fname == vspec.payload_field:
                    props[fname] = vspec.build_payload_schema(nullable=True)
                else:
                    raw_prop = dict(props[fname])
                    desc = raw_prop.pop("description", None)
                    wrapped: dict[str, Any] = {
                        "anyOf": [raw_prop, {"type": "null"}],
                        "default": None,
                    }
                    if desc:
                        wrapped["description"] = desc
                    props[fname] = wrapped
            schema = dict(schema)
            schema["properties"] = props
        return schema


class ToolRegistry:
    """唯一工具注册表：同源驱动 MCPServer、AgentLoop 与单测一致性守卫。"""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDef] = {}

    def register(self, tool: ToolDef) -> ToolDef:
        if tool.name in self._tools:
            raise ValueError(f"工具名重复注册：{tool.name}")
        self._tools[tool.name] = tool
        return tool

    def all_tools(self) -> list[ToolDef]:
        return list(self._tools.values())

    def tool_names(self) -> list[str]:
        return list(self._tools.keys())

    def get(self, name: str) -> ToolDef:
        if name not in self._tools:
            raise KeyError(f"未知工具：{name}（可用：{', '.join(self._tools)}）")
        return self._tools[name]

    def dispatch(self, rt: FactoryRuntime, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """经 Pydantic 强校验（含判别分支白名单子模型）后将工具调用路由到对应处理器，参数错误即刻返回精确纠偏提示。"""
        if name not in self._tools:
            raise CommandError(f"未知工具：{name}。可用工具：{', '.join(self._tools)}")
        tdef = self._tools[name]
        fields = tdef.input_model.model_fields
        raw = {
            k: v
            for k, v in (arguments or {}).items()
            if not (v is None and k in fields and fields[k].default_factory is not None)
        }
        try:
            parsed = tdef.input_model.model_validate(raw)
        except ValidationError as ex:
            raw_errs = ex.errors()[:5]
            errs = [f"{'.'.join(str(x) for x in e['loc'])}: {e['msg']}" for e in raw_errs]
            hint = ""
            if any(e.get("type") == "extra_forbidden" for e in raw_errs):
                hint = f"；允许的顶层键：{', '.join(fields)}"
                if issubclass(tdef.input_model, VariantArgsModel):
                    pf = tdef.input_model.variant_spec.payload_field
                    hint += f"（分支业务参数请放入 {pf} 对象内）"
            raise CommandError(f"工具 {name} 参数校验失败：{'; '.join(errs)}{hint}") from ex
        if name not in MODE_PREVIEW_TOOLS:
            _guard_instant_override(rt, name, arguments or {})
        return tdef.handler(rt, parsed)


# 只读/预览类工具允许带 build_mode="instant" 参数（只是查询能力档案，不会建造）
MODE_PREVIEW_TOOLS: frozenset[str] = frozenset({"world_observe", "world_events", "chat_player"})


def _find_instant(node: Any) -> bool:
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "build_mode" and isinstance(v, str) and v.strip().lower() == "instant":
                return True
            if _find_instant(v):
                return True
    elif isinstance(node, list):
        return any(_find_instant(v) for v in node)
    return False


def _guard_instant_override(rt: Any, name: str, arguments: dict[str, Any]) -> None:
    """大模型/MCP 不得单次把施工模式改成 instant（不扣材料直接生成 = 作弊），除非玩家已把全局施工模式设为 instant。"""
    if not _find_instant(arguments):
        return
    settings = getattr(rt, "s", None)
    cfg_mode = getattr(getattr(settings, "build_mode", None), "value", None)
    if cfg_mode == "instant":
        return
    raise CommandError(
        f"工具 {name} 被拒绝：当前施工模式是 {cfg_mode}，不允许单次改用 instant（不扣材料直接生成建筑，等于作弊）。"
        "请去掉 build_mode 用默认模式施工；确实需要 instant 只能由玩家把全局施工模式改成 instant。"
    )
