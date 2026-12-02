import re

import pytest
import typer

from spa_crawler import cli


def test_clean_base_url() -> None:
    assert cli.clean_base_url(" https://example.com/?x=1 ") == "https://example.com/?x=1"
    root_with_query = "https://example.com/?prefix=/docs/"
    assert cli.clean_base_url(root_with_query) == root_with_query
    with pytest.raises(typer.BadParameter):
        cli.clean_base_url("not a url")


def test_clean_max_confidence_for_not_export() -> None:
    almost_one = 0.9999
    assert cli.clean_max_confidence_for_not_export(0.0) == 0.0
    assert cli.clean_max_confidence_for_not_export(almost_one) == almost_one

    with pytest.raises(typer.BadParameter) as exc:
        cli.clean_max_confidence_for_not_export(1.0)
    assert exc.value.param_hint and "--max-confidence-for-not-export" in exc.value.param_hint


def test_clean_login_options_not_required() -> None:
    assert cli.clean_login_options(False, None, None, None, None, None) == ("", "", "", "", "")


def test_clean_login_options_with_values() -> None:
    result = cli.clean_login_options(
        True, "/login/", " user ", " pass ", " input[name='l'] ", " input[name='p'] "
    )
    assert result == ("/login", "user", "pass", "input[name='l']", "input[name='p']")


def test_clean_login_options_uses_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter(["/login", "u", "p", "#u", "#p"])

    def fake_prompt(*_args: object, **_kwargs: object) -> str:
        return next(answers)

    monkeypatch.setattr(typer, "prompt", fake_prompt)
    result = cli.clean_login_options(True, None, None, None, None, None)
    assert result == ("/login", "u", "p", "#u", "#p")


def test_clean_login_options_rejects_root_login_path() -> None:
    with pytest.raises(typer.BadParameter):
        cli.clean_login_options(True, "/", "u", "p", "#u", "#p")


def test_clean_login_options_missing_login_path_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(typer, "prompt", lambda *_a, **_k: "   ")
    with pytest.raises(typer.BadParameter):
        cli.clean_login_options(True, None, "u", "p", "#u", "#p")


def test_clean_concurrency_settings_clamps() -> None:
    s = cli.clean_concurrency_settings(min_c=5, max_c=1, desired_c=100)
    assert s.min_concurrency == 5  # noqa: PLR2004
    assert s.max_concurrency == 5  # noqa: PLR2004
    assert s.desired_concurrency == 5  # noqa: PLR2004


@pytest.mark.parametrize(
    ("path", "encoded_path"), [("/login", "/login"), ("/sign[in]", "/sign%5Bin%5D")]
)
def test_clean_include_exclude_links_defaults(path: str, encoded_path: str) -> None:
    include, exclude = cli.clean_include_exclude_links(
        "https://example.com",
        login_required=True,
        login_path=path,
        include_links_regexes=None,
        exclude_links_regexes=None,
        include_links_globs=None,
        exclude_links_globs=None,
    )
    assert isinstance(include[0], re.Pattern)
    assert include[0].match("https://example.com")
    assert include[0].match("https://example.com/a")
    assert not include[0].match("https://example.com.evil/a")
    assert isinstance(exclude[0], re.Pattern)
    assert exclude[0].match(f"https://example.com{path}?from=home")
    assert exclude[0].match(f"https://example.com{encoded_path}/step2")
    assert not exclude[0].match(f"https://example.com{path}-help")


@pytest.mark.parametrize("base_path", ["/app", "/a%2fb"])
def test_clean_include_exclude_links_defaults_for_path_base(base_path: str) -> None:
    include, exclude = cli.clean_include_exclude_links(
        f"https://example.com{base_path}/",
        login_required=False,
        login_path="/login",
        include_links_regexes=None,
        exclude_links_regexes=None,
        include_links_globs=None,
        exclude_links_globs=None,
    )
    assert isinstance(include[0], re.Pattern)
    assert include[0].match(f"https://example.com{base_path}?tab=2")
    assert include[0].match(f"https://example.com{base_path}/docs")
    assert not include[0].match(f"https://example.com{base_path}-other")
    assert exclude == []


def test_clean_include_exclude_links_custom_and_dedup() -> None:
    include, exclude = cli.clean_include_exclude_links(
        "https://example.com",
        login_required=False,
        login_path="/login",
        include_links_regexes=["^https://example.com/a", " ^https://example.com/a "],
        exclude_links_regexes=["^https://example.com/x"],
        include_links_globs=["https://example.com/**", "https://example.com/**"],
        exclude_links_globs=["https://example.com/private/**"],
    )
    assert len(include) == 2  # noqa: PLR2004
    assert len(exclude) == 2  # noqa: PLR2004


def test_clean_include_exclude_links_bad_include_regex_is_cli_error() -> None:
    with pytest.raises(typer.BadParameter) as e:
        cli.clean_include_exclude_links(
            "https://example.com",
            login_required=False,
            login_path="/login",
            include_links_regexes=["["],
            exclude_links_regexes=None,
            include_links_globs=None,
            exclude_links_globs=None,
        )
    assert e.value.param_hint and "--include-links-regex" in e.value.param_hint


def test_clean_include_exclude_links_bad_exclude_regex_is_cli_error() -> None:
    with pytest.raises(typer.BadParameter) as e:
        cli.clean_include_exclude_links(
            "https://example.com",
            login_required=False,
            login_path="/login",
            include_links_regexes=None,
            exclude_links_regexes=["("],
            include_links_globs=None,
            exclude_links_globs=None,
        )
    assert e.value.param_hint and "--exclude-links-regex" in e.value.param_hint


def test_clean_additional_crawl_entrypoint_urls() -> None:
    values = [
        "https://example.com/a/",
        " https://example.com/a/ ",
        "https://example.com/b?q=a%2Fb",
        "https://example.com/?prefix=/docs/",
        "   ",
    ]
    assert cli.clean_additional_crawl_entrypoint_urls("https://example.com", values) == [
        "https://example.com/a/",
        "https://example.com/b?q=a%2Fb",
        "https://example.com/?prefix=/docs/",
    ]


def test_clean_additional_crawl_entrypoint_urls_rejects_other_origin() -> None:
    with pytest.raises(typer.BadParameter):
        cli.clean_additional_crawl_entrypoint_urls(
            "https://example.com", ["https://other.example.com/a"]
        )


def test_clean_ignore_http_error_status_codes() -> None:
    assert cli.clean_ignore_http_error_status_codes(None) == [400, 404, 405, 410]
    assert cli.clean_ignore_http_error_status_codes([404, 404, 410]) == [404, 410]


def test_clean_api_path_prefixes() -> None:
    assert cli.clean_api_path_prefixes(None) == []
    assert cli.clean_api_path_prefixes(["api", "/api", " /v1/ "]) == ["/api", "/v1"]


def test_clean_api_path_prefixes_bad_value() -> None:
    with pytest.raises(typer.BadParameter) as e:
        cli.clean_api_path_prefixes([r"/api\test"])
    assert e.value.param_hint and "--api-path-prefix" in e.value.param_hint


def test_is_containerized_detects_marker_files(monkeypatch: pytest.MonkeyPatch) -> None:
    marker_paths = {"/.dockerenv"}

    monkeypatch.setattr(cli.Path, "exists", lambda self: str(self) in marker_paths)
    assert cli.is_containerized() is True


def test_validate_runtime_mode_rejects_headful_in_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "is_containerized", lambda: True)
    with pytest.raises(typer.BadParameter) as e:
        cli.validate_runtime_mode(headless=False)
    assert e.value.param_hint and "--headless" in e.value.param_hint


def test_validate_runtime_mode_allows_headless_in_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "is_containerized", lambda: True)
    cli.validate_runtime_mode(headless=True)


def test_is_cli_param_error() -> None:
    assert cli.is_cli_param_error(typer.BadParameter("x"))
    assert not cli.is_cli_param_error(RuntimeError("x"))
