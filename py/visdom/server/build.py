#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import errno
import hashlib
import logging
import os
import stat
import tempfile
import time
import requests
import visdom
from urllib import request
from urllib.error import HTTPError, URLError
from urllib3.exceptions import HTTPError as Urllib3HTTPError
from urllib3.exceptions import ReadTimeoutError
from visdom.utils.shared_utils import get_visdom_path


_DOWNLOAD_TIMEOUT_SECONDS = 30
_DOWNLOAD_TOTAL_TIMEOUT_SECONDS = 300
_MAX_ASSET_BYTES = 50 * 1024 * 1024
_DOWNLOAD_CHUNK_SIZE = 64 * 1024
_MATHJAX_CHUNK_SIZE = 1024


def _download_deadline_error(url):
    return RuntimeError(
        "Downloading {} exceeded the {} second total deadline.".format(
            url, _DOWNLOAD_TOTAL_TIMEOUT_SECONDS
        )
    )


def _read_response_chunks(chunks, url, deadline):
    data = bytearray()
    chunks = iter(chunks)
    while True:
        if time.monotonic() >= deadline:
            raise _download_deadline_error(url)
        try:
            chunk = next(chunks)
        except StopIteration:
            break
        if time.monotonic() >= deadline:
            raise _download_deadline_error(url)
        if not chunk:
            continue
        if len(data) + len(chunk) > _MAX_ASSET_BYTES:
            raise RuntimeError(
                "Downloaded asset from {} exceeds the maximum size of {} bytes.".format(
                    url, _MAX_ASSET_BYTES
                )
            )
        data.extend(chunk)
    if time.monotonic() >= deadline:
        raise _download_deadline_error(url)
    return bytes(data)


def _urllib_response_chunks(response):
    headers = getattr(response, "headers", None) or {}
    transfer_encoding = headers.get("Transfer-Encoding", "")
    content_length = None
    if "chunked" not in str(transfer_encoding).lower():
        try:
            declared_length = int(headers.get("Content-Length"))
        except (TypeError, ValueError):
            pass
        else:
            if declared_length >= 0:
                content_length = declared_length

    read_chunk = getattr(response, "read1", None)
    if read_chunk is None:
        read_chunk = response.read

    total_bytes = 0
    while True:
        chunk = read_chunk(_DOWNLOAD_CHUNK_SIZE)
        if not chunk:
            break
        total_bytes += len(chunk)
        yield chunk
    if content_length is not None and total_bytes < content_length:
        raise RuntimeError(
            "Incomplete HTTP response: Content-Length declared {} bytes but only "
            "{} bytes were received.".format(content_length, total_bytes)
        )


def _new_asset_mode():
    current_umask = os.umask(0)
    try:
        return 0o666 & ~current_umask
    finally:
        os.umask(current_umask)


def _requests_response_socket(response):
    raw_response = getattr(response, "raw", None)
    connection = getattr(raw_response, "_connection", None)
    response_socket = getattr(connection, "sock", None)
    if response_socket is None:
        response_file = getattr(raw_response, "_fp", None)
        buffered_file = getattr(response_file, "fp", None)
        raw_file = getattr(buffered_file, "raw", None)
        response_socket = getattr(raw_file, "_sock", None)
    return response_socket


def _response_stream_is_closed(raw_response, response_socket):
    if getattr(raw_response, "closed", False):
        return True
    if response_socket is None:
        return False
    if getattr(response_socket, "_closed", False):
        return True

    fileno = getattr(response_socket, "fileno", None)
    if not callable(fileno):
        return False
    try:
        return fileno() == -1
    except OSError as exc:
        return exc.errno == errno.EBADF or getattr(exc, "winerror", None) == 10038


def _set_response_read_timeout(response_socket, deadline, url, raw_response=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _download_deadline_error(url)
    if _response_stream_is_closed(raw_response, response_socket):
        return None
    if response_socket is None:
        raise RuntimeError(
            "Cannot enforce the MathJax download deadline because the response "
            "socket is unavailable."
        )
    try:
        read_timeout = min(_DOWNLOAD_TIMEOUT_SECONDS, remaining)
        response_socket.settimeout(read_timeout)
    except OSError as exc:
        raise RuntimeError(
            "Unable to apply a bounded read timeout while downloading {}: {}".format(
                url, exc
            )
        ) from exc
    return read_timeout


def _raise_if_mathjax_body_is_short(response, url):
    headers = getattr(response, "headers", None) or {}
    if "chunked" in str(headers.get("Transfer-Encoding", "")).lower():
        return
    try:
        declared_length = int(headers.get("Content-Length"))
    except (TypeError, ValueError):
        return
    if declared_length < 0:
        return

    tell = getattr(getattr(response, "raw", None), "tell", None)
    if not callable(tell):
        return
    try:
        received_length = int(tell())
    except (OSError, TypeError, ValueError):
        return
    if received_length >= 0 and received_length < declared_length:
        raise RuntimeError(
            "Incomplete MathJax response: Content-Length declared {} bytes but "
            "the raw stream reports {} bytes received from {}.".format(
                declared_length, received_length, url
            )
        )


def _mathjax_response_chunks(response, url, deadline):
    raw_response = response.raw
    response_socket = _requests_response_socket(response)
    read_chunk = getattr(raw_response, "read1", None)
    if read_chunk is not None:
        while True:
            read_timeout = _set_response_read_timeout(
                response_socket, deadline, url, raw_response
            )
            try:
                chunk = read_chunk(
                    _MATHJAX_CHUNK_SIZE,
                    decode_content=True,
                )
            except ReadTimeoutError as exc:
                if time.monotonic() >= deadline or (
                    read_timeout is not None
                    and read_timeout < _DOWNLOAD_TIMEOUT_SECONDS
                ):
                    raise _download_deadline_error(url) from exc
                raise RuntimeError(
                    "MathJax download read timed out after {} seconds for {}.".format(
                        _DOWNLOAD_TIMEOUT_SECONDS, url
                    )
                ) from exc
            except requests.exceptions.Timeout as exc:
                if read_timeout < _DOWNLOAD_TIMEOUT_SECONDS:
                    raise _download_deadline_error(url) from exc
                raise RuntimeError(
                    "MathJax download read timed out after {} seconds for {}.".format(
                        _DOWNLOAD_TIMEOUT_SECONDS, url
                    )
                ) from exc
            except TimeoutError as exc:
                if time.monotonic() >= deadline or (
                    read_timeout is not None
                    and read_timeout < _DOWNLOAD_TIMEOUT_SECONDS
                ):
                    raise _download_deadline_error(url) from exc
                raise RuntimeError(
                    "MathJax download read timed out after {} seconds for {}.".format(
                        _DOWNLOAD_TIMEOUT_SECONDS, url
                    )
                ) from exc
            except requests.exceptions.RequestException as exc:
                if time.monotonic() >= deadline:
                    raise _download_deadline_error(url) from exc
                raise
            except Urllib3HTTPError as exc:
                raise RuntimeError(
                    "Unable to read MathJax asset from {}: {}".format(url, exc)
                ) from exc
            if not chunk:
                _raise_if_mathjax_body_is_short(response, url)
                return
            yield chunk
        return

    chunks = iter(response.iter_content(chunk_size=_MATHJAX_CHUNK_SIZE))
    while True:
        read_timeout = _set_response_read_timeout(
            response_socket, deadline, url, raw_response
        )
        try:
            chunk = next(chunks)
        except StopIteration:
            _raise_if_mathjax_body_is_short(response, url)
            return
        except requests.exceptions.Timeout as exc:
            if time.monotonic() >= deadline or (
                read_timeout is not None and read_timeout < _DOWNLOAD_TIMEOUT_SECONDS
            ):
                raise _download_deadline_error(url) from exc
            raise RuntimeError(
                "MathJax download read timed out after {} seconds for {}.".format(
                    _DOWNLOAD_TIMEOUT_SECONDS, url
                )
            ) from exc
        except requests.exceptions.RequestException as exc:
            if time.monotonic() >= deadline:
                raise _download_deadline_error(url) from exc
            raise
        if not chunk:
            continue
        yield chunk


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

    # location in which to download stuff:
    if install_dir is None:
        install_dir = get_visdom_path()

    # all files that need to be downloaded:
    b = "https://unpkg.com/"
    ext_files = {
        # - js
        # here is another url in case the cdn breaks down again.
        # https://raw.githubusercontent.com/plotly/plotly.js/master/dist/plotly.min.js
        ## [shouldsee/visdom/package_version]:latest.min.js not pointing to latest.
        ## see https://github.com/plotly/plotly.py/issues/3651
        "https://cdn.plot.ly/plotly-3.7.0.min.js": "plotly-plotly.min.js",
        # Stanford Javascript Crypto Library for Password Hashing
        "%ssjcl@1.0.7/sjcl.js" % b: "sjcl.js",
        "%slayout-bin-packer@1.4.0/dist/layout-bin-packer.js.map"
        % b: "layout-bin-packer.js.map",
        # d3 Libraries for plotting d3 graphs!
        "https://d3js.org/d3.v3.min.js": "d3.v3.min.js",
        "https://d3js.org/d3-selection-multi.v1.js": "d3-selection-multi.v1.js",
        # Library to download the svg to png
        "%ssave-svg-as-png@1.4.17/lib/saveSvgAsPng.js" % b: "saveSvgAsPng.js",
        # - css
        "%sreact-resizable@3.1.3/css/styles.css" % b: "react-resizable-styles.css",
        "%sreact-grid-layout@2.2.3/css/styles.css" % b: "react-grid-layout-styles.css",
        # .js extension routes this to js/, not css/
        "%slayout-bin-packer@1.4.0/dist/layout-bin-packer.js"
        % b: "layout_bin_packer.js",
    }

    # make sure all relevant folders exist:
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

    # set up proxy handler:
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

    # download files one-by-one:
    for key, val in ext_files.items():
        # set subdirectory:
        if val.endswith(".js") or val.endswith(".js.map"):
            sub_dir = "js"
        elif val.endswith(".css"):
            sub_dir = "css"
        else:
            sub_dir = "fonts"

        # download file:
        filename = "%s/static/%s/%s" % (install_dir, sub_dir, val)
        if (
            not os.path.exists(filename)
            or os.path.getsize(filename) == 0
            or not is_built
        ):
            try:
                req = request.Request(key, headers={"User-Agent": "Chrome/30.0.0.0"})
                deadline = time.monotonic() + _DOWNLOAD_TOTAL_TIMEOUT_SECONDS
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
                        data = _read_response_chunks(
                            _urllib_response_chunks(response), key, deadline
                        )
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

    # Download MathJax Js Files
    mathjax_version = "3.2.2"
    cdnjs_url = "https://cdnjs.cloudflare.com/ajax/libs/mathjax/%s/" % mathjax_version
    mathjax_dir = os.path.join(*cdnjs_url.split("/")[-3:])
    mathjax_path = [
        "es5/tex-mml-svg.js",
    ]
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
                deadline = time.monotonic() + _DOWNLOAD_TOTAL_TIMEOUT_SECONDS
                try:
                    with requests.get(
                        url, timeout=_DOWNLOAD_TIMEOUT_SECONDS, stream=True
                    ) as js_file:
                        js_file.raise_for_status()
                        status = js_file.status_code
                        if status != 200:
                            raise RuntimeError(
                                "Unexpected HTTP status {} while downloading {}; "
                                "expected HTTP 200 for full-resource asset downloads.".format(
                                    status, url
                                )
                            )
                        data = _read_response_chunks(
                            _mathjax_response_chunks(js_file, url, deadline),
                            url,
                            deadline,
                        )
                except requests.exceptions.Timeout as exc:
                    if time.monotonic() >= deadline:
                        raise _download_deadline_error(url) from exc
                    raise RuntimeError(
                        "Download timed out after {} seconds for {}; check network "
                        "connectivity or proxy settings and retry.".format(
                            _DOWNLOAD_TIMEOUT_SECONDS, url
                        )
                    ) from exc
                except ReadTimeoutError as exc:
                    if time.monotonic() >= deadline:
                        raise _download_deadline_error(url) from exc
                    raise RuntimeError(
                        "MathJax download read timed out after {} seconds for {}.".format(
                            _DOWNLOAD_TIMEOUT_SECONDS, url
                        )
                    ) from exc
                except Urllib3HTTPError as exc:
                    raise RuntimeError(
                        "Unable to read MathJax asset from {}: {}".format(url, exc)
                    ) from exc
                except requests.exceptions.HTTPError as exc:
                    status = getattr(
                        getattr(exc, "response", None), "status_code", None
                    )
                    detail = (
                        "HTTP {}".format(status) if status is not None else str(exc)
                    )
                    raise RuntimeError(
                        "{} while downloading {}; check the CDN URL, network access, "
                        "and proxy settings.".format(detail, url)
                    ) from exc
                except requests.exceptions.RequestException as exc:
                    if time.monotonic() >= deadline:
                        raise _download_deadline_error(url) from exc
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
