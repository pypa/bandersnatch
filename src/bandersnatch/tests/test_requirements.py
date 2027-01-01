"""
requirement_lines must read requirements files the way pip does. pip's parser is
private API, so it is only used here, to notice when the two differ. It is pinned in
requirements_test.txt, and not skipped when missing, so these tests always run.
"""

import importlib

import pytest
from packaging.requirements import InvalidRequirement, Requirement

from bandersnatch.requirements import parse_package_lines, requirement_lines

HASH = f"--hash=sha256:{'a' * 64}"


@pytest.mark.parametrize(
    "text",
    [
        "foo",
        "foo # note",
        "foo #note",
        "foo\t# note # more",
        "foo#note",
        "  # only a note",
        "#",
        "",
        "foo # note \\\nbar",
        "foo \\\n# note\nbar",
        "foo \\\n  ==1  # note",
        "foo \\",
        f"foo==1 \\\n    {HASH} \\\n    {HASH}\n    # via bar\nbaz==2",
        f"foo==1 {HASH}  # note",
        'foo --config-settings "a=b"',
        'foo[a, b]>=1,<2 ; python_version > "3"  # note',
        "foo @ https://e.com/x.zip#subdirectory=a  # note",
        'foo @ https://e.com/x.zip#sha256=ab ; python_version > "3"',
        "foo @ git+https://e.com/foo.git@v1#egg=foo&subdirectory=a",
        "https://e.com/foo-1.0.tar.gz#sha256=ab",
        "./foo-1.0.tar.gz#sha256=ab",
        "-r other.txt  # note",
        "--index-url https://e.com/#a",
        "-e ./foo#egg=foo",
        "--no-build-isolation",
    ],
)
def test_requirement_lines_match_pip(text: str) -> None:
    req_file = importlib.import_module("pip._internal.req.req_file")
    expected = [
        " ".join(requirement.split())
        for _, line in req_file.preprocess(text)
        if (requirement := req_file.break_args_options(line)[0]).strip()
    ]
    assert list(requirement_lines(text.splitlines())) == expected


@pytest.mark.parametrize(
    "line, expected",
    [
        (
            'https://e.com/foo-1.0.tar.gz ; python_version > "3"',
            'foo ; python_version > "3"',
        ),
        (
            'https://e.com/foo-1.0.tar.gz#sha256=ab ; python_version > "3"',
            'foo ; python_version > "3"',
        ),
        ('./foo-1.0.tar.gz ; python_version > "3"', 'foo ; python_version > "3"'),
        ("C:\\x\\foo-1.0.tar.gz#sha256=ab", "foo"),
        ("git+https://e.com/x.git@v1#egg=Foo_Bar&subdirectory=a", "foo-bar"),
        ("git+https://e.com/x.git#subdirectory=a&egg=foo[bar]", "foo[bar]"),
        # The file name wins over #egg=
        ("https://e.com/foo-1.0.tar.gz#egg=bar", "foo"),
    ],
)
def test_project_name_from_url(line: str, expected: str) -> None:
    assert parse_package_lines([line], strict=True) == {Requirement(expected)}


@pytest.mark.parametrize(
    "line",
    [
        "git+https://e.com/x.git#subdirectory=a",
        "git+https://e.com/x.git#egg=",
        "git+https://e.com/x.git#egg=foo%20bar",
        "git+https://e.com/x.git#egg=-foo-",
        "https://e.com/foo-1.0.tar.gz ; not a marker",
        "https://e.com/foo-1.0.tar.gz ;",
    ],
)
def test_url_without_valid_requirement(
    line: str, caplog: pytest.LogCaptureFixture
) -> None:
    """One bad line must not stop a requirements file from loading"""
    assert parse_package_lines([line, "bar"]) == {Requirement("bar")}
    assert "Skipping requirement line" in caplog.text
    with pytest.raises(InvalidRequirement):
        parse_package_lines([line], strict=True)


@pytest.mark.parametrize("line", ["-r other.txt", "-rother.txt", "--requirement=o.txt"])
def test_included_file_is_not_followed(
    line: str, caplog: pytest.LogCaptureFixture
) -> None:
    assert parse_package_lines([line, "foo"]) == {Requirement("foo")}
    assert f"Not following {line!r}" in caplog.text
    # In a packages list it is a mistake
    with pytest.raises(InvalidRequirement):
        parse_package_lines([line], strict=True)


def test_other_options_are_skipped_without_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    lines = ["--index-url https://e.com", "-c constraints.txt", "# -r other.txt"]
    assert parse_package_lines(lines) == set()
    assert not caplog.records
