#!/usr/bin/env python3
"""Build fixed Duplo sources against the host's C++ runtime libraries."""
import argparse
import hashlib
import platform
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
VERSION = "2.3.10"
SOURCES = (
    ("dlidstrom/Duplo", "v2.3.10", "b6d50cefb7ece4b7066c0a7d573c8aef1fd3f4cd03823fcbc24216107931b78c", "Duplo-2.3.10"),
    ("nlohmann/json", "v3.11.3", "0d8ef5af7f9794e3263480193c491549b2ba6cc74bb018906202ada498a79406", "json-3.11.3"),
    ("bshoshany/thread-pool", "v5.0.0", "617a8fbc2c360577f498998f336777c73d581810831d4ce9c920f11ec680b07b", "thread-pool-5.0.0"),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "bin/duplo")
    args = parser.parse_args()
    if platform.system() != "Linux" or platform.machine() not in ("x86_64", "AMD64"):
        parser.error("this package has been verified on Linux x86-64 only")
    for tool in ("c++",):
        if not shutil.which(tool):
            parser.error(f"install {tool} before building Duplo")
    cache = ROOT / ".cache/duplo-downloads"
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="duplo-build-", dir=cache) as temporary:
        work = Path(temporary)
        for repo, tag, digest, directory in SOURCES:
            archive = cache / f"{repo.split('/')[-1].lower()}-{tag}.tar.gz"
            if not archive.is_file():
                url = f"https://codeload.github.com/{repo}/tar.gz/refs/tags/{tag}"
                with urllib.request.urlopen(url, timeout=120) as response:
                    data = response.read()
                if hashlib.sha256(data).hexdigest() != digest:
                    raise SystemExit(f"source checksum mismatch for {repo}; stopped")
                archive.write_bytes(data)
            if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
                raise SystemExit(f"cached source checksum mismatch: {archive}")
            with tarfile.open(archive) as tar:
                tar.extractall(work, filter="data")
            if not (work / directory).is_dir():
                raise SystemExit(f"unexpected source layout for {repo}")
        # GCC 11's standard library lacks <format>. These three substitutions
        # preserve diagnostic text only; detection and summary logic are unchanged.
        diagnostic_source = work / "Duplo-2.3.10/src/Duplo.cpp"
        text = diagnostic_source.read_text()
        replacements = {
            "#include <format>\n": "",
            'std::format("{} done.\\n\\n", lines.size())': '(std::to_string(lines.size()) + " done.\\n\\n")',
            'std::format("{} found: {} block(s)\\n", l_it->GetFilename(), context.dup_blocks.size())': '(std::string(l_it->GetFilename()) + " found: " + std::to_string(context.dup_blocks.size()) + " block(s)\\n")',
            'std::format("{} nothing found.\\n", l_it->GetFilename())': '(std::string(l_it->GetFilename()) + " nothing found.\\n")',
        }
        for old, new in replacements.items():
            if text.count(old) != 1:
                raise SystemExit("unexpected Duplo diagnostic source; compatibility edit stopped")
            text = text.replace(old, new)
        diagnostic_source.write_text(text)
        build = work / "build"
        build.mkdir()
        sources = sorted((work / "Duplo-2.3.10/src").glob("*.cpp"))
        if not sources:
            raise SystemExit("Duplo C++ sources are missing")
        # Both upstream dependencies are header-only. Compile directly to
        # avoid CMake-version-specific FetchContent network/package behavior.
        subprocess.run([
            "c++", "-std=c++20", "-O2", "-DNDEBUG", "-pthread",
            '-DDUPLO_VERSION="v2.3.10"',
            "-I", str(work / "Duplo-2.3.10/src/include"),
            "-I", str(work / "json-3.11.3/include"),
            "-I", str(work / "thread-pool-5.0.0/include"),
            *(str(source) for source in sources), "-o", str(build / "duplo"),
        ], check=True)
        binary = build / "duplo"
        result = subprocess.run([str(binary), "-h"], capture_output=True)
        if f"Duplo v{VERSION}".encode() not in result.stdout + result.stderr:
            raise SystemExit("built Duplo executable did not report the expected version")
        target = args.output.expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(target.name + ".download")
        shutil.copyfile(binary, staging)
        staging.chmod(0o755)
        staging.replace(target)
    print(f"Installed Duplo {VERSION} from checksum-verified sources")


if __name__ == "__main__":
    main()
