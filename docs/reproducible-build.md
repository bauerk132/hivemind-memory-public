# Reproducible private wheel build

Build from a full Git commit ID, using a clean virtual environment and Python 3.11 or newer. Install the pinned build inputs from this checkout, then run the builder from that checkout:

```powershell
python -m venv .venv-build
.venv-build\Scripts\python -m pip install -r tools/build-requirements.txt
.venv-build\Scripts\python tools/build_release.py --commit <40-character-commit> --output-dir ../v03-evidence/release
```

On Unix, use `.venv-build/bin/python` in place of `.venv-build\Scripts\python`. The output directory must not exist or must be empty. The source comes from `git archive` of the specified commit, not the working tree: commit all intended source changes first. Archive bytes come from Git rather than checkout line-ending conversion. Git archive attributes such as `export-ignore` and `export-subst` still apply.

The builder checks the installed versions of the pinned backend and its direct and transitive build dependencies. It extracts the same archive into two different temporary source directories and builds each with the commit timestamp as `SOURCE_DATE_EPOCH` (clamped to the ZIP epoch), fixed hash seed and UTC. It requires exactly one wheel from each build and matching filenames and bytes before changing either wheel. It then sets only each ZIP central-directory creator-system field to Unix (3), checks that the canonicalized wheels also match, and publishes one. Payloads, ordering, timestamps, permissions and RECORD are unchanged. No isolated build environment or dependency resolution occurs during the build. The manifest records the commit, wheel filename and SHA-256, timestamp, Python/platform and installed build dependency versions. Verify the wheel's SHA-256 against `manifest.json` before use. The manifest is provenance metadata, not a signature or a guarantee that the source or installed dependencies are trustworthy. Obtain the commit and pinned dependencies from trusted sources. The two-build check establishes reproducibility within this build environment; it does not by itself establish cross-platform or independent-machine reproducibility. Creator-system normalization removes one known OS-specific ZIP metadata difference, but differences in Python, compression libraries, or other inputs can still change wheel bytes.

Verify a release with the installed-wheel checker (replace the example wheel filename with the emitted filename):

```powershell
.venv-build\Scripts\python tools/check_release.py --wheel ../v03-evidence/release/hivemind_memory-0.3.0-py3-none-any.whl --manifest ../v03-evidence/release/manifest.json --commit <40-character-commit>
.venv-build\Scripts\python -m unittest discover -s tools -p test_build_release.py
```

The checker creates an isolated environment and installs the wheel and test dependencies; use `--wheelhouse <directory>` for an offline dependency source. The builder regression checks reject mismatched wheels and a nonempty output directory, and verify that an untracked Python file inside the package does not change the wheel. These checks require Git and the pinned build dependencies.
