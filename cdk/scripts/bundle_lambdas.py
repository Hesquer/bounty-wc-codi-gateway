#!/usr/bin/env python3
"""No-Docker bundler that builds cdk/lambda_build/ for AWS Lambda Python 3.12 (x86_64)."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

CDK_DIR = Path(__file__).resolve().parents[1]
LAMBDAS_DIR = CDK_DIR / "lambdas"
DEFAULT_BUILD_DIR = CDK_DIR / "lambda_build"

_LAMBDA_PREINSTALLED_PACKAGES = frozenset({"boto3", "botocore", "jmespath", "s3transfer", "urllib3"})
_REQUIRED_RUNTIME_PACKAGES = ("standardwebhooks",)
_EXPECTED_MODULES = (
    "standardwebhooks",
    "codi_core",
    "storage",
    "secrets_loader",
    "create_charge",
    "pey_webhook",
    "get_charge",
)


def _run_pip(args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "pip", *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _install_dependencies(build_dir: Path) -> None:
    """Install runtime Python dependencies targeting AWS Lambda Python 3.12 x86_64."""
    base_platform_flags = [
        "install",
        "--target",
        str(build_dir),
        "--platform",
        "manylinux2014_x86_64",
        "--python-version",
        "3.12",
        "--implementation",
        "cp",
        "--only-binary=:all:",
        "--upgrade",
    ]

    result = _run_pip([*base_platform_flags, *_REQUIRED_RUNTIME_PACKAGES])
    if result.returncode == 0:
        return

    # Fallback: install package without deps via binary wheel, then install any
    # non-preinstalled transitive deps allowing pure-Python sdists if needed.
    no_deps = _run_pip([*base_platform_flags, "--no-deps", *_REQUIRED_RUNTIME_PACKAGES])
    if no_deps.returncode != 0:
        raise RuntimeError(
            f"Failed to install {_REQUIRED_RUNTIME_PACKAGES} for Lambda Python 3.12 x86_64:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}\n"
            f"no-deps stderr: {no_deps.stderr}"
        )

    import importlib.metadata as md

    for pkg in _REQUIRED_RUNTIME_PACKAGES:
        try:
            reqs = md.requires(pkg) or []
        except md.PackageNotFoundError:
            reqs = []
        for req in reqs:
            # Skip optional extras (e.g. "; extra == 'asymmetric'")
            if "extra ==" in req or "extra==" in req:
                continue
            dep_name = req.split(";")[0].strip().split("[")[0].strip()
            base_name = dep_name.split("=")[0].split("<")[0].split(">")[0].split("!")[0].strip().lower()
            if not base_name or base_name in _LAMBDA_PREINSTALLED_PACKAGES:
                continue
            dep_res = _run_pip([*base_platform_flags, req.split(";")[0].strip()])
            if dep_res.returncode != 0:
                pure_res = _run_pip(
                    ["install", "--target", str(build_dir), "--no-deps", req.split(";")[0].strip()]
                )
                if pure_res.returncode != 0:
                    raise RuntimeError(
                        f"Failed to install transitive dependency {req!r}:\n{pure_res.stderr}"
                    )


def _copy_lambda_sources(lambdas_dir: Path, build_dir: Path) -> list[str]:
    """Copy all .py source files from cdk/lambdas/ into cdk/lambda_build/."""
    if not lambdas_dir.is_dir():
        raise FileNotFoundError(f"Lambda source directory does not exist: {lambdas_dir}")

    copied: list[str] = []
    for src in sorted(lambdas_dir.glob("*.py")):
        dst = build_dir / src.name
        shutil.copy2(src, dst)
        copied.append(src.name)

    if not copied:
        raise RuntimeError(f"No .py files found in {lambdas_dir}")
    return copied


def _strip_pycache(root: Path) -> None:
    """Remove __pycache__ directories so local Python bytecode never enters Lambda zip."""
    for cache_dir in list(root.rglob("__pycache__")):
        if cache_dir.is_dir():
            shutil.rmtree(cache_dir)


def verify_bundle(build_dir: Path, expected_files: list[str]) -> None:
    """Verify bundled dependencies and Lambda handler modules import cleanly from build_dir."""
    if not (build_dir / "standardwebhooks" / "__init__.py").is_file():
        raise RuntimeError(f"Missing bundled standardwebhooks package in {build_dir}")

    for filename in expected_files:
        if not (build_dir / filename).is_file():
            raise RuntimeError(f"Missing copied Lambda module {filename} in {build_dir}")

    verify_code = (
        "import pathlib, sys; "
        f"build_dir = pathlib.Path({str(build_dir.resolve())!r}); "
        "sys.path.insert(0, str(build_dir)); "
        "import standardwebhooks, codi_core, storage, secrets_loader, create_charge, pey_webhook, get_charge; "
        "assert pathlib.Path(standardwebhooks.__file__).resolve().is_relative_to(build_dir), standardwebhooks.__file__; "
        "assert pathlib.Path(create_charge.__file__).resolve().is_relative_to(build_dir), create_charge.__file__; "
        "assert callable(create_charge.handler) and callable(pey_webhook.handler) and callable(get_charge.handler); "
        "print('Verified imports from', build_dir)"
    )
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{build_dir}{os.pathsep}{existing_pp}" if existing_pp else str(build_dir)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", verify_code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Bundle import verification failed:\nstdout: {proc.stdout}\nstderr: {proc.stderr}"
        )


def build_bundle(build_dir: Path | None = None, *, verify: bool = True) -> Path:
    """Clean and rebuild cdk/lambda_build/ with runtime dependencies and Lambda modules."""
    target = (build_dir or DEFAULT_BUILD_DIR).resolve()
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)

    _install_dependencies(target)
    copied = _copy_lambda_sources(LAMBDAS_DIR, target)
    _strip_pycache(target)

    if verify:
        verify_bundle(target, copied)
        _strip_pycache(target)

    return target


def main() -> int:
    parser = argparse.ArgumentParser(description="Bundle AWS Lambda Python 3.12 code without Docker.")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_BUILD_DIR,
        help=f"Target build directory (default: {DEFAULT_BUILD_DIR})",
    )
    args = parser.parse_args()
    built = build_bundle(args.output)
    print(f"Lambda bundle ready at {built}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
