"""Settings: defaults, then ``.speckeeper.toml``, then environment variables, then flags."""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

from speckeeper.exceptions import ConfigError

CONFIG_FILE = ".speckeeper.toml"

# Doc edits need care, so the default is a strong mid-priced model. Override with
# --model, SPECKEEPER_MODEL or `model` in the config file.
DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_EFFORT = "medium"
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_MAX_TOKENS = 32_000
DEFAULT_MAX_DIFF_CHARS = 100_000
DEFAULT_MAX_DOC_CHARS = 150_000
# Markdown docs checked when the config file doesn't list any. Globs from the
# repository root: `**` matches any number of folders, `*` stays inside one.
DEFAULT_DOCS = ("README.md", "docs/**/*.md")

ENV_MODEL = "SPECKEEPER_MODEL"
ENV_EFFORT = "SPECKEEPER_EFFORT"
ENV_BASE = "SPECKEEPER_BASE"
ENV_ATLASSIAN_SITE = "ATLASSIAN_SITE"


def _anywhere(*paths: str) -> tuple[str, ...]:
    """Match ``paths`` in any folder, not just at the root (useful in monorepos)."""
    return tuple(pattern for path in paths for pattern in (path, f"*/{path}"))


# Generated or vendored files that are often committed but add noise and cost, not
# anything a doc describes. Git pathspec rules, from the repository root: `*` also
# matches `/`, and a plain path matches that file or everything under that folder.
#
# One rule: file patterns match in any folder (monorepos); folder patterns match only
# at the root, so `vendor` does not hide a hand-written `app/services/vendor/`.
# Never add a pattern that could match code someone wrote by hand. Extension patterns
# (`*.lock`, `*.lockfile`, `*.min.js`) are safe because the extension itself marks
# the file as generated. Anchor fixed names with `_anywhere` instead of a leading `*`,
# so `zz_generated.*` cannot match `notzz_generated.go`.
DEFAULT_EXCLUDE_PATTERNS: tuple[str, ...] = (
    # Lock files: Gemfile.lock, yarn.lock, composer.lock, poetry.lock, uv.lock,
    # Cargo.lock, Podfile.lock, pubspec.lock, mix.lock, gradle.lockfile, ...
    "*.lock",
    "*.lockfile",
    *_anywhere(
        "package-lock.json",  # npm
        "npm-shrinkwrap.json",  # npm
        "pnpm-lock.yaml",  # pnpm
        "go.sum",  # Go
        "go.work.sum",  # Go workspaces
        "packages.lock.json",  # NuGet (.NET)
        "Package.resolved",  # Swift Package Manager
        ".terraform.lock.hcl",  # Terraform
    ),
    # Minified bundles, source maps and Jest/Vitest snapshots (React, Angular, ...)
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.snap",
    # Rails: schema dumps generated from migrations (the migration is the real change)
    # and precompiled assets
    *_anywhere("db/schema.rb", "db/structure.sql"),
    "public/assets",
    "public/packs",
    # PHP / Laravel: Vite build output and generated IDE helpers
    "public/build",
    *_anywhere("_ide_helper.php", "_ide_helper_models.php", ".phpstorm.meta.php"),
    # Java / Kotlin: Gradle and Maven wrapper scripts (also in Android folders)
    *_anywhere("gradlew", "gradlew.bat", "mvnw", "mvnw.cmd"),
    # Generated code: protobuf/gRPC (Go, Python), Kubernetes deepcopy (Go),
    # build_runner and freezed (Dart/Flutter)
    "*.pb.go",
    "*.pb.gw.go",
    *_anywhere("zz_generated.*"),
    "*_pb2.py",
    "*_pb2.pyi",
    "*_pb2_grpc.py",
    "*.g.dart",
    "*.freezed.dart",
    # .NET: designer files and the Entity Framework model snapshot (like schema.rb)
    "*.Designer.cs",
    *_anywhere("Migrations/*ModelSnapshot.cs"),
    # Xcode project file (Swift / iOS)
    "*.pbxproj",
    # Third-party code checked in by Composer, Bundler, importmap or `go mod vendor`
    "vendor",
)


@dataclass(frozen=True, slots=True)
class Settings:
    model: str = DEFAULT_MODEL
    effort: str = DEFAULT_EFFORT
    max_tokens: int = DEFAULT_MAX_TOKENS
    max_diff_chars: int = DEFAULT_MAX_DIFF_CHARS
    max_doc_chars: int = DEFAULT_MAX_DOC_CHARS
    base: str | None = None  # None: work it out (CI base branch, origin's default, main)
    docs: tuple[str, ...] = DEFAULT_DOCS  # Markdown files or globs in the repository
    pages: tuple[str, ...] = ()  # Confluence page URLs checked on every run
    atlassian_site: str | None = None  # e.g. https://your-site.atlassian.net
    exclude: tuple[str, ...] = ()  # extra globs to leave out of the diff
    default_excludes: bool = True

    @property
    def exclude_patterns(self) -> tuple[str, ...]:
        defaults = DEFAULT_EXCLUDE_PATTERNS if self.default_excludes else ()
        return (*defaults, *self.exclude)

    def with_overrides(self, **overrides: Any) -> Settings:
        """A copy with every override that isn't None applied, then validated."""
        return _validated(replace(self, **{k: v for k, v in overrides.items() if v is not None}))


_INT_FIELDS = ("max_tokens", "max_diff_chars", "max_doc_chars")
_LIST_FIELDS = ("docs", "pages", "exclude")
_BOOL_FIELDS = ("default_excludes",)


def _validated(settings: Settings) -> Settings:
    if settings.effort not in EFFORT_LEVELS:
        raise ConfigError(
            f"Unknown effort {settings.effort!r}; use one of {', '.join(EFFORT_LEVELS)}."
        )
    for name in _INT_FIELDS:
        if getattr(settings, name) <= 0:
            raise ConfigError(f"{name} must be a positive number.")
    if not settings.model.strip():
        raise ConfigError("model must not be empty.")
    return settings


def _from_file(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Could not read {path.name}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path.name} is not valid TOML: {exc}") from exc
    known = {field.name for field in fields(Settings)}
    values: dict[str, Any] = {}
    for key, value in data.items():
        if key not in known:
            raise ConfigError(f"Unknown setting {key!r} in {path.name}.")
        if key in _LIST_FIELDS:
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ConfigError(f"{key} in {path.name} must be a list of strings.")
            value = tuple(value)
        elif key in _INT_FIELDS:
            if not isinstance(value, int) or isinstance(value, bool):
                raise ConfigError(f"{key} in {path.name} must be a whole number.")
        elif key in _BOOL_FIELDS:
            if not isinstance(value, bool):
                raise ConfigError(f"{key} in {path.name} must be true or false.")
        elif not isinstance(value, str):
            raise ConfigError(f"{key} in {path.name} must be a string.")
        values[key] = value
    return values


def load_settings(root: Path, env: Mapping[str, str]) -> Settings:
    """Defaults, overridden by ``.speckeeper.toml`` at ``root``, then by the environment.
    Flags are applied afterwards with :meth:`Settings.with_overrides`."""
    settings = Settings()
    config = root / CONFIG_FILE
    if config.is_file():
        settings = replace(settings, **_from_file(config))
    from_env = {
        "model": env.get(ENV_MODEL) or None,
        "effort": (env.get(ENV_EFFORT) or "").strip().lower() or None,
        "base": env.get(ENV_BASE) or None,
        "atlassian_site": env.get(ENV_ATLASSIAN_SITE) or None,
    }
    return settings.with_overrides(**from_env)
