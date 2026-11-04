# Third-party dependencies

Duplo v2.3.10 is installed into `bin/duplo` by `scripts/install_duplo.py`.
The generated executable is excluded from this source distribution and Git.
It identifies itself through `bin/duplo -h`.

- Source project: https://github.com/dlidstrom/Duplo
- Fixed release: https://github.com/dlidstrom/Duplo/releases/tag/v2.3.10
- Upstream license: https://github.com/dlidstrom/Duplo/blob/v2.3.10/COPYING
- Source archive SHA-256: b6d50cefb7ece4b7066c0a7d573c8aef1fd3f4cd03823fcbc24216107931b78c
- The installer builds locally to match the host C++ runtime libraries.
- For GCC 11 compatibility, it replaces three `std::format` diagnostic-log
  expressions with string concatenation and removes the `<format>` include.
  Clone detection and summary calculations are unchanged by these edits.
- Build dependencies: nlohmann/json v3.11.3 and bshoshany/thread-pool v5.0.0;
  their source checksums are pinned in the installer.
- Runtime libraries: glibc, libstdc++, libgcc, libm (inspect with `ldd bin/duplo`).
- The upstream project retains its own licensing terms; this package does not
  assign a new license to Duplo or any other third-party dependency.

Go analysis tools are installed by `scripts/setup.sh`:

- https://github.com/uudashr/gocognit, version `v1.2.1`.
- https://github.com/mibk/dupl, version `v1.1.0`.

The modified C++ cognitive-complexity analyzer is pinned to commit
`e98d5711a3a478f96dd11638dc8b2583df84bd31` of
https://github.com/fkie-cad/cognitive-complexity-mod.

Python dependency versions are pinned in `requirements.txt`. The target
repositories and Claude Code CLI are external dependencies and are not bundled.
