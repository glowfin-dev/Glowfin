"""Secret masking before excerpts reach a hosted LLM.

Fake credentials are assembled at runtime so no literal in this file looks like a real token to
secret scanners.
"""

from __future__ import annotations

import time

import pytest

from glowfin.generation.prompt import ContextExcerpt
from glowfin.generation.redact import MASK, redact_excerpts, redact_lines, redact_text

GITHUB = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
GROQ = "gs" + "k_" + "Zq8Xw7Vu6Ts5Rq4Po3Nm2Lk1Ji0Hg9Fe8Dc"
ANTHROPIC = "sk-" + "ant-api03-" + "Qw3Er5Ty7Ui9Op1As3Df5Gh7Jk9Lz2Xc4"
AWS_EXAMPLE = "AKIA" + "IOSFODNN7EXAMPLE"  # AWS's documented example key


@pytest.mark.parametrize("secret", [GITHUB, GROQ, ANTHROPIC, AWS_EXAMPLE])
def test_known_key_formats_are_masked(secret: str) -> None:
    line = f'client = Client(key="{secret}")'
    assert redact_text(line) == f'client = Client(key="{MASK}")'


def test_random_literal_assigned_to_a_secret_name_is_masked() -> None:
    assert redact_text('SECRET_KEY = "f8a9S7d6F5a4s3D2f1q0"') == f'SECRET_KEY = "{MASK}"'
    assert redact_text("DB_PASSWORD=Xk29fLq81mZp04TbWr") == f"DB_PASSWORD={MASK}"


@pytest.mark.parametrize(
    "code",
    [
        "api_key = config.groq_api_key.get_secret_value()",
        'token = os.environ["GITHUB_TOKEN"]',
        "password = prompt_for_password(user)",
        'SECRET_KEY = "your-secret-key-here"',
        'author = "Sumanth D"',
        "def rotate_token(token: str) -> str:",
        'TOKEN_URL = "https://auth.example.com/oauth/token/refresh/v2"',
        '"token" -> "defaultTokenProvider"',
        'case "password" -> value',
        'val tokenQuery = """select a from b"""',
    ],
)
def test_ordinary_code_is_left_alone(code: str) -> None:
    assert redact_text(code) == code


# A made-up value, and the same shape in hexadecimal.
VALUE = "aB3dE5fG7hJ9" + "kL1mN3pQ5rS7tU9v"
HEX = "9f86d081884c7d65" + "9a2feaa0c55ad015"


@pytest.mark.parametrize("value", [VALUE, HEX, HEX[:16], "Tr0ub4dor&3!xkcd#2024"])
@pytest.mark.parametrize(
    "line",
    [
        '"api_key": "{}",',
        "'password': '{}',",
        '{{ "clientSecret": "{}" }}',
        'API_KEY: str = "{}"',
        'const apiKey: string = "{}";',
        'const apiKey string = "{}"',
        'const API_KEY: &str = "{}";',
        'apiKey := "{}" // staging',
        'config["api_key"] = "{}"',
        'os.getenv("API_KEY", "{}")',
        '<add key="ApiKey" value="{}"/>',
        "<password>{}</password>",
        '"password" -> "{}",',
        'val password = """{}"""',
        'val apiKey: String = """{}"""',
        '"api_key" -> """{}"""',
        "password = '''{}'''",
        'let password: Option<&str> = Some("{}");',
        'let password = String::from("{}");',
        'let password = r#"{}"#;',
        'string password = @"{}";',
        'string password = $"{}";',
        '"password" to "{}"',
        'Optional<String> password = Optional.of("{}");',
        'let password = #"{}"#',
        'let password = Some "{}"',
        'let password = Some(r#"{}"#);',
        'let password = Some(String::from("{}"));',
        'string password = @$"{}";',
        'const PASSWORD: &\'static str = "{}";',
        'let password: Option<&\'static str> = Some("{}");',
        'let password = br"{}";',
        'let password = br#"{}"#;',
        'map.insert("password", String::from("{}"));',
        'var password: String? = "{}";',
        'password = rb"{}";',
        '{{ "Password", @"{}" }}',
        "{{'token_type': kind, 'access_token': '{}'}}",
        '{{ tokenUrl: opts?.url, clientSecret: "{}" }}',
        "{{'token_type': kind, 'azure.client_secret': '{}'}}",
        "if token_type: config['client_secret'] = '{}'",
        'password: Dict[str,  str] = "{}"',
        'const apiKey = process.env.API_KEY || "{}";',
        'const apiKey: string = process.env.API_KEY ?? "{}";',
        'API_KEY = os.getenv("API_KEY") or "{}"',
        'API_KEY = ENV["API_KEY"] || "{}"',
        '$apiKey = getenv("API_KEY") ?: "{}";',
        "$apiKey = $_ENV['API_KEY'] ?? '{}';",
        'apiKey: config?.apiKey || process.env.API_KEY || "{}",',
        'API_KEY = str(os.environ.get("API_KEY", "")) or "{}"',
    ],
)
def test_every_way_of_writing_a_secret_is_masked(line: str, value: str) -> None:
    assert redact_text(line.format(value)) == line.format(MASK)


@pytest.mark.parametrize(
    "code",
    [
        'let password = env::var("DATABASE_PASSWORD");',
        f'let password = env::var("{VALUE}");',
        f'let password = std::env::var("{VALUE}");',
        f'let password = get_secret("{VALUE}");',
        'let password = Some("your-secret-key-here");',
        f'let token_url = Some("{VALUE}");',
        "let token: &'a str = parts.next().unwrap();",
        f"{{'token': tok, 'commit': '{HEX}'}}",
        f"{{'token': tok, 'commit.sha': '{HEX}'}}",
        "const apiKey = process.env.API_KEY || config.apiKey;",
        'API_KEY = os.getenv("API_KEY") or get_secret("API_KEY")',
        'const apiKey = process.env.API_KEY || "your-secret-key-here";',
        f'const tokenUrl = process.env.TOKEN_URL || "{VALUE}";',
        f'const apiKey = process.env.API_KEY; const id = other || "{VALUE}";',
        f'load(api_key=key, build=number or "{VALUE}")',
    ],
)
def test_non_secret_wrappers_and_names_stay_readable(code: str) -> None:
    assert redact_text(code) == code


def test_a_default_and_a_fallback_on_one_line_are_both_masked() -> None:
    line = 'API_KEY = os.getenv("API_KEY", "{}") or "{}"'
    assert redact_lines([line.format(VALUE, HEX)], "python") == ([line.format(MASK, MASK)], 2)


@pytest.mark.parametrize(
    "line",
    [
        '@api_key "{}"',
        'config :app, :api_key, "{}"',
        '@secret_key "{}"',
    ],
)
def test_elixir_attributes_and_config_values_mask_secrets(line: str) -> None:
    assert redact_text(line.format(VALUE)) == line.format(MASK)


@pytest.mark.parametrize(
    "line",
    [
        "@api_key System.fetch_env!(:api_key)",
        "config :app, :api_key, Application.fetch_env!(:app, :api_key)",
    ],
)
def test_elixir_non_literal_config_values_stay_readable(line: str) -> None:
    assert redact_text(line) == line


@pytest.mark.parametrize(
    "line",
    [
        'curl -H "Authorization: Bearer {}" https://api.example.com',
        '"Authorization": "Basic {}"',
        "DATABASE_URL=postgres://admin:{}@db.internal:5432/app",
        "url = 'https://hooks.slack.com/services/T0AB/B0CD/{}'",
    ],
)
def test_secrets_in_headers_and_addresses_are_masked(line: str) -> None:
    masked = redact_text(line.format(VALUE))
    assert VALUE not in masked and MASK in masked


def test_unquoted_values_are_masked_where_values_are_not_quoted() -> None:
    line = f"api_key: {VALUE}"
    for language in ("yaml", "dotenv", "bash", "dockerfile", None):
        assert redact_lines([line], language) == ([f"api_key: {MASK}"], 1)


@pytest.mark.parametrize("language", ["python", "typescript", "java", "go", None])
@pytest.mark.parametrize(
    "code",
    [
        "client = Client(api_key=settings.OPENAI_API_KEY)",
        "this.accessToken = this.authService.accessToken;",
        "TokenKind token = TokenKind.LeftParenthesis;",
        "cfg.Token = opts.ServiceAccountToken2",
        'tokenizer_name = "openai/gpt-oss-120b"',
        'secret_name = "payments-db-credentials-v2"',
        'secretAnnotation = "runtime.cluster.x-k8s.io/inject-ca-from-secret"',
        'password_url = "https://accounts.example.com/Reset1/password"',
        'token = f"{prefix}-{user_id}-{expires_at}"',
        'string token = $"{user.Id}:{DateTime.UtcNow.Ticks}";',
        "curl ftp://user:passwd@files.internal/README",
        "https://name:aB3dE5fG7h@example.com/path",
        "postgres://${DB_USER}:${DB_PASSWORD}@db/app",
        "`input_tokens_details: ToolUsageInputTokens2Details`",
    ],
)
def test_expressions_names_and_examples_are_left_alone(code: str, language: str | None) -> None:
    assert redact_lines([code], language) == ([code], 0)


def test_perl_data_password_is_masked() -> None:
    lines = ["__DATA__", "password = " + "8fKq2LmZx9" + "1TbVw7RpYc"]
    assert redact_lines(lines, "perl") == (["__DATA__", f"password = {MASK}"], 1)


def test_perl_constant_is_not_a_secret() -> None:
    code = "my $api_key = OAUTH2_KEY_V3X9_DEFAULT;"
    assert redact_lines([code], "perl") == ([code], 0)


def test_code_that_mentions_a_key_header_is_left_alone() -> None:
    lines = [
        "def load_key(text):",
        '    if not text.startswith("-----BEGIN PRIVATE KEY-----"):',
        '        raise ValueError("not a PEM key")',
        "    return parse(text)",
    ]
    assert redact_lines(lines) == (lines, 0)


def test_a_key_built_from_strings_is_masked() -> None:
    lines = [
        'key = "-----BEGIN PRIVATE KEY-----\\n" +',
        '    "MIIEowIBAAKCAQEA0aB1cD2eF3gH4iJ5kL6mN7oP8qR9\\n" +',
        '    "aB4cD5==\\n" +',
        '    "-----END PRIVATE KEY-----"',
        "use(key)",
    ]
    out, masked = redact_lines(lines)
    assert out == [lines[0], MASK, MASK, lines[3], lines[4]] and masked == 1


def test_an_excerpt_that_starts_or_ends_inside_a_key_is_masked() -> None:
    body = [
        "MIIEowIBAAKCAQEA0aB1cD2eF3gH4iJ5kL6mN7oP8qR9",
        "aB4cD5eF6gH7iJ8kL9mN0oP1qR2sT3uV4wX5yZ6",
    ]
    end, begin = "-----END RSA PRIVATE KEY-----", "-----BEGIN RSA PRIVATE KEY-----"
    assert redact_lines([*body, end, "DEBUG = True"])[0] == [MASK, MASK, end, "DEBUG = True"]
    assert redact_lines([begin, *body])[0] == [begin, MASK, MASK]


def test_long_lines_do_not_take_long() -> None:
    started = time.perf_counter()
    parts = ("token", "password_", "a-", "token: a|", "http://a:", "token ", "<token>")
    fallbacks = ("token = a || ", "token = a or ", "token=(", "token=f(a)", "token=[", "token='")
    for part in parts + fallbacks:
        redact_text((part * 2000)[:2000])
    assert time.perf_counter() - started < 2


def test_private_key_block_keeps_its_line_count() -> None:
    lines = [
        "KEY = '''",
        "-----BEGIN RSA PRIVATE KEY-----",
        "MIIEowIBAAKCAQEA0aB1cD2eF3gH4iJ5kL6mN7oP8qR9sT0uV1wX2yZ3",
        "aB4cD5eF6gH7iJ8kL9mN0oP1qR2sT3uV4wX5yZ6aB7cD8eF9gH0iJ1k",
        "-----END RSA PRIVATE KEY-----",
        "'''",
    ]
    out, masked = redact_lines(lines)
    assert len(out) == len(lines)
    assert out[2] == out[3] == MASK
    assert out[1] == lines[1] and out[4] == lines[4]
    assert masked == 1


def test_private_key_on_one_line_is_masked_whole() -> None:
    line = '"key": "-----BEGIN PRIVATE KEY-----\\nMIIEvQ...\\n-----END PRIVATE KEY-----"'
    assert redact_text(line) == MASK


def test_excerpt_spans_and_line_numbers_are_preserved() -> None:
    excerpt = ContextExcerpt(
        file_path="settings.py",
        start_line=10,
        end_line=12,
        symbol="settings",
        symbol_type="module",
        language="python",
        lines=("import os", f'GROQ_KEY = "{GROQ}"', "DEBUG = False"),
    )
    (redacted,), masked = redact_excerpts([excerpt])
    assert masked == 1
    assert redacted.span == excerpt.span
    assert len(redacted.lines) == 3
    assert GROQ not in redacted.text

    clean = ContextExcerpt("a.py", 1, 1, "f", "function", "python", ("return 1",))
    (same,), none = redact_excerpts([clean])
    assert same is clean and none == 0


def test_a_private_key_in_a_zig_multiline_string_is_masked() -> None:
    begin, end = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
    lines = [
        "const key =",
        f"    \\\\{begin}",
        "    \\\\MIIEowIBAAKCAQEA0aB1cD2eF3gH4iJ5kL6mN7oP8qR9",
        "    \\\\aB4cD5==",
        f"    \\\\{end}",
        ";",
    ]

    out, _ = redact_lines(lines)

    assert len(out) == len(lines)
    assert "MIIEow" not in "".join(out) and "aB4cD5" not in "".join(out)
