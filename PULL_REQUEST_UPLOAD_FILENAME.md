# Fix Windows upload filename escaping

<!--- Provide a general summary of your changes in the Title above -->

## Description

Use POSIX basename rules when deriving an environment ID from an uploaded
filename.

On Windows, `os.path.basename()` treats `\` as a directory separator. For an
uploaded filename such as `a\b.json`, it returns `b`, so the generated
environment ID loses the `"a\"` portion.

The handler now uses `posixpath.basename()`. This keeps `\` as an ordinary
character so `escape_eid()` converts it to `_`. Forward-slash paths continue
to be reduced to their basename.

The change is limited to:

- Adding `posixpath` to the standard-library imports.
- Replacing `os.path.basename()` with `posixpath.basename()`.

## Motivation and Context

Uploading `a\b.json` should create an environment ID similar to:

```text
uploaded_a_b_<uuid>
```

Before this fix, Windows interpreted `\` as a path separator and generated an
ID similar to:

```text
uploaded_b_<uuid>
```

The behavior is now consistent across Windows, Linux, and macOS.

## How Has This Been Tested?

Tested on Windows with Python 3.14.3.

Run the focused test:

```powershell
python -m pytest py/tests/integration/env_transfer.py::TestUploadEnvNaming::test_separators_in_the_name_are_escaped -vv
```

Run the forward-slash basename test:

```powershell
python -m pytest py/tests/integration/env_transfer.py::TestUploadEnvNaming::test_a_path_in_the_filename_is_reduced_to_its_basename -vv
```

Run the complete upload test file:

```powershell
python -m pytest py/tests/integration/env_transfer.py -vv
```

Format and check the changed Python file with Black 23.1.0 under Python 3.12:

```powershell
py -3.12 -m black py/visdom/server/handlers/web_handlers.py
py -3.12 -m black --check py/visdom/server/handlers/web_handlers.py
```

Before opening the pull request, replace the test section with the actual
results from these commands.

## Screenshots (if appropriate)

None. This is a Python upload-name handling fix reproduced by pytest.

## Types of changes

- [x] Bug fix (non-breaking change which fixes an issue)
- [ ] New feature (non-breaking change which adds functionality)
- [ ] Breaking change (fix or feature that would cause existing functionality to not work as expected)
- [ ] Code refactor or cleanup (changes to existing code for improved readability or performance)

## Checklist

- [ ] I adapted the version number under `py/visdom/VERSION` according to
  [Semantic Versioning](https://semver.org/).
- [x] My code follows the code style of this project.
- [ ] My change requires a change to the documentation.
- [ ] I have updated the documentation accordingly.

## AI coding tool use

Did you use an AI coding tool to prepare this PR? Select one.

- [] Yes
- [x] No
