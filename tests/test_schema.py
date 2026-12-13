import tomllib

import pytest

from xfc_core import tomlw
from xfc_core.errors import SchemaError
from xfc_core.schema import Field, Schema

SPECS = {
    "quality": {"type": "int", "default": 90, "min": 1, "max": 100, "label": "Quality"},
    "lossless": {"type": "bool", "default": False},
    "scale": {"type": "float", "default": 1, "min": 0.1},
    "mode": {"type": "enum", "default": "rgb", "choices": ["rgb", "gray"]},
    "token": {"type": "str", "default": "", "secret": True},
}


def test_defaults_and_validate() -> None:
    s = Schema.from_specs(SPECS)
    assert s.defaults()["quality"] == 90
    out = s.validate({"quality": 50, "scale": 2})
    assert out["quality"] == 50
    assert out["scale"] == 2.0 and isinstance(out["scale"], float)
    assert out["mode"] == "rgb"


def test_validate_problems() -> None:
    s = Schema.from_specs(SPECS)
    with pytest.raises(SchemaError) as e:
        s.validate({"quality": 0, "lossless": 1, "mode": "cmyk", "nope": 1})
    assert set(e.value.problems) == {"quality", "lossless", "mode", "nope"}
    assert s.validate({"nope": 1}, allow_unknown=True) == s.defaults()


def test_non_finite_floats() -> None:
    s = Schema.from_specs(SPECS)
    for value in (float("nan"), float("inf")):
        with pytest.raises(SchemaError, match="finite"):
            s.validate({"scale": value})
    with pytest.raises(SchemaError):
        Field.from_spec("x", {"type": "float", "default": float("nan")})


def test_bool_is_not_int() -> None:
    s = Schema.from_specs(SPECS)
    with pytest.raises(SchemaError):
        s.validate({"quality": True})


@pytest.mark.parametrize(
    ("key", "text", "value"),
    [
        ("quality", "80", 80),
        ("lossless", "yes", True),
        ("lossless", "OFF", False),
        ("scale", "0.5", 0.5),
        ("mode", "gray", "gray"),
        ("token", " x ", " x "),
    ],
)
def test_parse(key: str, text: str, value: object) -> None:
    assert Schema.from_specs(SPECS).parse(key, text) == value


@pytest.mark.parametrize(
    ("key", "text"),
    [
        ("quality", "x"),
        ("quality", "101"),
        ("lossless", "maybe"),
        ("mode", "cmyk"),
        ("nope", "1"),
        ("scale", "nan"),
        ("scale", "inf"),
        ("scale", "-Infinity"),
    ],
)
def test_parse_invalid(key: str, text: str) -> None:
    with pytest.raises(SchemaError):
        Schema.from_specs(SPECS).parse(key, text)


def test_bad_specs() -> None:
    with pytest.raises(SchemaError):
        Field.from_spec("x", {"type": "list", "default": []})
    with pytest.raises(SchemaError):
        Field.from_spec("x", {"type": "int"})
    with pytest.raises(SchemaError):
        Field.from_spec("x", {"type": "enum", "default": "a"})
    with pytest.raises(SchemaError):
        Field.from_spec("x", {"type": "int", "default": 5, "max": 3})


def test_describe_and_redact() -> None:
    s = Schema.from_specs(SPECS)
    d = {f["name"]: f for f in s.describe()}
    assert d["quality"]["max"] == 100 and d["token"]["secret"]
    assert s.redact({"token": "abc", "quality": 3}) == {"token": "***", "quality": 3}


def test_toml_roundtrip() -> None:
    data = {
        "schema-version": 2,
        "name": 'quote " back\\slash\nnewline\x01',
        "on": True,
        "ratio": 0.25,
        "big": 1e300,
        "list": [1, "a", False],
        "weird key": 1,
        "sub": {"a": 1, "deeper": {"b": "c"}},
    }
    text = tomlw.dumps(data)
    assert tomllib.loads(text) == data


def test_toml_rejects_unknown_types() -> None:
    with pytest.raises(TypeError):
        tomlw.dumps({"x": object()})
