"""Subprocess wrapper around ``lmstudio-caplift.exe``."""
from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, List, Optional, Sequence

from .config import (
    AppConfig,
    DEFAULT_TIMEOUT_SECONDS,
    find_cli,
    sane_timeout,
)
from .models import RegistryView
from .parser import DryRunPreview, ParseError, parse_dry_run, parse_registry_json
from .quantized import merge_quantized_models


class CliError(RuntimeError):
    """Base class for problems talking to lmstudio-caplift."""


class CliNotFoundError(CliError):
    """The caplift executable could not be located."""


class CliTimeoutError(CliError):
    """The command did not finish within the configured timeout."""


class CliCommandError(CliError):
    """The command ran but returned a non-zero exit code."""

    def __init__(self, message: str, result: "CliResult") -> None:
        super().__init__(message)
        self.result = result


@dataclass
class CliResult:
    """Outcome of one CLI invocation."""

    args: Sequence[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    duration_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def combined_output(self) -> str:
        parts = [part for part in (self.stdout, self.stderr) if part and part.strip()]
        return "\n".join(parts).strip()

    @property
    def command_line(self) -> str:
        return " ".join(_quote_for_display(part) for part in self.args)


def _quote_for_display(value: str) -> str:
    return f'"{value}"' if any(char in value for char in ' \t"') else value


def _no_window_kwargs() -> dict:
    """Keep subprocesses from flashing a console window in the frozen UI."""
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


@dataclass
class CliRunner:
    """Runs caplift commands and parses their output.

    A runner is cheap; the UI builds a fresh one per action so that settings
    changes (paths, timeout) take effect immediately.
    """

    cli_path: Path
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    hub_models_dir: Optional[str] = None
    lms_path: Optional[str] = None

    # ---- construction --------------------------------------------------

    @classmethod
    def from_config(cls, config: AppConfig) -> "CliRunner":
        """Build a runner from saved settings, or raise if the CLI is missing."""
        resolved = find_cli(config.cli_path)
        if resolved is None:
            raise CliNotFoundError(
                "lmstudio-caplift.exe was not found. Place it next to this UI "
                "executable, or set its location in Settings."
            )
        return cls(
            cli_path=resolved,
            timeout_seconds=_sane_timeout(config.timeout_seconds),
            hub_models_dir=config.hub_models_dir,
            lms_path=config.lms_path,
        )

    # ---- low level -----------------------------------------------------

    def run(self, args: Sequence[str], timeout: Optional[int] = None) -> CliResult:
        """Run one subcommand and capture its output."""
        command: List[str] = [str(self.cli_path), *args]
        limit = _sane_timeout(timeout if timeout is not None else self.timeout_seconds)
        return self._run_command(command, limit, "lmstudio-caplift")

    def _run_command(self, command: Sequence[str], limit: int, program: str) -> CliResult:
        started = time.monotonic()
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=limit,
                cwd=str(self.cli_path.parent),
                **_no_window_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            raise CliTimeoutError(
                f"{program} did not finish within {limit}s. "
                "Increase the timeout in Settings if this is expected."
            ) from exc
        except OSError as exc:
            raise CliError(f"Could not run {command[0]}: {exc}") from exc

        return CliResult(
            args=command,
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
            duration_seconds=time.monotonic() - started,
        )

    def run_checked(self, args: Sequence[str], timeout: Optional[int] = None) -> CliResult:
        """Run a subcommand and raise :class:`CliCommandError` on failure."""
        result = self.run(args, timeout=timeout)
        if not result.ok:
            raise CliCommandError(result.combined_output or "Command failed", result)
        return result

    # ---- shared option plumbing ---------------------------------------

    def _global_options(self) -> List[str]:
        options: List[str] = []
        if self.hub_models_dir:
            options += ["--hub-models-dir", self.hub_models_dir]
        return options

    # ---- commands ------------------------------------------------------

    def version(self) -> str:
        try:
            result = self.run(["--version"], timeout=30)
        except CliError as exc:
            raise exc
        return result.combined_output or "unknown"

    def list_registry(
        self,
        include_available: bool = True,
        use_huggingface: bool = False,
    ) -> RegistryView:
        """Run ``list --json`` and parse the registry.

        ``include_available`` adds ``--all`` so installed-but-unwrapped models
        are included. That path calls ``lms`` and therefore needs LM Studio to
        be reachable; the caller decides how to present that failure.
        """
        args: List[str] = ["list", "--json", *self._global_options()]
        if include_available:
            args.append("--all")
            if use_huggingface:
                args.append("--huggingface")
            if self.lms_path:
                args += ["--lms", self.lms_path]

        result = self.run(args)
        text = result.stdout.strip()

        if not result.ok:
            # Non-zero exit: keep the full CliResult for the log console.
            raise CliCommandError(result.combined_output or "list failed", result)

        if not text:
            # Exit 0 but nothing printed. The real CLI emits valid empty JSON
            # for an empty registry (verified against 0.2.0), so blank stdout
            # is a defect, not an empty registry. Plain CliError, NOT
            # CliCommandError: describe_exception routes CliCommandError
            # through describe_cli_error, which would discard this message
            # and report "exited with an error" for a zero-exit run.
            raise CliError(
                "lmstudio-caplift exited successfully but printed no output; "
                "expected registry JSON.")

        try:
            registry = parse_registry_json(text)
        except ParseError:
            # Fixed UI text, no interpolation. JSONDecodeError retains the
            # input in .doc, so echoing the exception risks leaking registry
            # contents.
            raise CliError(
                "lmstudio-caplift exited successfully but its output was not "
                "understandable registry JSON.")

        if include_available:
            try:
                entries = self.lms_listing()
            except CliError:
                # The primary listing succeeded. Keep it usable, with an
                # explicit warning that the quantized supplement is missing.
                return replace(
                    registry,
                    supplement_warning=(
                        "Quantized model listing unavailable. Check the lms path "
                        "in Settings and refresh to retry."
                    ),
                )
            return merge_quantized_models(registry, entries)
        return registry

    def lms_listing(self) -> List[dict]:
        """Run ``lms ls --json`` and return the raw model entries.

        Supplements the caplift listing: CLI 0.2.0 filters out model keys that
        carry an ``@quant`` suffix, so quantized downloads never appear there.
        This returns the raw entries verbatim; interpretation and merging of
        quantized keys belongs to the merge layer, not here.

        Honor the configured executable, or use Caplift's default discovery:
        LM Studio's bundled lms.exe followed by PATH.
        """
        bundled = Path.home() / ".lmstudio" / "bin" / "lms.exe"
        executable = self.lms_path or (str(bundled) if bundled.is_file() else "lms")
        command = [executable, "ls", "--json"]
        result = self._run_command(command, _sane_timeout(self.timeout_seconds), "lms")
        if not result.ok:
            raise CliCommandError(result.combined_output or "lms ls failed", result)

        text = result.stdout.strip()
        if not text:
            raise CliError(
                "lms exited successfully but printed no output; "
                "expected model listing JSON.")
        try:
            data = json.loads(text)
        except ValueError:
            # Fixed UI text, no interpolation: echoing the exception risks
            # leaking model paths.
            raise CliError(
                "lms exited successfully but its output was not "
                "understandable model listing JSON.") from None
        entries = _unwrap_lms_listing(data)
        if entries is None:
            raise CliError(
                "lms exited successfully but its output was not "
                "understandable model listing JSON.")
        return entries

    def list_tracked(self) -> RegistryView:
        """Run ``list --json`` without ``--all`` (no LM Studio required)."""
        return self.list_registry(include_available=False)

    def wrap(
        self,
        model_key: str,
        wrapper_model_id: Optional[str] = None,
        base_model_id: Optional[str] = None,
        hf_repo: Optional[str] = None,
        dry_run: bool = False,
        force: bool = False,
    ) -> CliResult:
        """Run ``wrap`` for one model."""
        args: List[str] = ["wrap", model_key, *self._global_options()]
        if wrapper_model_id:
            args += ["--wrapper-model-id", wrapper_model_id]
        if base_model_id:
            args += ["--base-model-id", base_model_id]
        if hf_repo:
            args += ["--hf-repo", hf_repo]
        if dry_run:
            args.append("--dry-run")
        if force:
            args.append("--force")
        return self.run(args)

    def preview_wrap(
        self,
        model_key: str,
        wrapper_model_id: Optional[str] = None,
        base_model_id: Optional[str] = None,
        hf_repo: Optional[str] = None,
    ) -> DryRunPreview:
        """Run ``wrap --dry-run`` and parse the generated files."""
        result = self.wrap(
            model_key=model_key,
            wrapper_model_id=wrapper_model_id,
            base_model_id=base_model_id,
            hf_repo=hf_repo,
            dry_run=True,
        )
        if not result.ok:
            raise CliCommandError(result.combined_output or "dry run failed", result)
        preview = parse_dry_run(result.stdout)
        if not preview.files:
            # Nothing parsed: surface the raw text rather than an empty dialog.
            preview = DryRunPreview(raw_text=result.stdout, header=preview.header)
        return preview


def _unwrap_lms_listing(data: Any) -> Optional[List[dict]]:
    """Pull the model-entry list out of ``lms ls --json`` output.

    The exact envelope shape is owned by ``lms``; observed output has either
    been a bare array or an object wrapping one (``{"models": [...]}``). Keep
    this tolerant and return ``None`` when nothing list-like is found, so the
    caller reports a fixed message instead of echoing live data.
    """
    if isinstance(data, list):
        return data if all(isinstance(entry, dict) for entry in data) else None
    if isinstance(data, dict):
        wrapped = data.get("models")
        if isinstance(wrapped, list) and all(isinstance(e, dict) for e in wrapped):
            return wrapped
    return None


def _sane_timeout(value: Optional[int]) -> int:
    """Clamp to the configured bounds.

    Thin alias over :func:`config.sane_timeout`: the bounds are defined once,
    in the config module, so the loader and the runner cannot drift apart.
    """
    return sane_timeout(value)
