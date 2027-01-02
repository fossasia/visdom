---
sidebar_position: 1
title: Installation
description: How to install Visdom
---

# Installation

Python and web clients come bundled with the Python server.

## Requirements

- **Python** 3.12 or later
- **pip** (comes with Python)
- A modern web browser (Chrome, Firefox, Safari, Edge)

## Install from pip

```bash
python -m pip install visdom
```

The default install supports common plots, images, audio files and offline logging.
For additional features, install [optional dependencies](#optional-dependencies)
in the environment that runs your Python client.

## Install from source

```bash
pip install git+https://github.com/fossasia/visdom
```

For development, clone and install in editable mode:

```bash
git clone https://github.com/fossasia/visdom.git
cd visdom
pip install -e .
```

## Using a Virtual Environment

It is recommended to install Visdom inside a virtual environment to avoid dependency conflicts:

```bash
python -m venv visdom-env
source visdom-env/bin/activate   # Linux/macOS
# visdom-env\Scripts\activate    # Windows

pip install visdom
```

## Optional Dependencies

| Feature | Install command |
| --- | --- |
| Audio from tensors with SciPy | `python -m pip install "visdom[audio]"` |
| Network graphs with NetworkX | `python -m pip install "visdom[graph]"` |
| Embeddings with openTSNE | `python -m pip install "visdom[embeddings]"` |
| All three plotting extras | `python -m pip install "visdom[full]"` |
| IPython for notebooks | `python -m pip install "visdom[notebook]"` |

By default, calling a feature with a missing dependency raises an error with
the install command. Install the extras before starting an unattended run.

To enable installation for one Python client, start it in a foreground terminal.

```python
from visdom import Visdom

vis = Visdom(prompt_install=True)
```

If any of the three plotting packages are missing, Visdom asks once at startup.

- **Yes** (`y` or `yes`) allows pip to install a missing package when you first use its feature.
- **No** (`n` or `no`) asks before each install. Only `y` or `yes` approves that package.
- **Enter** or any other response leaves installation disabled.

The choice lasts for this client. Installed packages stay in the current Python
environment and pip may change dependency versions. CI, background jobs, worker
threads (including `AsyncVisdom`) and noninteractive sessions never prompt or run pip.

**Upgrading?** Run `python -m pip install --upgrade "visdom[full]"` to keep
the previous default dependencies. Use `visdom[full]` in requirements files
to include them in fresh environments. The `notebook` extra remains separate.

To save Plotly figures to image files from code (e.g. PNG/SVG) without using the browser download button, install `plotly` and `kaleido`:

```bash
pip install plotly kaleido
```

See [vis.plotlyplot](../api/basics.md#visplotlyplot) and [vis.save_plotly_figure](../api/basics.md#visplotlyplot) for details.

## Verifying the Installation

After installing, verify everything works:

```bash
# Check the installed version
python -c "import visdom; print(visdom.__version__)"

# Start the server
visdom
```

Then open `http://localhost:8097` in your browser. You should see the Visdom dashboard.

## Troubleshooting

### Port already in use

If port 8097 is occupied, start Visdom on a different port:

```bash
visdom -port 8098
```

### Permission errors

If you encounter permission errors during installation, use `--user`:

```bash
pip install --user visdom
```

### Module not found

If `visdom` command is not found after installation, ensure your Python scripts directory is on your `PATH`, or run directly:

```bash
python -m visdom.server
```
