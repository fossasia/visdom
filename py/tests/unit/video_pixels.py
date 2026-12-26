# SPDX-License-Identifier: Apache-2.0
# https://www.apache.org/licenses/LICENSE-2.0
"""Decode encoded videos to check pixel conversion at the client boundary."""

import base64
import fractions
import io
import json
import re
from unittest.mock import patch

import av
import numpy as np
import pytest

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


def _encoded_video_rate(sent):
    html = sent["payload"]["data"][0]["content"]
    encoded = re.search(r"data:video/mp4;base64,([^\"]+)", html).group(1)
    with av.open(io.BytesIO(base64.b64decode(encoded))) as container:
        rate = container.streams.video[0].average_rate
        frames = list(container.decode(video=0))
        assert frames
        for previous, current in zip(frames, frames[1:]):
            assert (current.pts - previous.pts) * current.time_base == 1 / rate
        return rate


@pytest.mark.parametrize(
    "fps,expected",
    [
        (29.97, fractions.Fraction(2997, 100)),
        (np.float64(29.97), fractions.Fraction(2997, 100)),
        (30000 / 1001, fractions.Fraction(30000, 1001)),
        (fractions.Fraction(30000, 1001), fractions.Fraction(30000, 1001)),
        (0.5, fractions.Fraction(1, 2)),
    ],
)
def test_video_fps_preserves_fractional_rate(capture_send, fps, expected):
    tensor = np.full((2, 16, 16, 3), 0.5, dtype=np.float32)
    opts = {"fps": fps}
    sent = capture_send(lambda client: client.video(tensor=tensor, opts=opts))
    assert _encoded_video_rate(sent) == expected
    assert opts == {"fps": fps}
    assert sent["payload"]["opts"]["fps"] == float(expected)


def test_video_fps_int_works(capture_send):
    """Integer FPS values should work as before."""
    tensor = np.full((1, 16, 16, 3), 0.5, dtype=np.float32)
    sent = capture_send(lambda client: client.video(tensor=tensor, opts={"fps": 30}))
    assert _encoded_video_rate(sent) == 30


def test_video_fps_numpy_float64_works(capture_send):
    """NumPy float64 FPS values should work."""
    tensor = np.full((1, 16, 16, 3), 0.5, dtype=np.float32)
    sent = capture_send(
        lambda client: client.video(tensor=tensor, opts={"fps": np.float64(29.97)})
    )
    assert _encoded_video_rate(sent) == fractions.Fraction(2997, 100)


@pytest.mark.parametrize(
    "fps", [np.float16(65504), np.float32(29.97), np.float32(2147483520)]
)
def test_video_fps_keeps_numpy_float_precision(capture_send, fps):
    tensor = np.zeros((8, 16, 16, 3), dtype=np.uint8)
    opts = {"fps": fps}
    sent = capture_send(lambda client: client.video(tensor=tensor, opts=opts))
    assert _encoded_video_rate(sent) == fractions.Fraction(float(fps))
    assert sent["payload"]["opts"]["fps"] == float(fps)
    assert opts == {"fps": fps}


def test_video_fps_rejects_numpy_rate_outside_encoding_range(capture_send):
    tensor = np.zeros((2, 16, 16, 3), dtype=np.uint8)
    with pytest.raises(
        AssertionError, match="fps is outside the supported encoding range"
    ):
        capture_send(
            lambda client: client.video(
                tensor=tensor, opts={"fps": np.float32(2**31)}
            )
        )


def test_video_fps_numpy_int32_works(capture_send):
    """NumPy int32 FPS values should work."""
    tensor = np.full((1, 16, 16, 3), 0.5, dtype=np.float32)
    sent = capture_send(
        lambda client: client.video(tensor=tensor, opts={"fps": np.int32(30)})
    )
    assert _encoded_video_rate(sent) == 30


def test_video_fps_bool_raises(capture_send):
    """Boolean FPS values should raise AssertionError."""
    tensor = np.full((1, 16, 16, 3), 0.5, dtype=np.float32)
    with pytest.raises(AssertionError, match="fps should be a number"):
        capture_send(lambda client: client.video(tensor=tensor, opts={"fps": True}))


def test_video_fps_negative_raises(capture_send):
    """Negative FPS values should raise AssertionError."""
    tensor = np.full((1, 16, 16, 3), 0.5, dtype=np.float32)
    with pytest.raises(AssertionError, match="fps must be greater than 0"):
        capture_send(lambda client: client.video(tensor=tensor, opts={"fps": -5}))


def test_video_fps_zero_raises(capture_send):
    """Zero FPS should raise AssertionError."""
    tensor = np.full((1, 16, 16, 3), 0.5, dtype=np.float32)
    with pytest.raises(AssertionError, match="fps must be greater than 0"):
        capture_send(lambda client: client.video(tensor=tensor, opts={"fps": 0}))


def test_video_fps_nan_raises(capture_send):
    """NaN FPS should raise AssertionError."""
    tensor = np.full((1, 16, 16, 3), 0.5, dtype=np.float32)
    with pytest.raises(AssertionError, match="fps must be greater than 0"):
        capture_send(
            lambda client: client.video(tensor=tensor, opts={"fps": float("nan")})
        )


def test_video_fps_inf_raises(capture_send):
    """Infinite FPS should raise AssertionError."""
    tensor = np.full((1, 16, 16, 3), 0.5, dtype=np.float32)
    with pytest.raises(AssertionError, match="fps must be greater than 0"):
        capture_send(
            lambda client: client.video(tensor=tensor, opts={"fps": float("inf")})
        )


def test_video_fps_string_raises(capture_send):
    """String FPS should raise AssertionError."""
    tensor = np.full((1, 16, 16, 3), 0.5, dtype=np.float32)
    with pytest.raises(AssertionError, match="fps should be a number"):
        capture_send(lambda client: client.video(tensor=tensor, opts={"fps": "30"}))


@pytest.mark.parametrize("opts", [None, {}, {"fps": None}])
def test_video_fps_defaults_to_25(capture_send, opts):
    tensor = np.full((1, 16, 16, 3), 0.5, dtype=np.float32)
    before = None if opts is None else dict(opts)
    sent = capture_send(lambda client: client.video(tensor=tensor, opts=opts))
    assert _encoded_video_rate(sent) == 25
    assert sent["payload"]["opts"]["fps"] == 25
    assert opts == before


def test_video_preserves_exact_fraction_before_serializing_metadata(
    capture_send, offline_client
):
    fps = fractions.Fraction(2147483647, 2147483646)
    tensor = np.zeros((8, 16, 16, 3), dtype=np.uint8)
    opts = {"fps": fps}
    with patch.object(
        offline_client, "_encode", wraps=offline_client._encode
    ) as encode:
        sent = capture_send(lambda client: client.video(tensor=tensor, opts=opts))
    assert encode.call_args.args[1] == fps
    assert _encoded_video_rate(sent) == fps
    metadata = json.loads(json.dumps(sent["payload"]))["opts"]
    assert type(metadata["fps"]) is float
    assert metadata["fps"] == float(fps)
    assert opts == {"fps": fps}


@pytest.mark.parametrize(
    "fps",
    [
        fractions.Fraction(1, 1000000),
        fractions.Fraction(1, 2147483646),
        fractions.Fraction(7, 429496729),
        fractions.Fraction(7, 429496730),
    ],
)
def test_video_preserves_large_frame_durations(capture_send, fps):
    tensor = np.zeros((8, 16, 16, 3), dtype=np.uint8)
    sent = capture_send(lambda client: client.video(tensor=tensor, opts={"fps": fps}))
    assert _encoded_video_rate(sent) == fps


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


@pytest.mark.parametrize("fps", [fractions.Fraction(30000, 1001), 30000 / 1001])
def test_video_pads_odd_frames_at_fractional_fps(capture_send, fps):
    expected = fractions.Fraction(30000, 1001)
    tensor = np.zeros((3, 15, 17, 3), dtype=np.uint8)
    tensor[:, -1, :, :] = 255
    tensor[:, :, -1, :] = 255
    sent = capture_send(lambda client: client.video(tensor=tensor, opts={"fps": fps}))
    html = sent["payload"]["data"][0]["content"]
    encoded = re.search(r"data:video/mp4;base64,([^\"]+)", html).group(1)
    with av.open(io.BytesIO(base64.b64decode(encoded))) as container:
        assert container.streams.video[0].average_rate == expected
        frames = list(container.decode(video=0))
        assert len(frames) == 3
        for frame in frames:
            pixels = frame.to_ndarray(format="rgb24")
            assert pixels.shape == (16, 18, 3)
            assert np.max(pixels[:-2, :-2]) <= 32
            assert np.min(pixels[-2:, :]) >= 223
            assert np.min(pixels[:, -2:]) >= 223
        timestamps = [frame.pts * frame.time_base for frame in frames]
        assert (
            timestamps[1] - timestamps[0]
            == timestamps[2] - timestamps[1]
            == 1 / expected
        )
