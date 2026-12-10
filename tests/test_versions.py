import pytest

from xfc_core.errors import VersionError
from xfc_core.versions import SpecifierSet, Version


def test_parse_and_str() -> None:
    v = Version.parse("1.4.0rc2")
    assert (v.major, v.minor, v.patch, v.pre) == (1, 4, 0, ("rc", 2))
    assert str(v) == "1.4.0rc2"
    assert v.is_prerelease
    assert not Version.parse("0.1.0").is_prerelease


@pytest.mark.parametrize("bad", ["1.2", "01.2.3", "1.2.3.4", "1.2.3-rc1", "v1.2.3", "1.2.3rc", ""])
def test_parse_invalid(bad: str) -> None:
    with pytest.raises(VersionError):
        Version.parse(bad)


def test_ordering() -> None:
    order = ["0.9.9", "1.0.0a1", "1.0.0a2", "1.0.0b1", "1.0.0rc1", "1.0.0", "1.0.1", "1.10.0"]
    parsed = [Version.parse(x) for x in order]
    assert sorted(reversed(parsed)) == parsed
    assert Version.parse("1.0.0") == Version.parse("1.0.0")


@pytest.mark.parametrize(
    ("spec", "yes", "no"),
    [
        (">=1.2,<2", ["1.2.0", "1.9.9"], ["1.1.9", "2.0.0", "2.0.0a1"]),
        ("==1.2.*", ["1.2.0", "1.2.7"], ["1.3.0", "1.1.0"]),
        ("!=1.2.*", ["1.3.0"], ["1.2.5"]),
        ("~=1.2", ["1.2.0", "1.9.0"], ["2.0.0", "1.1.0"]),
        ("~=1.2.3", ["1.2.3", "1.2.9"], ["1.3.0", "1.2.2"]),
        ("==1.0.0", ["1.0.0"], ["1.0.1"]),
        ("!=1.0.0", ["1.0.1"], ["1.0.0"]),
        (">1", ["1.0.1"], ["1.0.0"]),
        ("<=1.5", ["1.5.0"], ["1.5.1"]),
        ("", ["0.0.1", "9.9.9"], []),
    ],
)
def test_specifiers(spec: str, yes: list[str], no: list[str]) -> None:
    s = SpecifierSet(spec)
    for v in yes:
        assert s.contains(v), (spec, v)
    for v in no:
        assert not s.contains(v), (spec, v)


def test_prereleases() -> None:
    s = SpecifierSet(">=1.0")
    assert not s.contains("1.1.0b1")
    assert s.contains("1.1.0b1", prereleases=True)
    assert SpecifierSet(">=1.1.0b1").contains("1.1.0b2")  # spec names a pre-release
    assert "1.2.0" in s


@pytest.mark.parametrize("bad", ["1.2", ">=", ">=1.2.3.4", "~=1", ">=1.*", "=>1", ">=1,"])
def test_invalid_specifiers(bad: str) -> None:
    with pytest.raises(VersionError):
        SpecifierSet(bad)


def test_specifier_str_and_eq() -> None:
    assert str(SpecifierSet(" >=1.2 , <2 ")) == ">=1.2,<2"
    assert SpecifierSet(">=1.2,<2") == SpecifierSet(">=1.2, <2")
