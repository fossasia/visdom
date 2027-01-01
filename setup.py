#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import os
from importlib import metadata
from io import open
from setuptools import setup, find_packages

try:
    import torch
    from packaging.version import parse

    if parse(torch.__version__) < parse("2.0.0"):
        print(
            "[visdom] WARNING: PyTorch >= 2.0.0 is recommended for full "
            "visdom support. Detected version: " + torch.__version__
        )
except Exception:
    pass  # User doesn't have torch


def get_dist(pkgname):
    try:
        return metadata.distribution(pkgname)
    except metadata.PackageNotFoundError:
        return None


here = os.path.abspath(os.path.dirname(__file__))

with open(os.path.join(here, "py/visdom/VERSION")) as version_file:
    version = version_file.read().strip()

readme = open("README.md", "rt", encoding="utf8").read()

requirements = [
    "numpy>=1.8",
    "requests",
    "tornado",
    "jsonpatch",
    "websocket-client",
]
pillow_req = "pillow-simd" if get_dist("pillow-simd") is not None else "pillow"
requirements.append(pillow_req)
plot_extras = {
    "audio": ["scipy"],
    "embeddings": ["openTSNE"],
    "graph": ["networkx"],
}

setup(
    # Metadata
    name="visdom",
    version=version,
    author="FOSSASIA",
    author_email="office@fossasia.org",
    url="https://visdom.dev",
    project_urls={
        "Homepage": "https://visdom.dev",
        "Source": "https://github.com/fossasia/visdom",
        "Issues": "https://github.com/fossasia/visdom/issues",
        "Releases": "https://github.com/fossasia/visdom/releases",
    },
    description="A tool for visualizing live, rich data for Torch and Numpy",
    long_description_content_type="text/markdown",
    long_description=readme,
    license="Apache-2.0",
    python_requires=">=3.12",
    # Package info
    packages=find_packages(where="py", exclude=["tests", "tests.*"]),
    package_dir={"": "py"},
    package_data={
        "visdom": ["static/*.*", "static/**/*", "py.typed", "*.pyi", "VERSION"]
    },
    include_package_data=True,
    zip_safe=False,
    install_requires=requirements,
    # Nothing in visdom imports IPython: the %visdom magic is registered
    # against the shell IPython hands it. This extra is for installing a
    # notebook alongside visdom in one command.
    extras_require={
        **plot_extras,
        "full": [dep for deps in plot_extras.values() for dep in deps],
        "notebook": ["ipython"],
    },
    entry_points={
        "console_scripts": ["visdom=visdom.server.run_server:download_scripts_and_run"]
    },
)
