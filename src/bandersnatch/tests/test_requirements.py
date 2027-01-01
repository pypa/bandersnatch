"""
requirement_lines must read requirements files the way pip does. pip's parser is
private API, so it is only used here, to notice when the two differ.
"""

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
    ],
)
def test_requirement_lines_match_pip(text: str) -> None:
    req_file = pytest.importorskip("pip._internal.req.req_file")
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
    ],
)
def test_project_name_from_url(line: str, expected: str) -> None:
    assert parse_package_lines([line], strict=True) == {Requirement(expected)}


def test_url_without_project_name() -> None:
    line = "git+https://e.com/x.git#subdirectory=a"
    assert parse_package_lines([line]) == set()
    with pytest.raises(InvalidRequirement):
        parse_package_lines([line], strict=True)
