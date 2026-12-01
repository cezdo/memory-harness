"""Run the source tests in a temporary instance. --ci also checks the CLI and dsh."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest


def suite(root):
    sys.path.insert(0, str(root))
    from mh.deploy.install import test_modules

    tests = unittest.defaultTestLoader.loadTestsFromNames(test_modules(root))
    if not tests.countTestCases():
        raise SystemExit("No tests discovered")
    result = unittest.TextTestRunner(verbosity=2).run(tests)
    return 0 if result.wasSuccessful() else 1


def check_package(root, work, env):
    source = work / "source"
    shutil.copytree(root, source, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.egg-info", "dist", "build", "target"))
    dist = work / "dist"
    dist.mkdir()
    env = env.copy()
    env.pop("PYTHONPATH")
    subprocess.run([sys.executable, "-c",
                    "import sys; from setuptools.build_meta import build_sdist; build_sdist(sys.argv[1])",
                    dist], cwd=source, env=env, check=True)
    archive, = dist.glob("*.tar.gz")
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-index", "--no-cache-dir", "--no-deps",
                    "--no-build-isolation", "-w", dist, archive], cwd=work, env=env, check=True)
    venv = work / "installed"
    subprocess.run([sys.executable, "-m", "venv", venv], cwd=work, env=env, check=True)
    wheel, = dist.glob("*.whl")
    python = venv / "bin/python"
    subprocess.run([python, "-m", "pip", "install", "--no-index", "--no-deps", wheel], cwd=work, env=env, check=True)
    subprocess.run([python, "-c", "import mh, sys; from pathlib import Path; "
                    "assert Path(mh.__file__).is_relative_to(sys.prefix), mh.__file__"],
                   cwd=work, env=env, check=True)
    cli = venv / "bin/mh"
    subprocess.run([cli, "--help"], cwd=work, env=env, check=True, stdout=subprocess.DEVNULL)
    report = subprocess.check_output([cli, "check", "--brief"], cwd=work, env=env, text=True)
    if report.count("检查了 ") != 1:
        raise SystemExit(f"Expected one installed CLI invocation:\n{report}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--ci", action="store_true")
    parser.add_argument("--package", action="store_true")
    parser.add_argument("--relay", action="store_true")
    parser.add_argument("--run-suite", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.run_suite:
        return suite(root)
    if os.environ.get("MH_CI_TAG"):
        version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
        if os.environ["MH_CI_TAG"] != f"v{version}":
            raise SystemExit(f"Tag does not match package version {version}")
    with tempfile.TemporaryDirectory(prefix="mh-tests-") as tmp:
        work = Path(tmp).resolve()
        home = work / "home"
        (home / ".cache").mkdir(parents=True)
        data = home / "data"
        data.mkdir()
        env = dict(PATH=os.environ["PATH"], HOME=str(home), MH_HOME=str(data), MH_DB=str(data / "engram.db"),
                   MH_INSTANCE=str(home / "instance.toml"), PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1",
                   LANG=os.environ.get("LANG") or "C.UTF-8", PIP_DISABLE_PIP_VERSION_CHECK="1")
        if args.ci:
            tools = ["node", "git", "zstd", "bwrap" if sys.platform == "linux" else "sandbox-exec"]
            for tool in tools:
                if not shutil.which(tool, path=env["PATH"]):
                    raise SystemExit(f"Missing CI dependency: {tool}")
        subprocess.run([sys.executable, "-I", __file__, "--run-suite", "--root", root],
                       cwd=root, env=env, check=True)
        if args.ci:
            subprocess.run(["node", "mh/synapse/hosts/dsh/test.mjs"], cwd=root, env=env, check=True)
            subprocess.run([sys.executable, "-m", "mh", "check"], cwd=root, env=env, check=True)
            subprocess.run([sys.executable, "-c", "from mh.rhythm.show import page; assert '此刻的我' in page()"],
                           cwd=root, env=env, check=True)
        if args.relay:
            # Resolve rustup's active compiler before switching Cargo to the empty home.
            sysroot = subprocess.check_output(["rustc", "--print", "sysroot"], text=True).strip()
            env["PATH"] = os.pathsep.join([str(Path(sysroot) / "bin"), env["PATH"]])
            target = work / "target"
            subprocess.run(["cargo", "build", "--release", "--locked", "--offline", "--target-dir", target],
                           cwd=root / "mh/synapse/hosts/relay", env=env, check=True)
            output = subprocess.check_output([target / "release/mh-relay", "--", "printf", "fallback"],
                                             cwd=work, env=env)
            if output != b"fallback":
                raise SystemExit("Relay fallback failed")
        if args.package:
            check_package(root, work, env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
