"""Shared conventions for reading and building NodeCanvas and FullSerializer values."""

from __future__ import annotations

import re
from typing import Any, Iterable, Mapping, Optional

from . import fsjson
from .csharp import ClassDecl
from .schema import bare_name, generic_args, simple_name

SUPPORTED_MAJOR = 3

# Serialized fields shared by nodes, blackboard parameters, variables and mappings.
VALUE = "_value"
VARIABLE_ID = "_id"
TARGET_VARIABLE_ID = "_targetVariableID"
SUBGRAPH_VARIABLE_ID = "_targetSubGraphVariableID"
VARIABLE_MAP = "_variablesMap"
NODE_UID = "_UID"
TARGET_NODE_UID = "_targetNodeUID"

ENDPOINTS = ("_sourceNode", "_targetNode")
STRUCTURAL_FIELDS = fsjson.METADATA.union(ENDPOINTS)

TASK_FIELDS = {
    "_condition": "ConditionTask",
    "_action": "ActionTask",
    "_conditionList": "ConditionList",
    "_actionList": "ActionList",
}


def declared_task(value: Any, declared: str) -> Any:
    """FullSerializer omits the type of a concrete task list. Keep the source object untouched."""
    if (
        isinstance(value, dict)
        and fsjson.TYPE not in value
        and fsjson.REFERENCE not in value
        and declared.removeprefix("NodeCanvas.Framework.") in ("ActionList", "ConditionList")
    ):
        return {fsjson.TYPE: "NodeCanvas.Framework." + simple_name(declared), **value}
    return value


REFLECTION = {
    "ExecuteFunction_Multiplatform": "call",
    "CheckFunction_Multiplatform": "check",
    "CheckProperty_Multiplatform": "check",
    "GetProperty_Multiplatform": "get",
}
FIELD_TASKS = {"GetField": "get", "SetField": "set", "CheckField": "check"}


def reflection_field(type_name: str) -> Optional[str]:
    """Descriptor serialized by the built-in reflection tasks."""
    if type_name.startswith("NodeCanvas.Tasks."):
        name = simple_name(type_name)
        if name in REFLECTION or name == "SetProperty_Multiplatform":
            return "method"
        if name in FIELD_TASKS or name in ("GetField_Multiplatform", "SetField_Multiplatform"):
            return "field"
    return None


PARAM_TYPES = ("BBParameter", "BBObjectParameter", "BBMappingParameter", "TaskAgentParameter")
_PARAM_KEYS = frozenset({VALUE, "_type", "_name", TARGET_VARIABLE_ID})


def is_parameter(obj: dict, declared: Optional[str] = None) -> bool:
    """Distinguish BBParameters and mappings from arbitrary serialized C# fields."""
    if TARGET_VARIABLE_ID in obj or SUBGRAPH_VARIABLE_ID in obj:
        return True
    if (declared or "").startswith(PARAM_TYPES):
        return True
    if fsjson.TYPE in obj:
        return simple_name(fsjson.type_name(obj)) in PARAM_TYPES
    return (VALUE in obj or "_name" in obj) and obj.keys() <= _PARAM_KEYS


def is_connection(owner: dict) -> bool:
    return "_sourceNode" in owner and "_targetNode" in owner


def source_id(connection: dict) -> str:
    return connection["_sourceNode"][fsjson.REFERENCE]


def target_id(connection: dict) -> str:
    return connection["_targetNode"][fsjson.REFERENCE]


def connection_data(connection: dict) -> dict:
    return {k: v for k, v in connection.items() if k not in STRUCTURAL_FIELDS}


def set_endpoints(connection: dict, source: str, target: str) -> None:
    connection["_sourceNode"] = {fsjson.REFERENCE: source}
    connection["_targetNode"] = {fsjson.REFERENCE: target}


def remap_connections(connections: Iterable[dict], mapping: Mapping[str, str]) -> None:
    """Update both ends without touching metadata, conditions or connection order."""
    for connection in connections:
        for key in ENDPOINTS:
            endpoint = connection[key]
            endpoint[fsjson.REFERENCE] = mapping[endpoint[fsjson.REFERENCE]]


SUBGRAPH_FIELDS = {
    "_subTree": "BehaviourTree",
    "_nestedBT": "BehaviourTree",
    "_nestedFSM": "FSM",
    "_nestedDLG": "DialogueTree",
    "_subGraph": "Graph",
    "_subFSM": "FSM",
    "_subDialogue": "DialogueTree",
}
NESTED_KEYS = tuple(SUBGRAPH_FIELDS)


def subgraph_field(node: dict) -> Optional[str]:
    return next((k for k in NESTED_KEYS if k in node), None)


def jump_target(node: dict) -> Optional[str]:
    return (node.get("_sourceNodeUID") or {}).get(TARGET_NODE_UID)


SUBGRAPH_NODES = {
    "SubTree": "_subTree",
    "NestedBTState": "_nestedBT",
    "ConcurrentSubTree": "_subTree",
    "NestedFSM": "_nestedFSM",
    "NestedFSMState": "_nestedFSM",
    "ConcurrentSubFSM": "_subFSM",
    "NestedDT": "_nestedDLG",
    "NestedDTState": "_nestedDLG",
    "SubDialogueTree": "_subDialogue",
}
KIND_NAMESPACES = {
    "bt": "NodeCanvas.BehaviourTrees",
    "fsm": "NodeCanvas.StateMachines",
    "dt": "NodeCanvas.DialogueTrees",
}
VECTOR_COMPONENTS = {
    "Vector2": "xy",
    "Vector3": "xyz",
    "Vector4": "xyzw",
    "Quaternion": "xyzw",
    "Color": "rgba",
    "Vector2Int": "xy",
    "Vector3Int": "xyz",
}


UNITY_OBJECT_BASES = {
    "Object",
    "GameObject",
    "Component",
    "Behaviour",
    "MonoBehaviour",
    "ScriptableObject",
    "Transform",
    "Graph",
    "AudioClip",
    "Texture",
    "Texture2D",
    "Sprite",
    "Material",
    "Mesh",
    "AnimationClip",
    "RuntimeAnimatorController",
    "TextAsset",
}
CS_ALIASES = {
    "Boolean": "bool",
    "Single": "float",
    "Double": "double",
    "Int32": "int",
    "Int64": "long",
    "String": "string",
    "Object": "object",
    "Byte": "byte",
    "Char": "char",
    "UInt32": "uint",
}


def type_alias(name: str) -> str:
    """``System.Single`` / ``Single`` -> ``float``; ``List<Pawn>`` stays as is."""
    base = name.split(".")[-1]
    return CS_ALIASES.get(base, base)


def alias_generic(s: str) -> str:
    return re.sub(
        r"(?<![.\w])(Boolean|Single|Double|Int32|Int64|String|Byte|Char|UInt32)\b", lambda m: type_alias(m.group(1)), s
    )


def bb_inner(ftype: Optional[str]) -> Optional[str]:
    if not ftype:
        return None
    m = re.match(r"^BBParameter<(.+)>$", ftype)
    return m.group(1) if m else None


def element_type(t: Optional[str]) -> Optional[str]:
    if not t:
        return None
    m = re.match(r"^(?:List|IList|IEnumerable)<(.+)>$", t)
    if m:
        return m.group(1)
    if t.endswith("[]"):
        return t[:-2]
    if t.startswith(("System.Collections.Generic.List`", "System.Collections.Generic.IList`")):
        args = generic_args(t)
        return bare_name(args[0]) if args else None
    return None


def is_default(v: Any) -> bool:
    if v is None or v is False:
        return True
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v == 0:
        return True
    if v == {}:
        return True
    return False


def set_position(node: dict, x: float, y: float) -> None:
    """Set ``_position`` keeping FullSerializer key order (fields, ``$type``, ``$id`` last)."""
    # FullSerializer omits members equal to the default, so zero components are left out
    pos = {k: float(v) for k, v in (("x", x), ("y", y)) if float(v) != 0.0}
    if "_position" in node:
        node["_position"] = pos
        return
    tail = {k: node.pop(k) for k in (fsjson.TYPE, fsjson.OBJECT_ID) if k in node}
    node["_position"] = pos
    node.update(tail)


def dict_args(t: Optional[str]):
    """``Dictionary<K, V>`` -> ``(K, V)`` (top-level comma), else ``None``."""

    m = re.match(r"^\s*(?:System\.Collections\.Generic\.)?Dictionary<(.+)>\s*$", t or "")
    if not m:
        return None
    body, depth = m.group(1), 0
    for i, ch in enumerate(body):
        depth += ch == "<"
        depth -= ch == ">"
        if ch == "," and depth == 0:
            return body[:i].strip(), body[i + 1 :].strip()
    return None


def is_unity_object(schema, t: Optional[str], ctx: Optional[ClassDecl] = None) -> bool:
    """A scalar Unity object reference, as distinct from an enum or an integer."""
    if not t or "<" in t or "`" in t or t.endswith("[]") or t == "System.Object":
        return False
    name = t.split(".")[-1]
    if name in UNITY_OBJECT_BASES:
        return True
    if schema is None:
        return False
    decl = schema.find(t) or schema.find_simple(name, ctx)
    return decl is not None and any(
        any(re.sub(r"<.*>", "", b).split(".")[-1] in UNITY_OBJECT_BASES for b in c.bases) for c in schema.chain(decl)
    )
