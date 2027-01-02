#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import hashlib
import logging
import os
import stat
import tempfile

import requests
import visdom
from urllib import request
from urllib.error import HTTPError, URLError
from visdom.utils.shared_utils import get_visdom_path


_DOWNLOAD_TIMEOUT_SECONDS = 30


def _new_asset_mode():
    current_umask = os.umask(0)
    try:
        return 0o666 & ~current_umask
    finally:
        os.umask(current_umask)


def _write_asset_atomically(filename, url, data):
    if not data:
        raise RuntimeError(
            "Received an empty response from {}; leaving any existing asset at "
            "{} unchanged.".format(url, filename)
        )

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=os.path.dirname(filename),
            prefix=".{}.".format(os.path.basename(filename)),
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = temporary_file.name
            temporary_file.write(data)
        try:
            mode = stat.S_IMODE(os.stat(filename).st_mode)
        except FileNotFoundError:
            mode = _new_asset_mode()
        os.chmod(temporary_path, mode)
        os.replace(temporary_path, filename)
        temporary_path = None
    except OSError as exc:
        raise RuntimeError(
            "Could not safely install downloaded asset from {} at {}: {}".format(
                url, filename, exc
            )
        ) from exc
    finally:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass


def download_scripts(proxies=None, install_dir=None):
    """
    Function to download all of the javascript, css, and font dependencies,
    and put them in the correct locations to run the server
    """
    print("Checking for scripts.")

    if install_dir is None:
        install_dir = get_visdom_path()

    b = "https://unpkg.com/"
    ext_files = {
        "https://cdn.plot.ly/plotly-3.7.0.min.js": "plotly-plotly.min.js",
        "%ssjcl@1.0.7/sjcl.js" % b: "sjcl.js",
        "%slayout-bin-packer@1.4.0/dist/layout-bin-packer.js.map"
        % b: "layout-bin-packer.js.map",
        "https://d3js.org/d3.v3.min.js": "d3.v3.min.js",
        "https://d3js.org/d3-selection-multi.v1.js": "d3-selection-multi.v1.js",
        "%ssave-svg-as-png@1.4.17/lib/saveSvgAsPng.js" % b: "saveSvgAsPng.js",
        "%sreact-resizable@3.1.3/css/styles.css" % b: "react-resizable-styles.css",
        "%sreact-grid-layout@2.2.3/css/styles.css" % b: "react-grid-layout-styles.css",
        "%slayout-bin-packer@1.4.0/dist/layout-bin-packer.js"
        % b: "layout_bin_packer.js",
    }

    dir_list = [
        "%s" % install_dir,
        "%s/static" % install_dir,
        "%s/static/js" % install_dir,
        "%s/static/css" % install_dir,
        "%s/static/fonts" % install_dir,
    ]
    for directory in dir_list:
        if not os.path.exists(directory):
            os.makedirs(directory)

    handler = (
        request.ProxyHandler(proxies) if proxies is not None else request.BaseHandler()
    )
    opener = request.build_opener(handler)
    request.install_opener(opener)

    built_path = os.path.join(install_dir, "static/version.built")
    assets_hash = hashlib.sha256(
        repr(sorted(ext_files.items())).encode("utf-8")
    ).hexdigest()
    build_marker = "{0}:{1}".format(visdom.__version__, assets_hash)
    is_built = visdom.__version__ == "no_version_file"
    if os.path.exists(built_path):
        with open(built_path, "r") as build_file:
            build_version = build_file.read().strip()
        if build_version == build_marker:
            is_built = True

    if not is_built:
        print("Downloading scripts, this may take a little while")

    all_downloads_succeeded = True

    for key, val in ext_files.items():
        if val.endswith(".js") or val.endswith(".js.map"):
            sub_dir = "js"
        elif val.endswith(".css"):
            sub_dir = "css"
        else:
            sub_dir = "fonts"

        filename = "%s/static/%s/%s" % (install_dir, sub_dir, val)
        if (
            not os.path.exists(filename)
            or os.path.getsize(filename) == 0
            or not is_built
        ):
            try:
                req = request.Request(key, headers={"User-Agent": "Chrome/30.0.0.0"})
                try:
                    with opener.open(
                        req, timeout=_DOWNLOAD_TIMEOUT_SECONDS
                    ) as response:
                        status = response.getcode()
                        if status != 200:
                            raise RuntimeError(
                                "Unexpected HTTP status {} while downloading {}; "
                                "expected HTTP 200 for full-resource asset downloads.".format(
                                    status, key
                                )
                            )
                        data = response.read()
                except HTTPError as exc:
                    raise RuntimeError(
                        "HTTP {} while downloading {}; check the CDN URL, network "
                        "access, and proxy settings.".format(exc.code, key)
                    ) from exc
                except URLError as exc:
                    if isinstance(exc.reason, TimeoutError):
                        raise RuntimeError(
                            "Download timed out after {} seconds for {}; check network "
                            "connectivity or proxy settings and retry.".format(
                                _DOWNLOAD_TIMEOUT_SECONDS, key
                            )
                        ) from exc
                    raise RuntimeError(
                        "Unable to download {}: {}. Check network connectivity or "
                        "proxy settings and retry.".format(key, exc.reason)
                    ) from exc
                except TimeoutError as exc:
                    raise RuntimeError(
                        "Download timed out after {} seconds for {}; check network "
                        "connectivity or proxy settings and retry.".format(
                            _DOWNLOAD_TIMEOUT_SECONDS, key
                        )
                    ) from exc
                _write_asset_atomically(filename, key, data)
            except RuntimeError as exc:
                if os.path.exists(filename) and os.path.getsize(filename) > 0:
                    logging.warning(
                        "Failed to download %s (%s); retaining existing cached "
                        "file at %s.",
                        key,
                        exc,
                        filename,
                    )
                    all_downloads_succeeded = False
                    continue
                raise

    mathjax_version = "3.2.2"
    cdnjs_url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/%s/" % mathjax_version
    mathjax_dir = os.path.join(*cdnjs_url.split("/")[-3:])
    mathjax_path = ["es5/tex-mml-svg.js"]
    mathjax_dir_path = "%s/static/%s/%s" % (install_dir, "js", mathjax_dir)

    for path in mathjax_path:
        filename = path.split("/")[-1].split("?")[0]
        extracted_directory = os.path.join(mathjax_dir_path, *path.split("/")[:-1])
        if not os.path.exists(extracted_directory):
            os.makedirs(extracted_directory)
        target = os.path.join(extracted_directory, filename)
        url = cdnjs_url + path
        if not os.path.exists(target) or os.path.getsize(target) == 0:
            try:
                try:
                    with requests.get(
                        url, timeout=_DOWNLOAD_TIMEOUT_SECONDS
                    ) as js_file:
                        js_file.raise_for_status()
                        if js_file.status_code != 200:
                            raise RuntimeError(
                                "Unexpected HTTP status {} while downloading {}; "
                                "expected HTTP 200 for full-resource asset downloads.".format(
                                    js_file.status_code, url
                                )
                            )
                        data = js_file.content
                except requests.exceptions.Timeout as exc:
                    raise RuntimeError(
                        "Download timed out after {} seconds for {}; check network "
                        "connectivity or proxy settings and retry.".format(
                            _DOWNLOAD_TIMEOUT_SECONDS, url
                        )
                    ) from exc
                except requests.exceptions.HTTPError as exc:
                    status = getattr(exc.response, "status_code", None)
                    detail = (
                        "HTTP {}".format(status) if status is not None else str(exc)
                    )
                    raise RuntimeError(
                        "{} while downloading {}; check the CDN URL, network access, "
                        "and proxy settings.".format(detail, url)
                    ) from exc
                except requests.exceptions.RequestException as exc:
                    raise RuntimeError(
                        "Unable to download {}: {}. Check network connectivity or "
                        "proxy settings and retry.".format(url, exc)
                    ) from exc
                _write_asset_atomically(target, url, data)
            except RuntimeError as exc:
                if os.path.exists(target) and os.path.getsize(target) > 0:
                    logging.warning(
                        "Failed to download %s (%s); retaining existing cached "
                        "file at %s.",
                        url,
                        exc,
                        target,
                    )
                    all_downloads_succeeded = False
                    continue
                raise

    if not is_built and all_downloads_succeeded:
        with open(built_path, "w+") as build_file:
            build_file.write(build_marker)
