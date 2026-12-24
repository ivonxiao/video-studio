"""Read labelled plain text from models and validate the resulting application data."""
from functools import cache
import re


PATH = r"[A-Za-z_][A-Za-z0-9_-]*(?:\.(?:[A-Za-z_][A-Za-z0-9_-]*|[0-9]+))*"
SECTION = re.compile(rf"^\[({PATH})\]$")
FIELD = re.compile(rf"^({PATH})\s*[:：]\s*(.*)$")
EMPTY = {"", "none", "null", "unknown", "-", "—"}


class ModelTextError(ValueError):
    pass


def field_shape(spec, definitions):
    alternatives=spec.get("anyOf",())
    nullable=any(choice.get("type")=="null" for choice in alternatives)
    if alternatives:
        spec=next((choice for choice in alternatives if choice.get("type")!="null"),spec)
    if ref:=spec.get("$ref"):
        spec=definitions[ref.rsplit("/",1)[-1]]
    return spec,nullable


def field_label(spec, definitions):
    spec,nullable=field_shape(spec,definitions)
    if choices:=spec.get("enum"):
        label="one of "+" / ".join(map(str,choices))
    elif spec.get("type")=="array":
        items=spec.get("items") or spec["prefixItems"][0]
        label=f"{field_label(items,definitions)} values separated by |"
    else:
        label={"integer":"integer","number":"number","boolean":"true or false"}.get(spec.get("type"),"text")
    return label+" or unknown" if nullable else label


@cache
def output_layout(schema):
    shape=schema.model_json_schema()
    definitions=shape.get("$defs",{})
    lines=[]

    def layout(spec,path=""):
        nested=[]
        if path:
            lines.append(f"[{path}]")
        for name,field in spec.get("properties",{}).items():
            target,nullable=field_shape(field,definitions)
            child_path=f"{path}.{name}" if path else name
            if target.get("type")=="object":
                nested.append((target,child_path))
            elif target.get("type")=="array" and (items:=field_shape(target.get("items",{}),definitions)[0]).get("type")=="object":
                nested.append((items,child_path+".1"))
            else:
                required="required" if name in spec.get("required",()) else "optional"
                lines.append(f"{name}: {field_label(field,definitions)} ({required})")
        for target,child_path in nested:
            layout(target,child_path)

    layout(shape)
    return "\n".join(lines)


def output_instructions(schema):
    if hasattr(schema,"parse_model_text"):
        return ""
    return (
        "\n\nReturn labelled plain text using the field layout below. Write one field per line as name: value. "
        "Replace the example value types with your actual values. Use section headings such as [assets.1] "
        "for numbered records, with consecutive numbers starting at 1. Use the full path for any nested section. "
        "Use [root] to return to top-level fields. At the parent level, write field: none for an empty record list. "
        "Separate simple list items with | and indent any continuation of a text value. Use unknown only for "
        "fields that allow it. Skip optional fields without evidence. Start with a field or section heading.\n"
        +output_layout(schema)
    )


def text_records(text):
    result={}
    current=result
    active=None
    for raw in text.splitlines():
        line=re.sub(r"^(?:#{1,6}\s+|[-*+]\s+)","",raw.strip())
        line=re.sub(r"^\*\*([^*]+)\*\*",r"\1",line)
        if not line or line.startswith(("~~~","\x60\x60\x60")):
            continue
        if heading:=SECTION.fullmatch(line):
            current=result
            active=None
            for key in heading[1].lower().replace("-","_").split(".") if heading[1].lower()!="root" else ():
                current=current.setdefault(key,{})
                if not isinstance(current,dict):
                    raise ModelTextError(f"Use either a value or a section for {heading[1]}, with one definition.")
        elif field:=FIELD.fullmatch(line):
            target=current
            *parents,key=field[1].lower().replace("-","_").split(".")
            for parent in parents:
                target=target.setdefault(parent,{})
                if not isinstance(target,dict):
                    raise ModelTextError(f"Write {field[1]} under a section instead of a scalar value.")
            value=field[2].strip()
            if key in target and target[key]!=value:
                raise ModelTextError(f"Return a single value for {field[1]} in each record.")
            target[key]=value
            active=(target,key)
        elif active and raw[:1].isspace():
            target,key=active
            target[key]=(target[key]+"\n"+line).strip()
    return result


def typed_values(value,spec,definitions):
    spec,nullable=field_shape(spec,definitions)
    kind=spec.get("type")
    if isinstance(value,str) and value.casefold() in EMPTY:
        if nullable:
            return None
        if kind=="array":
            return []
    if isinstance(value,dict) and kind=="object":
        return {key:typed_values(value[key],field,definitions)
                for key,field in spec.get("properties",{}).items() if key in value}
    if kind=="array":
        if isinstance(value,dict):
            if not all(key.isascii() and key.isdecimal() and int(key)>0 for key in value):
                raise ModelTextError("Give each list record a positive number in its section heading.")
            items=[value[key] for key in sorted(value,key=int)]
        else:
            item=field_shape(spec.get("items") or spec["prefixItems"][0],definitions)[0]
            separator=r"\s*\|\s*"
            if item.get("type") in {"integer","number","boolean"} or "enum" in item:
                separator=r"\s*[,，|]\s*"
            items=re.split(separator,value)
        item_fields=spec.get("prefixItems")
        return [typed_values(item,item_fields[i] if item_fields and i<len(item_fields) else spec.get("items",{}),definitions)
                for i,item in enumerate(items)]
    return value


def read_model_text(schema,text,context=None):
    if reader:=getattr(schema,"parse_model_text",None):
        return reader(text,context or {})
    shape=schema.model_json_schema()
    data=typed_values(text_records(text),shape,shape.get("$defs",{}))
    if not data:
        raise ModelTextError("Return the requested plain-text fields and section headings.")
    return schema.model_validate(data,context=context)
