# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Decode encoded videos to check pixel conversion at the client boundary."""

import base64
import decimal
import io
import json
import re
from fractions import Fraction

import av
import numpy as np
import pytest
from visdom import _frame_rate
from visdom.utils.shared_utils import NanSafeEncoder

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "dtype,value,expected",
    [
        (np.float32, -0.2, 0),
        (np.float32, 1.2, 255),
        (np.int16, -1, 0),
        (np.int16, 300, 255),
        (np.float32, 0.5, 127),
        (np.uint8, 127, 127),
    ],
)
def test_video_clips_pixels_before_converting_to_bytes(
    capture_send, dtype, value, expected
):
    tensor = np.full((1, 16, 16, 3), value, dtype=dtype)
    original = tensor.copy()
    sent = capture_send(lambda client: client.video(tensor=tensor))
    html = sent["payload"]["data"][0]["content"]
    encoded = re.search(r"data:video/mp4;base64,([^\"]+)", html).group(1)
    with av.open(io.BytesIO(base64.b64decode(encoded))) as container:
        pixels = next(container.decode(video=0)).to_ndarray(format="rgb24")
    # H.264 is lossy; wrapped pixels differ by hundreds rather than a few levels.
    assert np.max(np.abs(pixels.astype(int) - expected)) <= 8
    np.testing.assert_array_equal(tensor, original)


@pytest.mark.parametrize("height,width", [(15, 15), (16, 15), (15, 16), (1, 1)])
def test_video_encodes_frames_with_odd_dimensions(capture_send, height, width):
    tensor = np.zeros((2, height, width, 3), dtype=np.uint8)
    tensor[:, -1, :, :] = 255
    tensor[:, :, -1, :] = 255
    sent = capture_send(lambda client: client.video(tensor=tensor))
    html = sent["payload"]["data"][0]["content"]
    encoded = re.search(r"data:video/mp4;base64,([^\"]+)", html).group(1)
    with av.open(io.BytesIO(base64.b64decode(encoded))) as container:
        pixels = next(container.decode(video=0)).to_ndarray(format="rgb24")
    assert pixels.shape[0] == height + height % 2
    assert pixels.shape[1] == width + width % 2
    if height > 1 and width > 1:
        assert np.max(pixels[: height - 1, : width - 1]) <= 32
    assert np.min(pixels[-1, -1]) >= 223


def test_video_pads_one_frame_at_a_time(capture_send, monkeypatch):
    padded_shapes = []
    real_pad = np.pad

    def recording_pad(array, *args, **kwargs):
        padded_shapes.append(np.shape(array))
        return real_pad(array, *args, **kwargs)

    monkeypatch.setattr(np, "pad", recording_pad)
    tensor = np.zeros((3, 15, 15, 3), dtype=np.uint8)
    capture_send(lambda client: client.video(tensor=tensor))
    assert padded_shapes == [(15, 15, 3)] * 3


def _stream(sent):
    html = sent["payload"]["data"][0]["content"]
    encoded = re.search(r"data:video/mp4;base64,([^\"]+)", html).group(1)
    with av.open(io.BytesIO(base64.b64decode(encoded))) as container:
        stream = container.streams.video[0]
        frames = sum(1 for _ in container.decode(stream))
        return stream.average_rate, frames


@pytest.mark.parametrize(
    "fps,expected",
    [
        (30, Fraction(30)),
        (30.0, Fraction(30)),
        (np.float64(25.0), Fraction(25)),
        (np.float32(30), Fraction(30)),
        (np.int64(24), Fraction(24)),
        (12.5, Fraction(25, 2)),
        (29.97, Fraction(2997, 100)),
        (30000 / 1001, Fraction(30000, 1001)),
        (Fraction(24000, 1001), Fraction(24000, 1001)),
    ],
    ids=str,
)
def test_video_encodes_at_a_float_fps(capture_send, fps, expected):
    """OpenCV's CAP_PROP_FPS and most video readers give fps as a float."""
    tensor = np.zeros((10, 16, 16, 3), dtype=np.uint8)
    sent = capture_send(lambda client: client.video(tensor=tensor, opts={"fps": fps}))
    assert _stream(sent) == (expected, 10)


@pytest.mark.parametrize(
    "fps,message",
    [
        (float("inf"), "finite"),
        (1e-4, "too small"),
        (1e300, "too large"),
        (2**31, "too large"),
        (Fraction(1, 2**31), "too large"),
    ],
    ids=["inf", "tiny", "huge", "past_32_bits", "huge_denominator"],
)
def test_frame_rate_rejects_what_cannot_be_encoded(fps, message):
    with pytest.raises(ValueError, match=message):
        _frame_rate(fps)


@pytest.mark.parametrize("fps", [None, 0, 0.0, -0.0, False], ids=repr)
def test_video_with_no_fps_keeps_the_default_rate(capture_send, fps):
    """As on dev, PyAV picks its default 24 fps."""
    tensor = np.zeros((10, 16, 16, 3), dtype=np.uint8)
    sent = capture_send(lambda client: client.video(tensor=tensor, opts={"fps": fps}))
    assert _stream(sent) == (Fraction(24), 10)


@pytest.mark.parametrize(
    "fps,expected",
    [
        (Fraction(24000, 1001), Fraction(24000, 1001)),
        (Fraction(30), Fraction(30)),
        (decimal.Decimal("29.97"), Fraction(2997, 100)),
    ],
    ids=str,
)
def test_a_fraction_or_decimal_fps_can_be_sent(capture_send, fps, expected):
    """The message goes out as json, so its opts must hold a plain number."""
    tensor = np.zeros((10, 16, 16, 3), dtype=np.uint8)
    sent = capture_send(lambda client: client.video(tensor=tensor, opts={"fps": fps}))
    sent_opts = json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder))["opts"]
    assert sent_opts["fps"] == float(fps)
    assert _stream(sent) == (expected, 10)


@pytest.mark.parametrize(
    "fps",
    [Fraction(1, 2000), Fraction(1, 4000), Fraction(30000, 2003)],
    ids=str,
)
def test_a_fraction_fps_is_encoded_exactly(capture_send, fps):
    """Its denominator is past 1001, where a float rate gets rounded."""
    tensor = np.zeros((10, 16, 16, 3), dtype=np.uint8)
    opts = {"fps": fps}
    for _ in range(2):  # the same opts can be used again
        sent = capture_send(lambda client: client.video(tensor=tensor, opts=opts))
        assert _stream(sent) == (fps, 10)
        sent_opts = json.loads(json.dumps(sent["payload"], cls=NanSafeEncoder))["opts"]
        assert sent_opts["fps"] == float(fps)
    assert opts["fps"] == fps
