#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for the client's image, audio, video and SVG payloads.

These methods encode their input into a base64 data URI, so the assertions
decode the payload back into an array and check the pixels the browser would
receive. That is the only way to catch the failure mode this family actually
has: a wrong scaling branch produces a valid payload holding a black image.

Three behaviours pinned here are current, not desired:

* A float image whose maximum is just over 1.0 (1.0001 from a denormalization
  round trip, say) matches neither the [0, 1] nor the [-1, 1] branch, so it is
  truncated to uint8 and arrives **black**. ``opts.normalize=True`` is the
  workaround. See ``test_image_float_just_over_one_arrives_black``.
* ``images`` fills the gaps between tiles with 1.0, which the float branch
  scales to white but the uint8 branch leaves as near-black, so the padding
  colour depends on the input dtype.
* ``images`` insets each tile one pixel past its ``padding``, so the gap below
  and to the right of a tile is a pixel thinner than the gap above and to its
  left. See ``test_images_insets_each_tile_by_an_extra_pixel``.

Everything runs against an ``offline_client`` through the
``capture_send`` fixture — no server, no sockets. ``update_image_slider``'s
index coercion is covered in ``unit/image_slider.py``; only its routing is
asserted here.
"""

import base64
import contextlib
import io
import json
import os
import re
import sys
import types
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image

pytestmark = pytest.mark.unit

requires_assertions = pytest.mark.skipif(
    not __debug__, reason="assert-based validation is stripped under python -O"
)


def content(sent):
    """The single content block of a captured payload."""
    return sent["payload"]["data"][0]["content"]


def decode(sent):
    """Return (mimetype, pixels) for a captured image payload."""
    header, encoded = content(sent)["src"].split(",", 1)
    pixels = np.asarray(Image.open(io.BytesIO(base64.b64decode(encoded))))
    return header, pixels


# ----------------------------------------------------------------- image ----


def test_image_sends_a_png_data_uri(capture_send):
    sent = capture_send(lambda v: v.image(np.zeros((3, 4, 5), dtype=np.uint8)))
    assert sent["endpoint"] == "events"
    assert sent["payload"]["data"][0]["type"] == "image"
    mimetype, pixels = decode(sent)
    assert mimetype == "data:image/png;base64"
    assert pixels.shape == (4, 5, 3)


def test_image_sizes_the_pane_from_the_array(capture_send):
    """CxHxW, so the width comes from the last axis and the height from the middle."""
    sent = capture_send(lambda v: v.image(np.zeros((3, 4, 5), dtype=np.uint8)))
    assert sent["payload"]["opts"]["width"] == 5
    assert sent["payload"]["opts"]["height"] == 4


def test_image_keeps_an_explicit_pane_size(capture_send):
    sent = capture_send(
        lambda v: v.image(
            np.zeros((3, 4, 5), dtype=np.uint8), opts=dict(width=100, height=200)
        )
    )
    assert sent["payload"]["opts"]["width"] == 100
    assert sent["payload"]["opts"]["height"] == 200


@pytest.mark.parametrize(
    "shape, mode_channels",
    [((4, 5), 1), ((1, 4, 5), 1), ((3, 4, 5), 3), ((4, 4, 5), 4)],
)
def test_image_accepts_every_supported_channel_layout(
    capture_send, shape, mode_channels
):
    sent = capture_send(lambda v: v.image(np.zeros(shape, dtype=np.uint8)))
    _, pixels = decode(sent)
    assert pixels.shape[:2] == (4, 5)
    if mode_channels == 1:
        assert pixels.ndim == 2
    else:
        assert pixels.shape[2] == mode_channels


def test_image_carries_the_caption(capture_send):
    sent = capture_send(
        lambda v: v.image(np.zeros((4, 5), dtype=np.uint8), opts=dict(caption="a cat"))
    )
    assert content(sent)["caption"] == "a cat"


def test_image_caption_is_none_when_unset(capture_send):
    sent = capture_send(lambda v: v.image(np.zeros((4, 5), dtype=np.uint8)))
    assert content(sent)["caption"] is None


def test_image_scales_a_unit_range_float_to_bytes(capture_send):
    """0.5 must arrive as mid grey, not as uint8(0.5) == 0."""
    sent = capture_send(lambda v: v.image(np.full((2, 3), 0.5, dtype=np.float32)))
    _, pixels = decode(sent)
    assert set(np.unique(pixels)) == {127}


def test_image_maps_a_signed_float_range_onto_bytes(capture_send):
    """[-1, 1] is shifted rather than clipped, so -1 is black and 1 is white."""
    sent = capture_send(
        lambda v: v.image(np.array([[-1.0, 1.0], [0.0, 0.0]], dtype=np.float32))
    )
    _, pixels = decode(sent)
    assert pixels.tolist() == [[0, 255], [127, 127]]


def test_image_replaces_non_finite_pixels(capture_send):
    """NaN becomes black and the infinities saturate, rather than wrapping."""
    sent = capture_send(
        lambda v: v.image(
            np.array([[np.nan, np.inf], [-np.inf, 0.5]], dtype=np.float32)
        )
    )
    _, pixels = decode(sent)
    assert pixels.tolist() == [[0, 255], [0, 127]]


def test_image_float_just_over_one_arrives_black(capture_send):
    """Pinned defect: one pixel at 1.0001 costs the whole image its brightness.

    The value misses both float branches by 1e-4, so nothing is scaled and
    ``uint8`` truncates every 0.9 to 0. Reported as issue #602.
    """
    img = np.full((3, 4, 4), 0.9, dtype=np.float32)
    img[0, 0, 0] = 1.0001
    sent = capture_send(lambda v: v.image(img))
    _, pixels = decode(sent)
    assert pixels.max() <= 1


def test_image_normalize_rescues_the_out_of_range_float(capture_send):
    """opts.normalize min-max scales instead of testing the range, so it works."""
    img = np.full((3, 4, 4), 0.9, dtype=np.float32)
    img[0, 0, 0] = 1.0001
    sent = capture_send(lambda v: v.image(img, opts=dict(normalize=True)))
    _, pixels = decode(sent)
    assert pixels.min() == 0
    assert pixels.max() == 255


def test_image_normalize_of_a_flat_image_is_black(capture_send):
    """A zero-width range cannot be stretched, so it collapses rather than dividing."""
    sent = capture_send(
        lambda v: v.image(np.full((4, 4), 7.0), opts=dict(normalize=True))
    )
    _, pixels = decode(sent)
    assert set(np.unique(pixels)) == {0}


def test_image_encodes_as_jpeg_when_a_quality_is_given(capture_send):
    sent = capture_send(
        lambda v: v.image(np.zeros((3, 4, 4), dtype=np.uint8), opts=dict(jpgquality=80))
    )
    assert decode(sent)[0] == "data:image/jpeg;base64"


def test_image_keeps_rgba_as_png_despite_a_jpeg_quality(capture_send):
    """JPEG has no alpha channel, so the request is ignored rather than failing."""
    sent = capture_send(
        lambda v: v.image(np.zeros((4, 2, 2), dtype=np.uint8), opts=dict(jpgquality=80))
    )
    mimetype, pixels = decode(sent)
    assert mimetype == "data:image/png;base64"
    assert pixels.shape[2] == 4


def test_image_store_history_switches_the_pane_type(capture_send):
    sent = capture_send(
        lambda v: v.image(
            np.zeros((4, 4), dtype=np.uint8), opts=dict(store_history=True)
        )
    )
    assert sent["payload"]["data"][0]["type"] == "image_history"


def test_image_store_history_creates_the_window_first(capture_send):
    """With no window yet the frame has to go through /events, not /update."""
    sent = capture_send(
        lambda v: v.image(
            np.zeros((4, 4), dtype=np.uint8), win="w1", opts=dict(store_history=True)
        ),
        win_exists=False,
    )
    assert sent["endpoint"] == "events"


def test_image_store_history_appends_to_an_existing_window(capture_send):
    """Once the pane exists the frame is an update, so the slider grows."""
    sent = capture_send(
        lambda v: v.image(
            np.zeros((4, 4), dtype=np.uint8), win="w1", opts=dict(store_history=True)
        ),
        win_exists=True,
    )
    assert sent["endpoint"] == "update"


def test_image_store_history_without_preflight_always_updates(
    capture_send, offline_client
):
    """The server decides: /update appends the frame, or creates the pane."""
    offline_client.use_preflight_checks = False
    with patch.object(offline_client, "win_exists") as probe:
        sent = capture_send(
            lambda v: v.image(
                np.zeros((4, 4), dtype=np.uint8),
                win="w1",
                opts=dict(store_history=True),
            )
        )
    assert not probe.called
    assert sent["endpoint"] == "update"
    assert sent["payload"]["append"]


def test_image_store_history_without_preflight_still_needs_a_window_id(
    capture_send, offline_client
):
    """There is nothing to update without a window, so it stays an event."""
    offline_client.use_preflight_checks = False
    sent = capture_send(
        lambda v: v.image(
            np.zeros((4, 4), dtype=np.uint8), opts=dict(store_history=True)
        )
    )
    assert sent["endpoint"] == "events"
    assert "append" not in sent["payload"]


def test_image_store_history_without_a_window_id_stays_an_event(capture_send):
    sent = capture_send(
        lambda v: v.image(
            np.zeros((4, 4), dtype=np.uint8), opts=dict(store_history=True)
        ),
        win_exists=True,
    )
    assert sent["endpoint"] == "events"


@pytest.mark.parametrize(
    "mode, shown_as",
    [
        ("RGB", "RGB"),
        ("L", "L"),
        ("RGBA", "RGBA"),
        ("P", "RGB"),
        ("1", "L"),
        ("LA", "RGBA"),
    ],
)
def test_image_accepts_a_pil_image(capture_send, mode, shown_as):
    """Image.open() gives a PIL image, which crashed on .dtype before."""
    pixels = np.random.RandomState(0).randint(0, 256, (6, 9, 3), dtype=np.uint8)
    img = Image.fromarray(pixels).convert(mode)
    shown = decode(capture_send(lambda v: v.image(img)))[1]
    np.testing.assert_array_equal(shown, np.asarray(img.convert(shown_as)))


def test_images_accepts_a_list_of_pil_images(capture_send):
    """A list of PIL images used to become NxHxWxC and was read as NxCxHxW."""
    rng = np.random.RandomState(0)
    tiles = [
        Image.fromarray(rng.randint(0, 256, (6, 9, 3), dtype=np.uint8))
        for _ in range(2)
    ]
    shown = decode(capture_send(lambda v: v.images(tiles, padding=0)))[1]
    np.testing.assert_array_equal(shown[:, :9], np.asarray(tiles[0]))
    np.testing.assert_array_equal(shown[:, 9:], np.asarray(tiles[1]))


@pytest.mark.parametrize("order", ["pil_first", "array_first"])
def test_images_accepts_pil_images_mixed_with_arrays(capture_send, order):
    rng = np.random.RandomState(0)
    pil = Image.fromarray(rng.randint(0, 256, (6, 9, 3), dtype=np.uint8))
    array = rng.randint(0, 256, (3, 6, 9), dtype=np.uint8)
    tiles = [pil, array] if order == "pil_first" else [array, pil]
    shown = decode(capture_send(lambda v: v.images(tiles, padding=0)))[1]
    as_hwc = [np.asarray(pil), array.transpose(1, 2, 0)]
    if order == "array_first":
        as_hwc.reverse()
    np.testing.assert_array_equal(shown, np.concatenate(as_hwc, axis=1))


@pytest.mark.parametrize(
    "float_tile, shown_value",
    [(0.5, 127), (-0.5, 63), (200.0, 200)],
    ids=["unit_range", "minus_one_to_one", "byte_range"],
)
def test_images_scales_a_float_tile_next_to_a_pil_tile(
    capture_send, float_tile, shown_value
):
    """Each tile keeps its own range; a [0, 1] tile isn't read as 0..255."""
    pil = Image.fromarray(np.full((6, 9, 3), 200, np.uint8))
    tile = np.full((3, 6, 9), float_tile, np.float32)
    shown = decode(capture_send(lambda v: v.images([pil, tile], padding=0)))[1]
    assert (shown[:, :9] == 200).all()
    assert (shown[:, 9:] == shown_value).all()


def test_images_normalizes_a_list_of_16_bit_pngs_together(capture_send, tmp_path):
    """16-bit tiles share one scale, so opts.normalize spans the whole grid."""
    path = tmp_path / "depth.png"
    Image.fromarray(np.linspace(500, 60000, 54).reshape(6, 9).astype(np.uint16)).save(
        path
    )
    tiles = [Image.open(path), Image.open(path)]
    shown = decode(
        capture_send(lambda v: v.images(tiles, padding=0, opts={"normalize": True}))
    )[1]
    assert shown.min() == 0 and shown.max() == 255
    np.testing.assert_array_equal(shown[:, :9], shown[:, 9:])


def _grid_tiles(grid, count, size, padding):
    """The image tiles of a one-row grid, without the padding between them."""
    offset = padding + 1 if padding > 0 else 0
    cell = size + 2 * padding
    return np.stack(
        [
            grid[offset : offset + size, k * cell + offset : k * cell + offset + size]
            for k in range(count)
        ]
    )


def test_images_normalizes_padded_16_bit_pngs_to_full_range(capture_send, tmp_path):
    """The reported case: 16-bit PNGs in a grid with the default padding."""
    paths = []
    for k, top in enumerate((2000, 4095)):
        paths.append(tmp_path / "depth{}.png".format(k))
        depth = np.linspace(0, top, 36).reshape(6, 6).astype(np.uint16)
        Image.fromarray(depth).save(paths[-1])
    tiles = [Image.open(path) for path in paths]
    grid = _shown(capture_send, lambda v: v.images(tiles, opts={"normalize": True}))
    shown = _grid_tiles(grid, 2, 6, 2)
    assert shown.min() == 0 and shown.max() == 255
    assert shown[0].max() == np.uint8(2000 / 4095 * 255)  # one scale for the grid


def test_images_scales_a_16_bit_tile_next_to_an_8_bit_one(capture_send, tmp_path):
    """The 16-bit tile is shown at its full scale, not clipped to white."""
    path = tmp_path / "depth.png"
    depth = np.linspace(500, 60000, 54).reshape(6, 9).astype(np.uint16)
    Image.fromarray(depth).save(path)
    rgb = Image.fromarray(np.full((6, 9, 3), 120, np.uint8))
    shown = decode(
        capture_send(lambda v: v.images([rgb, Image.open(path)], padding=0))
    )[1]
    assert (shown[:, :9] == 120).all()
    expected = np.uint8(np.clip(depth / 65535.0 * 255.0, 0, 255))
    for channel in range(3):
        np.testing.assert_array_equal(shown[:, 9:, channel], expected)


@pytest.mark.parametrize(
    "tile, expected",
    [
        (np.full((3, 6, 9), 90, np.int64), 90),
        (np.full((3, 6, 9), True), 255),
    ],
    ids=["int_in_byte_range", "bool_mask"],
)
def test_images_keeps_byte_valued_tiles_next_to_pil(capture_send, tile, expected):
    pil = Image.fromarray(np.full((6, 9, 3), 30, np.uint8))
    shown = decode(capture_send(lambda v: v.images([pil, tile], padding=0)))[1]
    assert (shown[:, :9] == 30).all() and (shown[:, 9:] == expected).all()


def test_images_gives_an_rgb_tile_opaque_alpha_next_to_rgba(capture_send):
    rgb = Image.fromarray(np.full((6, 9, 3), 80, np.uint8))
    rgba = Image.fromarray(np.full((6, 9, 4), 160, np.uint8), "RGBA")
    shown = decode(capture_send(lambda v: v.images([rgb, rgba], padding=0)))[1]
    assert shown.shape == (6, 18, 4)
    assert (shown[:, :9, :3] == 80).all() and (shown[:, :9, 3] == 255).all()
    assert (shown[:, 9:] == 160).all()


def test_images_shows_a_grayscale_pil_tile_next_to_rgb(capture_send):
    gray = Image.fromarray(np.full((6, 9), 70, np.uint8))
    rgb = Image.fromarray(np.full((6, 9, 3), 200, np.uint8))
    shown = decode(capture_send(lambda v: v.images([gray, rgb], padding=0)))[1]
    assert (shown[:, :9] == 70).all() and (shown[:, 9:] == 200).all()


def test_images_accepts_a_pil_image_next_to_a_torch_tensor(capture_send):
    torch = pytest.importorskip("torch")
    rng = np.random.RandomState(0)
    pil = Image.fromarray(rng.randint(0, 256, (6, 9, 3), dtype=np.uint8))
    tensor = torch.tensor(np.asarray(pil).transpose(2, 0, 1))
    shown = decode(capture_send(lambda v: v.images([pil, tensor], padding=0)))[1]
    np.testing.assert_array_equal(shown, np.concatenate([np.asarray(pil)] * 2, axis=1))


def test_images_accepts_grayscale_pil_next_to_a_2d_array(capture_send):
    rng = np.random.RandomState(0)
    gray = rng.randint(0, 256, (6, 9), dtype=np.uint8)
    shown = decode(
        capture_send(lambda v: v.images([Image.fromarray(gray), gray], padding=0))
    )[1]
    expected = np.repeat(np.concatenate([gray, gray], axis=1)[:, :, None], 3, axis=2)
    np.testing.assert_array_equal(shown, expected)


def test_images_accepts_a_list_of_grayscale_pil_images(capture_send):
    rng = np.random.RandomState(0)
    gray = [rng.randint(0, 256, (6, 9), dtype=np.uint8) for _ in range(3)]
    tiles = [Image.fromarray(g) for g in gray]
    shown = decode(capture_send(lambda v: v.images(tiles, padding=0)))[1]
    expected = np.repeat(np.concatenate(gray, axis=1)[:, :, None], 3, axis=2)
    np.testing.assert_array_equal(shown, expected)


def test_image_heatmap_accepts_a_pil_image(capture_send):
    """The blend is the same as for the equivalent CxHxW array."""
    rng = np.random.RandomState(0)
    pixels = rng.randint(0, 256, (6, 9, 3), dtype=np.uint8)
    heat = rng.rand(6, 9)
    from_pil = capture_send(lambda v: v.image_heatmap(Image.fromarray(pixels), heat))
    from_array = capture_send(
        lambda v: v.image_heatmap(pixels.transpose(2, 0, 1), heat)
    )
    np.testing.assert_array_equal(decode(from_pil)[1], decode(from_array)[1])


def test_image_keeps_a_float_pil_image_as_floats(capture_send):
    """Mode F in [0, 1] is scaled like a float array, not truncated to black."""
    values = np.random.RandomState(0).rand(6, 9).astype(np.float32)
    shown = decode(capture_send(lambda v: v.image(Image.fromarray(values, mode="F"))))[
        1
    ]
    expected = decode(capture_send(lambda v: v.image(values)))[1]
    np.testing.assert_array_equal(shown, expected)
    assert shown.max() > 200


def _shown_normalized(capture_send, img):
    """The decoded pixels for a PIL image and for its values as a float array."""
    expected = np.asarray(img, dtype=float)
    shown = capture_send(lambda v: v.image(img, opts={"normalize": True}))
    reference = capture_send(lambda v: v.image(expected, opts={"normalize": True}))
    return decode(shown)[1], decode(reference)[1]


def test_image_normalizes_a_16_bit_png(capture_send, tmp_path):
    """A 16-bit PNG (mode I;16) used to be clipped to plain white, even with normalize."""
    depth = np.linspace(500, 60000, 6 * 9).reshape(6, 9).astype(np.uint16)
    path = tmp_path / "depth.png"
    Image.fromarray(depth).save(path)
    img = Image.open(path)
    assert img.mode == "I;16"
    shown, expected = _shown_normalized(capture_send, img)
    np.testing.assert_array_equal(shown, expected)
    assert shown.min() == 0 and shown.max() == 255


def test_image_normalizes_a_32_bit_integer_pil_image(capture_send):
    """Mode I is built in memory: recent Pillow can't write it as PNG."""
    img = Image.fromarray(np.linspace(0, 100000, 6 * 9).reshape(6, 9).astype(np.int32))
    assert img.mode == "I"
    shown, expected = _shown_normalized(capture_send, img)
    np.testing.assert_array_equal(shown, expected)
    assert shown.min() == 0 and shown.max() == 255


def _half_transparent_rgba():
    alpha = np.tile([0, 255], 27).reshape(6, 9).astype(np.uint8)
    return Image.fromarray(
        np.dstack([np.full((6, 9, 3), 200, np.uint8), alpha]), "RGBA"
    )


def test_image_keeps_the_alpha_of_an_rgba_palette(capture_send):
    """A palette can carry alpha with no transparency key."""
    img = Image.new("P", (9, 6))
    img.putpalette([255, 0, 0, 0] + [0, 255, 0, 255] * 255, rawmode="RGBA")
    img.putdata([0, 1] * 27)
    shown = decode(capture_send(lambda v: v.image(img)))[1]
    np.testing.assert_array_equal(shown, np.asarray(img.convert("RGBA")))
    assert sorted(np.unique(shown[..., 3]).tolist()) == [0, 255]


@pytest.mark.parametrize("mode", ["RGBa", "La", "PA"])
def test_image_keeps_premultiplied_and_palette_alpha(capture_send, mode):
    """RGBa and La name their alpha band 'a'; La can't be converted to RGBA directly."""
    source = _half_transparent_rgba()
    img = source.convert("LA").convert("La") if mode == "La" else source.convert(mode)
    shown = decode(capture_send(lambda v: v.image(img)))[1]
    assert shown.shape == (6, 9, 4)
    # Older Pillow drops the alpha in the conversion to PA, so ask the image.
    np.testing.assert_array_equal(
        shown[..., 3], np.asarray(img.getchannel(img.getbands()[-1]))
    )


def test_image_shows_a_lab_image_without_an_alpha_channel(capture_send):
    """LAB's "a" band is a colour channel, not alpha."""
    img = _half_transparent_rgba().convert("RGB").convert("LAB")
    assert decode(capture_send(lambda v: v.image(img)))[1].shape == (6, 9, 3)


@pytest.mark.parametrize("mode", ["1", "L", "RGB"])
def test_image_keeps_a_colour_key_transparency(capture_send, mode):
    img = Image.fromarray(np.zeros((6, 9, 3), np.uint8)).convert(mode)
    img.info["transparency"] = (0, 0, 0) if mode == "RGB" else 0
    shown = decode(capture_send(lambda v: v.image(img)))[1]
    assert shown.shape == (6, 9, 4)
    assert not shown[..., 3].any()


def _shown(capture_send, call):
    return decode(capture_send(call))[1]


def test_image_shows_a_16_bit_png_at_full_scale(capture_send, tmp_path):
    """65535 is white, as an image viewer shows the file; it was all white."""
    depth = np.linspace(0, 65535, 54).reshape(6, 9).astype(np.uint16)
    path = tmp_path / "depth.png"
    Image.fromarray(depth).save(path)
    shown = _shown(capture_send, lambda v: v.image(Image.open(path)))
    expected = np.uint8(np.clip(depth / 65535.0 * 255.0, 0, 255))
    np.testing.assert_array_equal(shown, expected)


def _integer_mode_image(mode):
    values = np.linspace(0, 60000, 54).reshape(6, 9)
    if mode == "I":
        return Image.fromarray(values.astype(np.int32))
    if mode == "F":
        return Image.fromarray(values.astype(np.float32) / 60000)
    order = {"I;16": "<", "I;16L": "<", "I;16B": ">"}[mode]
    raw = values.astype(order + "u2").tobytes()
    return Image.frombytes(mode, (9, 6), raw)


def test_the_16_bit_byte_orders_look_the_same(capture_send):
    shown = [
        _shown(capture_send, lambda v: v.image(_integer_mode_image(mode)))
        for mode in ("I;16", "I;16L", "I;16B")
    ]
    np.testing.assert_array_equal(shown[0], shown[1])
    np.testing.assert_array_equal(shown[0], shown[2])
    assert shown[0].max() > 200


def _mode_i_image(top):
    values = np.linspace(0, top, 6 * 9).reshape(6, 9).astype(np.int32)
    img = Image.fromarray(values)
    assert img.mode == "I"
    return img, values


def test_image_scales_a_32_bit_pil_image_to_fit(capture_send):
    """Mode I has no fixed white point; clipping at 255 left it nearly all white."""
    img, values = _mode_i_image(100000)
    shown = _shown(capture_send, lambda v: v.image(img))
    np.testing.assert_array_equal(shown, np.uint8(values / 100000 * 255))


def test_image_reads_a_mode_i_image_that_fits_bytes_by_value(capture_send):
    img, values = _mode_i_image(200)
    np.testing.assert_array_equal(_shown(capture_send, lambda v: v.image(img)), values)


@pytest.mark.parametrize("count", [1, 3])
def test_images_scales_32_bit_pil_images_to_fit(capture_send, count):
    img, values = _mode_i_image(100000)
    grid = _shown(capture_send, lambda v: v.images([img] * count, padding=0))
    tile = np.uint8(values / 100000 * 255)
    for k in range(count):
        np.testing.assert_array_equal(grid[:, 9 * k : 9 * (k + 1), 0], tile)


@pytest.mark.parametrize(
    "value, shade",
    [(-1, 0), (-1000, 0), (-(2**31), 0), (0, 0), (128, 128), (300, 255)],
)
def test_a_flat_mode_i_image_is_read_by_value(capture_send, value, shade):
    """A flat image has no range to scale, so values past a byte clip."""
    img = Image.fromarray(np.full((6, 9), value, dtype=np.int32))
    assert img.mode == "I"
    for opts in ({}, {"normalize": False}):
        shown = _shown(capture_send, lambda v: v.image(img, opts=opts))
        assert np.all(shown == shade)
    grid = _shown(capture_send, lambda v: v.images([img, img], padding=0))
    assert np.all(grid == shade)


_RNG = np.random.RandomState(7)
_TILES = {
    "pil_rgb": Image.fromarray(_RNG.randint(0, 256, (6, 9, 3), dtype=np.uint8)),
    "pil_gray": Image.fromarray(_RNG.randint(0, 256, (6, 9), dtype=np.uint8)),
    "pil_rgba": Image.fromarray(
        _RNG.randint(0, 256, (6, 9, 4), dtype=np.uint8), "RGBA"
    ),
    "pil_16": Image.fromarray(_RNG.randint(0, 65536, (6, 9)).astype(np.uint16)),
    "pil_I": Image.fromarray(_RNG.randint(-50, 400, (6, 9)).astype(np.int32)),
    "pil_F": Image.fromarray(_RNG.rand(6, 9).astype(np.float32)),
    "float_unit": _RNG.rand(3, 6, 9).astype(np.float32),
    "float_wide": _RNG.rand(3, 6, 9) * 1000,
}


@pytest.mark.parametrize("normalize", [False, True], ids=["plain", "normalize"])
@pytest.mark.parametrize(
    "first, second",
    [
        ("pil_rgb", "pil_16"),
        ("pil_rgb", "float_unit"),
        ("pil_gray", "float_wide"),
        ("pil_16", "pil_F"),
        ("pil_16", "pil_I"),
        ("float_wide", "pil_rgba"),
    ],
)
def test_images_shows_each_tile_of_a_mixed_list_as_image_would(
    capture_send, first, second, normalize
):
    """Mixed kinds share no scale, so each tile looks as it does on its own."""
    opts = {"normalize": normalize}
    tiles = [_TILES[first], _TILES[second]]
    grid = _shown(capture_send, lambda v: v.images(tiles, padding=0, opts=opts))
    for k, tile in enumerate(tiles):
        alone = _shown(capture_send, lambda v: v.image(tile, opts=opts))
        part = grid[:, 9 * k : 9 * (k + 1)]
        if alone.ndim == 2:
            alone = np.repeat(alone[..., None], 3, axis=2)
        np.testing.assert_array_equal(part[..., : alone.shape[2]], alone)
        if part.shape[2] > alone.shape[2]:
            assert (part[..., 3] == 255).all()


@pytest.mark.parametrize("value", [0, 1, 2, 255])
@pytest.mark.parametrize("mode", ["L", "RGB", "RGBA"])
@pytest.mark.parametrize("count", [1, 3])
def test_images_keeps_the_bytes_of_a_constant_pil_image(
    capture_send, mode, value, count
):
    """A byte of 1 stays 1, even when no pixel in the grid is brighter."""
    size = (9, 6)
    pixels = Image.new(mode, size, value if mode == "L" else (value,) * len(mode))
    shown = _shown(capture_send, lambda v: v.images([pixels] * count, padding=0))
    assert (shown == value).all()


def test_images_accepts_a_pil_image_that_is_not_in_a_list(capture_send):
    img = Image.fromarray(np.arange(162).reshape(6, 9, 3).astype(np.uint8))
    shown = _shown(capture_send, lambda v: v.images(img))
    np.testing.assert_array_equal(shown, np.asarray(img))


def test_images_stretches_a_list_of_8_bit_pil_images_to_normalize(capture_send):
    tiles = [Image.new("L", (9, 6), value) for value in (100, 150, 200)]
    grid = _shown(capture_send, lambda v: v.images(tiles, opts={"normalize": True}))
    values = [grid[3, 3 + k * 13, 0] for k in range(3)]
    assert values == [0, 127, 255]


# PIL images are the only new input: arrays are still drawn as before.


@pytest.mark.parametrize("dtype", [np.uint16, np.int32, np.int64])
def test_image_heatmap_still_reads_an_integer_array_by_value(capture_send, dtype):
    img = np.array([[0, 128, 255]], dtype=dtype)
    sent = capture_send(
        lambda v: v.image_heatmap(img, np.zeros((1, 3)), opts={"alpha": 0.0})
    )
    assert decode(sent)[1][0, :, 0].tolist() == [0, 128, 255]


def test_images_still_stretches_a_low_valued_uint8_array(capture_send):
    batch = np.ones((2, 3, 6, 9), dtype=np.uint8)
    assert (_shown(capture_send, lambda v: v.images(batch, padding=0)) == 255).all()


@pytest.mark.parametrize("first", ["pil", "array"])
def test_images_reads_a_uint16_array_next_to_a_pil_image_by_value(capture_send, first):
    pil = Image.new("RGB", (9, 6), (30, 30, 30))
    array = np.full((3, 6, 9), 200, np.uint16)
    tiles = [pil, array] if first == "pil" else [array, pil]
    shown = _shown(capture_send, lambda v: v.images(tiles, padding=0))
    left, right = (30, 200) if first == "pil" else (200, 30)
    assert (shown[:, :9] == left).all() and (shown[:, 9:] == right).all()


@pytest.mark.parametrize(
    "tiles, message",
    [
        (
            [np.zeros((3, 6, 9), np.uint8), Image.new("RGB", (10, 6))],
            "images of one size, got 6x9 and 6x10",
        ),
        (
            [np.zeros((2, 6, 9)), Image.new("RGB", (9, 6))],
            "Unsupported number of image channels: 2",
        ),
    ],
    ids=["sizes", "channels"],
)
def test_images_explains_a_list_it_cannot_tile(offline_client, tiles, message):
    with pytest.raises(ValueError, match=message):
        offline_client.images(tiles)


def test_to_numpy_does_not_walk_a_list_looking_for_images():
    """Every plot call converts its list arguments; only images() looks inside."""
    from visdom import _to_numpy

    class Probe:
        checks = 0

        @property
        def __class__(self):
            type(self).checks += 1
            return Probe

    _to_numpy([Probe() for _ in range(100)])
    assert Probe.checks == 0


@pytest.mark.parametrize(
    "img, message",
    [
        (
            np.zeros((5, 2, 2), dtype=np.uint8),
            "Unsupported number of image channels: 5",
        ),
        (np.zeros((2, 2, 2, 2), dtype=np.uint8), "Unsupported image dimensions: 4"),
        (np.zeros(4, dtype=np.uint8), "Unsupported image dimensions: 1"),
    ],
)
def test_image_rejects_unsupported_shapes(offline_client, img, message):
    with pytest.raises(ValueError, match=message):
        offline_client.image(img)


@pytest.mark.parametrize(
    "shape",
    [(224, 224, 3), (64, 64, 4), (28, 28, 1), (5, 5, 3)],
    ids=["rgb", "rgba", "gray", "smallest"],
)
def test_image_points_a_channels_last_array_to_transpose(offline_client, shape):
    """PIL, OpenCV and matplotlib give HxWxC; say so instead of '224 channels'."""
    with pytest.raises(ValueError) as error:
        offline_client.image(np.zeros(shape, dtype=np.uint8))
    message = str(error.value)
    assert message.startswith(
        "Unsupported number of image channels: {}.".format(shape[0])
    )
    assert "If shape {} is HxWxC (channels last)".format(shape) in message
    assert "use np.transpose(img, (2, 0, 1))" in message


def _follow_hint(draw, pattern, **names):
    """Call ``draw`` on a channels-last input, then run the fix its error gives."""
    (value,) = names.values()
    with pytest.raises(ValueError) as error:
        draw(value)
    code = re.search(pattern, str(error.value)).group(0)
    return eval(code, {"np": np, **names})


_NP_FIX = r"np\.transpose\(\w+, \([\d, ]+\)\)"
_TORCH_FIX = r"\w+\.permute\([\d, ]+\)"


@pytest.mark.parametrize(
    "convert", [np.asarray, np.ndarray.tolist], ids=["array", "nested_list"]
)
def test_image_hint_runs_on_an_array_and_a_nested_list(
    offline_client, capture_send, convert
):
    """A nested list has no transpose, so the fix can't be a method call."""
    img = np.random.RandomState(0).rand(32, 40, 3)
    fixed = _follow_hint(offline_client.image, _NP_FIX, img=convert(img))
    shown = decode(capture_send(lambda v: v.image(fixed)))[1]
    np.testing.assert_array_equal(shown, np.uint8(img * 255.0))


@pytest.mark.parametrize(
    "convert",
    [np.asarray, list, np.ndarray.tolist],
    ids=["array", "list", "nested_list"],
)
def test_images_hint_runs_on_an_array_and_a_list(offline_client, capture_send, convert):
    batch = np.random.RandomState(0).rand(2, 8, 9, 3)
    fixed = _follow_hint(offline_client.images, _NP_FIX, batch=convert(batch))
    shown = decode(capture_send(lambda v: v.images(fixed, padding=0)))[1]
    np.testing.assert_array_equal(shown, np.uint8(np.hstack(batch) * 255.0))


def test_hints_run_on_torch_tensors(offline_client, capture_send):
    """permute keeps working where numpy can't read the tensor, as with grad."""
    torch = pytest.importorskip("torch")
    img = torch.rand(8, 9, 3, requires_grad=True)
    fixed = _follow_hint(offline_client.image, _TORCH_FIX, img=img)
    assert decode(capture_send(lambda v: v.image(fixed)))[1].shape == (8, 9, 3)
    batch = torch.rand(2, 8, 9, 3, requires_grad=True)
    fixed = _follow_hint(offline_client.images, _TORCH_FIX, batch=batch)
    shown = decode(capture_send(lambda v: v.images(fixed, padding=0)))[1]
    assert shown.shape == (8, 18, 3)


@pytest.mark.parametrize(
    "shape",
    [
        (5, 8, 8),
        (2, 8, 3),
        (2, 8, 4),
        (2, 8, 1),
        (0, 8, 3),
        (32, 0, 3),
        (8, 3, 3),
        (16, 4, 1),
        (6, 1, 3),
        (64, 4, 4),
    ],
    ids=[
        "no_channel_side",
        "2ch_width3",
        "2ch_width4",
        "2ch_width1",
        "empty",
        "no_pixels",
        "8ch_3_rows",
        "16ch_4_rows",
        "6ch_1_row",
        "64ch_4_rows",
    ],
)
def test_image_gives_no_channels_last_hint_when_it_does_not_fit(offline_client, shape):
    """A CxHxW image with 2 channels and a width of 3 isn't channels last."""
    with pytest.raises(ValueError, match="Unsupported number of image channels") as e:
        offline_client.image(np.zeros(shape, dtype=np.uint8))
    assert "HxWxC" not in str(e.value)


@pytest.mark.parametrize(
    "batch",
    [np.zeros((8, 32, 32, 3)), [np.zeros((32, 32, 3))] * 2, np.zeros((2, 5, 5, 1))],
    ids=["array", "list", "smallest"],
)
def test_images_points_a_channels_last_batch_to_transpose(offline_client, batch):
    """One hint for both an array and a list, since a list has no transpose."""
    with pytest.raises(ValueError) as error:
        offline_client.images(batch)
    message = str(error.value)
    channels = np.shape(batch)[1]
    assert message.startswith(
        "Unsupported number of image channels: {}.".format(channels)
    )
    assert "If shape {} is NxHxWxC".format(np.shape(batch)) in message
    assert "use np.transpose(batch, (0, 3, 1, 2))" in message


@pytest.mark.parametrize(
    "shape",
    [(4, 2, 16, 3), (4, 2, 16, 4), (4, 2, 16, 1), (4, 16, 3, 3), (2, 8, 1, 4)],
    ids=["w3", "w4", "w1", "16ch_3_rows", "8ch_1_row"],
)
def test_images_gives_no_channels_last_hint_for_a_2_channel_batch(
    offline_client, shape
):
    """NxCxHxW with 2 channels, or many channels and a few rows, isn't NxHxWxC."""
    with pytest.raises(ValueError, match="Unsupported number of image channels") as e:
        offline_client.images(np.zeros(shape))
    assert "NxHxWxC" not in str(e.value) and "HxWxC" not in str(e.value)


@pytest.mark.parametrize(
    "shape, padding",
    [((1, 6, 8, 2), 1), ((1, 5, 8, 0), 2), ((1, 32, 4, 2), 1)],
    ids=["6ch_width2", "no_pixels", "32ch_width2"],
)
def test_images_never_hints_about_its_own_grid(offline_client, shape, padding):
    """The grid is images()'s own; a hint naming its shape would mislead."""
    with pytest.raises(ValueError, match="Unsupported number of image channels") as e:
        offline_client.images(np.zeros(shape), padding=padding)
    assert "HxWxC" not in str(e.value)


def test_images_still_tiles_a_chw_batch_whose_width_is_three(capture_send):
    """(N, 3, H, 3) is a valid CHW batch, not channels last."""
    batch = np.random.RandomState(3).randint(2, 256, (2, 3, 4, 3)).astype(np.uint8)
    shown = decode(capture_send(lambda v: v.images(batch, padding=0)))[1]
    assert shown.shape == (4, 6, 3)
    np.testing.assert_array_equal(shown[:, :3], batch[0].transpose(1, 2, 0))
    np.testing.assert_array_equal(shown[:, 3:], batch[1].transpose(1, 2, 0))


@pytest.mark.parametrize(
    "shape",
    [(8, 8, 3), (8, 8, 4), (16, 9, 1)],
    ids=["8ch_width3", "8ch_width4", "16ch_width1"],
)
def test_image_names_the_channel_count_of_an_ambiguous_shape(offline_client, shape):
    """A feature map can look channels last; the transpose is only offered."""
    with pytest.raises(ValueError) as error:
        offline_client.image(np.zeros(shape))
    message = str(error.value)
    assert message.startswith(
        "Unsupported number of image channels: {}.".format(shape[0])
    )
    assert "If shape {} is HxWxC".format(shape) in message


@pytest.mark.parametrize(
    "shape",
    [(0, 2, 8, 8), (0, 8, 8, 3), (0, 5, 4, 4)],
    ids=["2ch", "channels_last", "5ch"],
)
def test_images_checks_channels_before_an_empty_grid(offline_client, shape):
    with pytest.raises(ValueError, match="Unsupported number of image channels"):
        offline_client.images(np.zeros(shape))


@pytest.mark.parametrize("shape", [(0, 3, 8, 8), (0, 1, 8, 8), (0, 4, 2, 2)])
def test_images_refuses_an_empty_batch(offline_client, shape):
    with pytest.raises(ValueError, match="needs at least one image"):
        offline_client.images(np.zeros(shape))


@pytest.mark.parametrize(
    "nrow",
    [
        0,
        -1,
        2.0,
        2.5,
        float("inf"),
        True,
        None,
        "2",
        np.bool_(True),
        np.array(True),
        np.array(0),
        np.array(2.0),
        np.array([2]),
    ],
    ids=repr,
)
def test_images_refuses_a_bad_nrow(offline_client, nrow):
    with pytest.raises(ValueError, match="nrow should be a positive integer"):
        offline_client.images(np.zeros((3, 3, 4, 4)), nrow=nrow)


def nrow_grid(capture_send, nrow):
    """A grid wide enough that an int8 ``nrow`` would overflow its width."""
    batch = np.random.default_rng(0).integers(0, 256, (4, 3, 5, 70), dtype=np.uint8)
    return decode(capture_send(lambda v: v.images(batch, nrow=nrow)))[1]


@pytest.mark.parametrize(
    "nrow",
    [
        np.int64(2),
        np.int8(2),
        np.uint8(2),
        np.array(2),
        np.array(2, dtype=np.int8),
        np.array(2, dtype=np.uint8),
    ],
    ids=repr,
)
def test_images_takes_an_integer_index_nrow(capture_send, nrow):
    np.testing.assert_array_equal(
        nrow_grid(capture_send, nrow), nrow_grid(capture_send, 2)
    )


def test_images_takes_a_torch_nrow(offline_client, capture_send):
    torch = pytest.importorskip("torch")
    expected = nrow_grid(capture_send, 2)
    for nrow in (torch.tensor(2), torch.tensor(2, dtype=torch.int8)):
        np.testing.assert_array_equal(nrow_grid(capture_send, nrow), expected)
    for nrow in (torch.tensor(True), torch.tensor(2.0), torch.tensor(0)):
        with pytest.raises(ValueError, match="nrow should be a positive integer"):
            offline_client.images(np.zeros((3, 3, 4, 4)), nrow=nrow)


# ---------------------------------------------------------------- images ----


def test_images_tiles_a_batch_into_a_grid(capture_send):
    """Four 8x8 images at the default nrow land on one row, each cell padded by 2."""
    sent = capture_send(lambda v: v.images(np.zeros((4, 3, 8, 8), dtype=np.uint8)))
    _, pixels = decode(sent)
    assert pixels.shape == (8 + 4, (8 + 4) * 4, 3)


def test_images_wraps_onto_further_rows(capture_send):
    sent = capture_send(
        lambda v: v.images(np.zeros((4, 3, 4, 4), dtype=np.uint8), nrow=2)
    )
    _, pixels = decode(sent)
    assert pixels.shape == ((4 + 4) * 2, (4 + 4) * 2, 3)


def test_images_accepts_a_list_of_arrays(capture_send):
    sent = capture_send(
        lambda v: v.images([np.zeros((3, 4, 4), dtype=np.uint8)] * 2, nrow=2)
    )
    _, pixels = decode(sent)
    assert pixels.shape == (4 + 4, (4 + 4) * 2, 3)


def test_images_tiles_without_padding(capture_send):
    """Regression: the cell offset used to overrun the grid and raise on padding=0."""
    sent = capture_send(
        lambda v: v.images(np.ones((2, 3, 4, 4), dtype=np.float32), nrow=2, padding=0)
    )
    _, pixels = decode(sent)
    assert pixels.shape == (4, 8, 3)


def test_images_insets_each_tile_by_an_extra_pixel(capture_send):
    """Pinned quirk: the tile sits one pixel low and right inside its cell.

    ``padding`` is added on all four sides of the cell but the tile starts
    ``padding + 1`` into it, so the gap below and to the right of each tile is
    one pixel thinner than the gap above and to its left.
    """
    sent = capture_send(
        lambda v: v.images(np.zeros((2, 3, 4, 4), dtype=np.float32), nrow=2, padding=1)
    )
    _, pixels = decode(sent)
    assert pixels.shape == (4 + 2, (4 + 2) * 2, 3)
    assert (pixels[:2] == 255).all()  # two rows above, none below
    assert (pixels[2:, 2:6] == 0).all()
    assert (pixels[2:, 8:12] == 0).all()


def test_images_padding_colour_follows_the_input_dtype(capture_send):
    """Pinned quirk: the gaps are filled with 1.0 before the scaling branch runs.

    A float batch is scaled up so the fill becomes white; a uint8 batch takes
    the clipping branch instead, so the same fill stays at 1 — near black.
    """
    float_grid = capture_send(
        lambda v: v.images(np.full((2, 3, 2, 2), 0.8, dtype=np.float32), nrow=2)
    )
    uint8_grid = capture_send(
        lambda v: v.images(np.full((2, 3, 2, 2), 200, dtype=np.uint8), nrow=2)
    )
    assert decode(float_grid)[1][0, 0].tolist() == [255, 255, 255]
    assert decode(uint8_grid)[1][0, 0].tolist() == [1, 1, 1]


def test_images_expands_a_single_channel_batch_to_rgb(capture_send):
    sent = capture_send(lambda v: v.images(np.zeros((4, 1, 4, 4), dtype=np.uint8)))
    _, pixels = decode(sent)
    assert pixels.shape[2] == 3


def test_images_passes_a_single_image_straight_through(capture_send):
    """A 3D input is one image, so no grid is built and no padding is added."""
    sent = capture_send(lambda v: v.images(np.zeros((3, 4, 4), dtype=np.uint8)))
    _, pixels = decode(sent)
    assert pixels.shape == (4, 4, 3)


def test_images_promotes_a_grayscale_image_to_three_channels(capture_send):
    sent = capture_send(lambda v: v.images(np.zeros((4, 4), dtype=np.uint8)))
    _, pixels = decode(sent)
    assert pixels.shape == (4, 4, 3)


def _compressible(channels=3, size=128):
    """A smooth image, so a PNG level really does change the payload size.

    Random pixels are incompressible -- level 0 and level 9 come out within
    bytes of each other -- which makes noise useless for asserting that the
    dial is wired up at all.
    """
    ramp = np.linspace(0, 255, size, dtype=np.uint8)
    plane = np.broadcast_to(ramp, (size, size))
    return np.stack([plane] * channels)


def _grid_dtype(client, batch, **kwargs):
    """The dtype of the grid ``images`` hands to ``image``."""
    seen = []
    with patch.object(
        client, "image", side_effect=lambda g, *a, **k: seen.append(g.dtype)
    ):
        client.images(batch, **kwargs)
    assert len(seen) == 1
    return seen[0]


def test_images_grid_is_byte_identical_across_shapes_and_dtypes(capture_send):
    """The vectorised tile fill must place every tile where the loop did.

    The grid is built by writing one strided block per row of cells rather
    than one block per tile, which is only valid if the slots it addresses are
    exactly the old ``h_start:h_end``/``w_start:w_end`` windows. A partial last
    row, ``padding=0`` (where the extra inset pixel is dropped) and a batch
    smaller than ``nrow`` are the three ways that arithmetic can drift, so each
    is checked against the pixels the reference loop produces.
    """

    def reference(tensor, nrow, padding):
        nmaps = tensor.shape[0]
        xmaps = min(nrow, nmaps)
        ymaps = int(np.ceil(nmaps / xmaps))
        height = tensor.shape[2] + 2 * padding
        width = tensor.shape[3] + 2 * padding
        offset = padding + 1 if padding > 0 else 0
        grid = np.ones([tensor.shape[1], height * ymaps, width * xmaps])
        k = 0
        for y in range(ymaps):
            for x in range(xmaps):
                if k >= nmaps:
                    break
                h_start = y * height + offset
                w_start = x * width + offset
                grid[
                    :,
                    h_start : h_start + tensor.shape[2],
                    w_start : w_start + tensor.shape[3],
                ] = tensor[k]
                k += 1
        return grid

    rng = np.random.default_rng(0)
    batches = [
        rng.integers(0, 256, (4, 3, 6, 6), dtype=np.uint8),  # exactly one row
        rng.integers(0, 256, (10, 3, 5, 5), dtype=np.uint8),  # partial last row
        rng.integers(0, 256, (3, 3, 4, 4), dtype=np.uint8),  # fewer than nrow
        rng.integers(0, 2, (6, 3, 4, 4), dtype=np.uint8),  # uint8 that still scales
        rng.random((5, 3, 4, 4)),  # float keeps the float grid
    ]
    for tensor in batches:
        for nrow, padding in ((8, 2), (4, 1), (2, 0), (3, 3)):
            sent = capture_send(
                lambda v, t=tensor, n=nrow, p=padding: v.images(t, nrow=n, padding=p)
            )
            _, pixels = decode(sent)
            expected = reference(tensor, nrow, padding)
            # `image()` is what turns the grid into pixels, so compare through it
            through_image = capture_send(lambda v, g=expected: v.image(g))
            assert np.array_equal(pixels, decode(through_image)[1]), (
                tensor.dtype,
                tensor.shape,
                nrow,
                padding,
            )


def test_images_keeps_a_uint8_batch_in_uint8(offline_client):
    """A uint8 batch no longer widens to float64 on its way through the grid.

    The grid used to be ``np.ones(...)`` -- float64 -- which cost eight bytes a
    pixel and then took ``image()``'s float branch with its full-size
    temporaries. This is the observable half of that: the pixels are unchanged,
    so the test watches the dtype the grid is actually built with.
    """
    batch = np.full((4, 3, 4, 4), 200, dtype=np.uint8)
    assert _grid_dtype(offline_client, batch) == np.uint8


def test_images_keeps_the_float_grid_for_a_low_valued_uint8_batch(offline_client):
    """The dtype shortcut is only taken where it cannot change a pixel.

    ``image()`` stretches anything whose whole range fits in [0, 1] -- and the
    grid's fill value of 1 means a uint8 batch holding only 0s and 1s is such a
    grid. Keeping that case in float64 preserves the stretch pinned by
    ``test_images_padding_colour_follows_the_input_dtype``.
    """
    batch = np.ones((2, 3, 2, 2), dtype=np.uint8)
    assert _grid_dtype(offline_client, batch) == np.float64


def test_images_keeps_the_float_grid_when_normalize_is_requested(offline_client):
    """``opts.normalize`` is implemented only inside ``image()``'s float branch.

    A uint8 grid never reaches that branch, so taking the dtype shortcut under
    ``normalize=True`` would accept the option and silently do nothing. The
    batch here is uint8 with a maximum above 1, which is exactly what the
    shortcut is for -- so the float grid can only be coming from the option.
    """
    batch = np.full((4, 3, 4, 4), 200, dtype=np.uint8)
    assert _grid_dtype(offline_client, batch, opts={"normalize": True}) == np.float64
    assert _grid_dtype(offline_client, batch, opts={"normalize": False}) == np.uint8


def test_images_normalize_still_stretches_a_uint8_batch(capture_send):
    """And the stretch itself reaches the pixels, not just the grid dtype.

    A batch spanning only part of [0, 255] is min-max scaled onto the whole
    range, so the decoded grid has to reach both ends; without the option it
    keeps the input's own, narrower range.
    """
    batch = np.full((4, 3, 4, 4), 200, dtype=np.uint8)
    batch[:, :, 0, 0] = 40
    stretched = decode(
        capture_send(lambda v: v.images(batch, opts={"normalize": True}))
    )[1]
    plain = decode(capture_send(lambda v: v.images(batch)))[1]
    assert (stretched.min(), stretched.max()) == (0, 255)
    assert (plain.min(), plain.max()) == (1, 200)


def test_images_forwards_the_compress_level(capture_send):
    """``images`` hands its opts to ``image``, so the PNG dial reaches the grid."""
    batch = np.stack([_compressible(size=32)] * 4)
    fast = capture_send(lambda v: v.images(batch, opts=dict(compresslevel=0)))
    small = capture_send(lambda v: v.images(batch, opts=dict(compresslevel=9)))
    assert len(content(fast)["src"]) > len(content(small)["src"])
    assert np.array_equal(decode(fast)[1], decode(small)[1])


def test_image_compress_level_changes_the_payload_not_the_pixels(capture_send):
    """``opts.compresslevel`` is a speed/size dial, so PNG stays lossless.

    Level 0 stores the image uncompressed and level 9 spends the most time on
    it, which is visible as a payload-size ordering; the decoded pixels have to
    be identical either way, since a lossy level would be a silent data change.
    """
    img = _compressible()
    stored = capture_send(lambda v: v.image(img, opts=dict(compresslevel=0)))
    packed = capture_send(lambda v: v.image(img, opts=dict(compresslevel=9)))
    assert len(content(stored)["src"]) > len(content(packed)["src"])
    assert np.array_equal(decode(stored)[1], decode(packed)[1])
    assert decode(stored)[0] == "data:image/png;base64"


def test_image_default_compression_is_unchanged(capture_send):
    """Omitting the opt must encode exactly as before: PIL's default of 6.

    The point of exposing the level is that nobody's payload size moves unless
    they ask, so an unset opt and an explicit 6 have to produce the same bytes.
    """
    img = np.random.default_rng(1).integers(0, 256, (3, 48, 48), dtype=np.uint8)
    default = capture_send(lambda v: v.image(img))
    explicit = capture_send(lambda v: v.image(img, opts=dict(compresslevel=6)))
    assert content(default)["src"] == content(explicit)["src"]


def test_image_jpeg_quality_wins_over_a_compress_level(capture_send):
    """``compress_level`` is a PNG argument, so JPEG must not be handed one.

    Passing both used to be impossible; now it has to pick the JPEG path and
    drop the PNG dial rather than fail inside PIL.
    """
    img = np.random.default_rng(2).integers(0, 256, (3, 16, 16), dtype=np.uint8)
    sent = capture_send(
        lambda v: v.image(img, opts=dict(jpgquality=80, compresslevel=1))
    )
    assert decode(sent)[0] == "data:image/jpeg;base64"


def test_image_rgba_with_a_jpeg_quality_still_takes_the_compress_level(capture_send):
    """An RGBA image stays PNG despite a quality, so the PNG dial still applies."""
    img = _compressible(channels=4)
    stored = capture_send(
        lambda v: v.image(img, opts=dict(jpgquality=80, compresslevel=0))
    )
    packed = capture_send(
        lambda v: v.image(img, opts=dict(jpgquality=80, compresslevel=9))
    )
    assert decode(stored)[0] == "data:image/png;base64"
    assert len(content(stored)["src"]) > len(content(packed)["src"])


def test_image_heatmap_takes_a_compress_level(capture_send):
    img = _compressible()
    heatmap = np.broadcast_to(np.linspace(0, 1, 128), (128, 128))
    stored = capture_send(
        lambda v: v.image_heatmap(img, heatmap, opts=dict(compresslevel=0))
    )
    packed = capture_send(
        lambda v: v.image_heatmap(img, heatmap, opts=dict(compresslevel=9))
    )
    assert len(content(stored)["src"]) > len(content(packed)["src"])
    assert np.array_equal(decode(stored)[1], decode(packed)[1])


# --------------------------------------------------------- image_heatmap ----


def test_image_heatmap_blends_into_a_single_rgb_image(capture_send):
    """The overlay is composited in Python, so the frontend just sees an image."""
    sent = capture_send(
        lambda v: v.image_heatmap(np.zeros((4, 4), dtype=np.uint8), np.ones((4, 4)))
    )
    assert sent["endpoint"] == "events"
    assert sent["payload"]["data"][0]["type"] == "image"
    mimetype, pixels = decode(sent)
    assert mimetype == "data:image/png;base64"
    assert pixels.shape == (4, 4, 3)


def test_image_heatmap_sizes_the_pane_from_the_image(capture_send):
    sent = capture_send(
        lambda v: v.image_heatmap(np.zeros((3, 4, 5), dtype=np.uint8), np.ones((4, 5)))
    )
    assert sent["payload"]["opts"]["width"] == 5
    assert sent["payload"]["opts"]["height"] == 4


def test_image_heatmap_falls_back_to_a_blue_red_ramp_without_matplotlib(capture_send):
    """The colormap import is optional, so a missing matplotlib must not raise."""
    with patch.dict(sys.modules, {"matplotlib": None}):
        sent = capture_send(
            lambda v: v.image_heatmap(
                np.zeros((2, 2), dtype=np.uint8), np.array([[0.0, 1.0], [1.0, 0.0]])
            )
        )
    _, pixels = decode(sent)
    assert pixels.tolist() == [[[0, 0, 0], [127, 0, 0]], [[127, 0, 0], [0, 0, 0]]]


def test_image_heatmap_alpha_controls_the_blend_strength(capture_send):
    """alpha=0 leaves the base image untouched however hot the heatmap is."""
    with patch.dict(sys.modules, {"matplotlib": None}):
        sent = capture_send(
            lambda v: v.image_heatmap(
                np.full((2, 2), 200, dtype=np.uint8),
                np.ones((2, 2)),
                opts=dict(alpha=0),
            )
        )
    _, pixels = decode(sent)
    assert (pixels == 200).all()


def test_image_heatmap_rescales_a_heatmap_outside_the_unit_range(capture_send):
    """Raw activations rarely land in [0, 1], so they are min-max scaled first."""
    with patch.dict(sys.modules, {"matplotlib": None}):
        raw = capture_send(
            lambda v: v.image_heatmap(
                np.zeros((2, 2), dtype=np.uint8), np.array([[0.0, 10.0], [20.0, 30.0]])
            )
        )
        unit = capture_send(
            lambda v: v.image_heatmap(
                np.zeros((2, 2), dtype=np.uint8),
                np.array([[0.0, 1 / 3], [2 / 3, 1.0]]),
            )
        )
    assert decode(raw)[1].tolist() == decode(unit)[1].tolist()


def test_image_heatmap_replaces_non_finite_heatmap_values(capture_send):
    """NaN reads as cold and the infinities clamp, instead of poisoning the blend."""
    with patch.dict(sys.modules, {"matplotlib": None}):
        sent = capture_send(
            lambda v: v.image_heatmap(
                np.zeros((2, 2), dtype=np.uint8),
                np.array([[np.nan, np.inf], [-np.inf, 1.0]]),
            )
        )
    _, pixels = decode(sent)
    assert pixels[0, 0].tolist() == [0, 0, 0]
    assert pixels[0, 1].tolist() == pixels[1, 1].tolist()


def test_image_heatmap_encodes_as_jpeg_when_a_quality_is_given(capture_send):
    sent = capture_send(
        lambda v: v.image_heatmap(
            np.zeros((4, 4), dtype=np.uint8), np.ones((4, 4)), opts=dict(jpgquality=80)
        )
    )
    assert decode(sent)[0] == "data:image/jpeg;base64"


def test_image_heatmap_carries_the_caption(capture_send):
    sent = capture_send(
        lambda v: v.image_heatmap(
            np.zeros((4, 4), dtype=np.uint8), np.ones((4, 4)), opts=dict(caption="cam")
        )
    )
    assert content(sent)["caption"] == "cam"


def test_image_heatmap_does_not_mutate_the_callers_opts(capture_send):
    """Unlike image(), this one copies, so the width is not written back."""
    opts = {"caption": "cam"}
    capture_send(
        lambda v: v.image_heatmap(
            np.zeros((4, 4), dtype=np.uint8), np.ones((4, 4)), opts=opts
        )
    )
    assert opts == {"caption": "cam"}


@pytest.mark.parametrize(
    "args, kwargs, message",
    [
        (
            (np.zeros((2, 2), dtype=np.uint8), np.ones((3, 3))),
            {},
            r"heatmap shape \(3, 3\) does not match image \(2,2\)",
        ),
        (
            (np.zeros((5, 2, 2), dtype=np.uint8), np.ones((2, 2))),
            {},
            "img must have 1, 3, or 4 channels",
        ),
        (
            (np.zeros((2, 2, 2, 2), dtype=np.uint8), np.ones((2, 2))),
            {},
            "img must be 2D",
        ),
        (
            (np.zeros((2, 2), dtype=np.uint8), np.ones((2, 2))),
            {"opts": {"alpha": 2}},
            r"alpha must be in \[0, 1\]",
        ),
    ],
)
def test_image_heatmap_rejects_malformed_input(offline_client, args, kwargs, message):
    with pytest.raises(ValueError, match=message):
        offline_client.image_heatmap(*args, **kwargs)


# ---------------------------------------------- image_select / the slider ----


def test_image_select_updates_the_frame_without_resending_it(capture_send):
    sent = capture_send(lambda v: v.image_select("w1", 3))
    assert sent["endpoint"] == "update"
    assert sent["payload"]["win"] == "w1"
    assert sent["payload"]["data"] == [{"type": "image_update_selected", "selected": 3}]


def test_image_select_passes_the_environment_through(capture_send):
    sent = capture_send(lambda v: v.image_select("w1", 0, env="e1"))
    assert sent["payload"]["eid"] == "e1"


@requires_assertions
@pytest.mark.parametrize(
    "args, message",
    [
        ((None, 1), "Must specify a window"),
        (("w1", 1.5), "selected must be an integer"),
        (("w1", "1"), "selected must be an integer"),
    ],
)
def test_image_select_rejects_malformed_input(offline_client, args, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.image_select(*args)


def test_update_image_slider_passes_the_environment_through(capture_send):
    """Index coercion is covered in unit/image_slider.py; this is the routing."""
    sent = capture_send(lambda v: v.update_image_slider("w1", 2, env="e1"))
    assert sent["endpoint"] == "update"
    assert sent["payload"]["eid"] == "e1"


@requires_assertions
def test_update_image_slider_requires_a_window(offline_client):
    with pytest.raises(AssertionError, match="requires a window id"):
        offline_client.update_image_slider(None, 1)


# ----------------------------------------------------------------- audio ----


def test_audio_is_sent_as_a_text_pane_holding_a_player(capture_send):
    sent = capture_send(lambda v: v.audio(tensor=np.zeros(16)))
    assert sent["endpoint"] == "events"
    assert sent["payload"]["data"][0]["type"] == "text"
    assert "<audio controls>" in content(sent)


def test_audio_encodes_a_tensor_as_wav(capture_send):
    sent = capture_send(lambda v: v.audio(tensor=np.sin(np.linspace(0, 1, 64))))
    assert 'type="audio/wav"' in content(sent)
    assert "data:audio/wav;base64," in content(sent)


def test_audio_defaults_the_sample_frequency_and_pane_size(capture_send):
    sent = capture_send(lambda v: v.audio(tensor=np.zeros(16)))
    assert sent["payload"]["opts"]["sample_frequency"] == 44100
    assert sent["payload"]["opts"]["height"] == 80
    assert sent["payload"]["opts"]["width"] == 330


def test_audio_survives_an_all_zero_waveform(capture_send):
    """Normalizing silence would divide by its zero maximum, so it is skipped."""
    sent = capture_send(lambda v: v.audio(tensor=np.zeros(16)))
    assert "data:audio/wav;base64," in content(sent)


def test_audio_accepts_a_stereo_tensor(capture_send):
    sent = capture_send(lambda v: v.audio(tensor=np.zeros((16, 2))))
    assert "<audio controls>" in content(sent)


def _wav(sent):
    """Decode the WAV visdom embedded in the pane."""
    import base64
    import io
    import re

    import scipy.io.wavfile

    data = re.search(r"base64,([^\"]+)", content(sent)).group(1)
    return scipy.io.wavfile.read(io.BytesIO(base64.b64decode(data)))[1]


def _expected_wav(samples):
    """What audio() writes for (N,) or (N, 2) samples: scaled to int16."""
    return np.int16(samples / np.max(np.abs(samples)) * 32767)


@pytest.mark.parametrize("shape", [(1, 64), (64, 1)], ids=["1xN", "Nx1"])
def test_audio_plays_a_single_row_or_column_as_mono(capture_send, shape):
    wave = np.sin(np.linspace(0, 6, 64))
    sent = capture_send(lambda v: v.audio(tensor=wave.reshape(shape)))
    np.testing.assert_array_equal(_wav(sent), _expected_wav(wave))


def test_audio_accepts_channels_first_stereo(capture_send):
    """torchaudio and librosa return (2, N); each row stays its own channel."""
    left = np.sin(np.linspace(0, 6, 64))
    right = 0.5 * np.cos(np.linspace(0, 6, 64))
    sent = capture_send(lambda v: v.audio(tensor=np.stack([left, right])))
    np.testing.assert_array_equal(
        _wav(sent), _expected_wav(np.stack([left, right], axis=1))
    )


def test_audio_channels_first_matches_channels_last(capture_send):
    stereo = np.random.RandomState(0).rand(64, 2) - 0.5
    first = capture_send(lambda v: v.audio(tensor=stereo.T.copy()))
    last = capture_send(lambda v: v.audio(tensor=stereo))
    assert content(first) == content(last)


@pytest.mark.parametrize(
    "tensor, frames",
    [
        (np.array([[0.5, -0.25], [0.25, 0.75]]), [[0.5, -0.25], [0.25, 0.75]]),
        (np.array([[0.5, -0.25]]), [[0.5, -0.25]]),
        (np.array([[0.5], [-0.25]]), [[0.5, -0.25]]),
    ],
    ids=["2x2", "1x2", "2x1"],
)
def test_audio_keeps_short_stereo_as_stereo(capture_send, tensor, frames):
    """(2, 2) and (1, 2) stay (N, 2) frames as before; (2, 1) is one frame."""
    sent = capture_send(lambda v: v.audio(tensor=tensor))
    np.testing.assert_array_equal(_wav(sent), _expected_wav(np.array(frames)))


@pytest.mark.parametrize("extension", ["wav", "mp3", "ogg", "flac"])
def test_audio_maps_the_file_extension_to_a_mime_type(
    capture_send, tmp_path, extension
):
    path = tmp_path / ("clip." + extension)
    path.write_bytes(b"not really audio")
    sent = capture_send(lambda v: v.audio(audiofile=str(path)))
    assert 'type="audio/{}"'.format(extension) in content(sent)


def test_audio_accepts_pathlib_path(capture_send, tmp_path):
    path = tmp_path / "clip.wav"
    path.write_bytes(b"RIFF....WAVE")
    sent = capture_send(lambda v: v.audio(audiofile=path))
    assert 'type="audio/wav"' in content(sent)


class _BytesPath:
    def __init__(self, path):
        self._path = os.fsencode(path)

    def __fspath__(self):
        return self._path


def test_audio_accepts_bytes_pathlike(capture_send, tmp_path):
    path = tmp_path / "clip.wav"
    path.write_bytes(b"RIFF....WAVE")
    sent = capture_send(lambda v: v.audio(audiofile=_BytesPath(path)))
    assert 'type="audio/wav"' in content(sent)


def test_audio_accepts_non_ascii_path(capture_send, tmp_path):
    path = tmp_path / "café_音频_test.wav"
    path.write_bytes(b"RIFF....WAVE")
    sent = capture_send(lambda v: v.audio(audiofile=path))
    assert 'type="audio/wav"' in content(sent)


def test_audio_escapes_the_caption(capture_send):
    """The caption is interpolated into markup, so it has to be escaped."""
    sent = capture_send(
        lambda v: v.audio(tensor=np.zeros(16), opts=dict(caption="a & <b>"))
    )
    assert "<p>a &amp; &lt;b&gt;</p>" in content(sent)


@requires_assertions
def test_audio_rejects_an_unknown_file_type(offline_client, tmp_path):
    path = tmp_path / "clip.xyz"
    path.write_bytes(b"x")
    with pytest.raises(AssertionError, match="unknown audio type: xyz"):
        offline_client.audio(audiofile=str(path))


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({}, "should specify audio tensor or file"),
        (dict(tensor=np.zeros((3, 3))), "tensor should be 1D vector or 2D matrix"),
        (dict(tensor=np.zeros((6, 100))), "tensor should be 1D vector or 2D matrix"),
        (dict(tensor=np.array([])), "audio tensor must not be empty"),
        (dict(tensor=np.zeros((0, 2))), "audio tensor must not be empty"),
        (dict(tensor=np.zeros((2, 0))), "audio tensor must not be empty"),
    ],
)
def test_audio_rejects_malformed_input(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.audio(**kwargs)


def _wav_rate(sent):
    """The sample rate in the header of the WAV that audio() embedded."""
    import re

    import scipy.io.wavfile

    data = re.search(r"base64,([^\"]+)", content(sent)).group(1)
    return scipy.io.wavfile.read(io.BytesIO(base64.b64decode(data)))[0]


@pytest.mark.parametrize(
    "rate",
    [16000, 16e3, 22050.0, np.float32(16000), np.int64(8000), np.array(16000)],
)
def test_audio_accepts_a_whole_number_sample_rate(capture_send, rate):
    """16e3 or a rate read from a config is a float, which used to crash."""
    sent = capture_send(
        lambda v: v.audio(tensor=np.sin(np.arange(64)), opts={"sample_frequency": rate})
    )
    assert _wav_rate(sent) == int(rate)
    assert type(sent["payload"]["opts"]["sample_frequency"]) is int


@pytest.mark.parametrize("make", ["int", "float", "one_element"])
def test_audio_accepts_a_sample_rate_tensor(capture_send, make):
    """torch.tensor(16000) worked before; float and 1-element tensors too now."""
    torch = pytest.importorskip("torch")
    rate = {
        "int": torch.tensor(16000),
        "float": torch.tensor(16000.0),
        "one_element": torch.tensor([16000]),
    }[make]
    sent = capture_send(
        lambda v: v.audio(tensor=np.sin(np.arange(64)), opts={"sample_frequency": rate})
    )
    assert _wav_rate(sent) == 16000
    assert type(sent["payload"]["opts"]["sample_frequency"]) is int


@pytest.mark.parametrize(
    "rate",
    [22050.5, 0, -16000, 2**32, 10**400, float("nan"), float("inf"), True, "16000"],
    ids=[
        "fraction",
        "zero",
        "negative",
        "2**32",
        "huge_int",
        "nan",
        "inf",
        "bool",
        "str",
    ],
)
def test_audio_rejects_an_invalid_sample_rate(offline_client, rate):
    with pytest.raises(ValueError, match="positive whole number"):
        offline_client.audio(
            tensor=np.sin(np.arange(64)), opts={"sample_frequency": rate}
        )


@pytest.mark.parametrize(
    "wave, limit",
    [
        (np.sin(np.arange(64)), 2**31 - 1),
        (np.sin(np.arange(128)).reshape(64, 2), 2**30 - 1),
        (np.array([[0.5, -0.5]]), 2**30 - 1),
        (np.sin(np.arange(128)).reshape(2, 64), 2**30 - 1),
        (np.sin(np.arange(64)).reshape(1, 64), 2**31 - 1),
    ],
    ids=["mono", "stereo", "one_stereo_frame", "channels_first", "one_channel_first"],
)
def test_audio_sample_rate_limit_counts_the_channels(capture_send, wave, limit):
    """Bytes per second (rate * channels * 2) must fit the 32-bit header too."""
    sent = capture_send(
        lambda v: v.audio(tensor=wave, opts={"sample_frequency": limit})
    )
    assert _wav_rate(sent) == limit
    with pytest.raises(ValueError, match="up to {}".format(limit)):
        capture_send(
            lambda v: v.audio(tensor=wave, opts={"sample_frequency": limit + 1})
        )


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({}, "should specify audio tensor or file"),
        (dict(tensor=np.zeros((3, 3))), "tensor should be 1D vector or 2D matrix"),
        (dict(tensor=np.zeros((3, 64))), "tensor should be 1D vector or 2D matrix"),
        (dict(tensor=np.zeros((4, 2, 2))), "tensor should be 1D vector or 2D matrix"),
    ],
    ids=["nothing", "three_columns", "three_channels_first", "3d"],
)
def test_audio_checks_the_tensor_before_the_sample_rate(
    offline_client, kwargs, message
):
    """A malformed tensor is reported as such, not as a bad sample rate."""
    with pytest.raises(AssertionError, match=message):
        offline_client.audio(opts={"sample_frequency": 0}, **kwargs)


@pytest.fixture
def clip(tmp_path):
    path = tmp_path / "clip.mp3"
    path.write_bytes(b"not really audio")
    return str(path)


@pytest.mark.parametrize(
    "rate",
    [16000, 48000.0, 22050.5, 0, -16000, "16000"],
    ids=["int", "float", "fraction", "zero", "negative", "str"],
)
def test_audio_passes_a_file_sample_rate_through(capture_send, clip, rate):
    """A file plays at its own rate, so the option is sent as it was given."""
    sent = capture_send(
        lambda v: v.audio(audiofile=clip, opts={"sample_frequency": rate})
    )
    assert sent["payload"]["opts"]["sample_frequency"] == rate
    assert type(sent["payload"]["opts"]["sample_frequency"]) is type(rate)


def test_audio_keeps_the_default_sample_rate_for_a_file(capture_send, clip):
    sent = capture_send(lambda v: v.audio(audiofile=clip))
    assert sent["payload"]["opts"]["sample_frequency"] == 44100


@pytest.mark.parametrize(
    "opts",
    [{}, {"sample_frequency": 16e3}, {"sample_frequency": 8000, "caption": "a"}],
    ids=["empty", "float_rate", "rate_and_caption"],
)
@pytest.mark.parametrize("source", ["tensor", "file"])
def test_audio_leaves_the_callers_opts_alone(capture_send, clip, opts, source):
    """The rate, height and width are set on a copy, not on the caller's dict."""
    opts, before = dict(opts), dict(opts)  # parametrize shares its dicts
    if source == "tensor":
        capture_send(lambda v: v.audio(tensor=np.sin(np.arange(64)), opts=opts))
    else:
        capture_send(lambda v: v.audio(audiofile=clip, opts=opts))
    assert opts == before
    assert all(type(opts[k]) is type(before[k]) for k in before)


# ----------------------------------------------------------------- video ----


def test_video_is_sent_as_a_text_pane_holding_a_player(capture_send, tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"not really video")
    sent = capture_send(lambda v: v.video(videofile=str(path)))
    assert sent["payload"]["data"][0]["type"] == "text"
    assert "<video controls" in content(sent)
    assert "data:video/mp4;base64," in content(sent)


def test_video_accepts_pathlib_path(capture_send, tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"not really video")
    sent = capture_send(lambda v: v.video(videofile=path))
    assert 'type="video/mp4"' in content(sent)


def test_video_accepts_bytes_pathlike(capture_send, tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"not really video")
    sent = capture_send(lambda v: v.video(videofile=_BytesPath(path)))
    assert 'type="video/mp4"' in content(sent)


def test_video_accepts_non_ascii_path(capture_send, tmp_path):
    path = tmp_path / "vidéo_café_動画.mp4"
    path.write_bytes(b"not really video")
    sent = capture_send(lambda v: v.video(videofile=path))
    assert 'type="video/mp4"' in content(sent)


@pytest.mark.parametrize(
    "extension, mimetype",
    [("mp4", "mp4"), ("ogv", "ogg"), ("avi", "avi"), ("webm", "webm")],
)
def test_video_maps_the_file_extension_to_a_mime_type(
    capture_send, tmp_path, extension, mimetype
):
    path = tmp_path / ("clip." + extension)
    path.write_bytes(b"x")
    sent = capture_send(lambda v: v.video(videofile=str(path)))
    assert 'type="video/{}"'.format(mimetype) in content(sent)


def test_video_defaults_to_a_passive_player(capture_send, tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"x")
    sent = capture_send(lambda v: v.video(videofile=str(path)))
    assert "<video controls >" in content(sent)
    assert sent["payload"]["opts"]["fps"] == 25
    assert sent["payload"]["opts"]["loop"] is False
    assert sent["payload"]["opts"]["autoplay"] is False


def test_video_turns_the_playback_opts_into_tag_flags(capture_send, tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"x")
    sent = capture_send(
        lambda v: v.video(videofile=str(path), opts=dict(autoplay=True, loop=True))
    )
    assert "<video controls autoplay loop>" in content(sent)


def test_video_escapes_the_caption(capture_send, tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"x")
    sent = capture_send(
        lambda v: v.video(videofile=str(path), opts=dict(caption="a & <b>"))
    )
    assert "<p>a &amp; &lt;b&gt;</p>" in content(sent)


@requires_assertions
def test_video_rejects_an_unknown_file_type(offline_client, tmp_path):
    path = tmp_path / "clip.xyz"
    path.write_bytes(b"x")
    with pytest.raises(AssertionError, match="unknown video type: xyz"):
        offline_client.video(videofile=str(path))


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({}, "should specify video tensor or file"),
        (dict(tensor=np.zeros((2, 2, 2))), "video should be in 4D tensor"),
        (
            dict(tensor=np.zeros((2, 2, 2, 3)), dim="XYZ"),
            "dimension argument should be LxHxWxC or LxCxHxW",
        ),
    ],
)
def test_video_rejects_malformed_input(offline_client, kwargs, message):
    """The shape checks run before the deferred PyAV import, so no encoder is needed."""
    with pytest.raises(AssertionError, match=message):
        offline_client.video(**kwargs)


# ------------------------------------------------------------------- svg ----


def test_svg_is_sent_as_a_text_pane(capture_send):
    sent = capture_send(lambda v: v.svg(svgstr="<svg width='1'><rect/></svg>"))
    assert sent["endpoint"] == "events"
    assert sent["payload"]["data"][0]["type"] == "text"
    assert content(sent) == "<svg width='1'><rect/></svg>"


def test_svg_extracts_the_markup_from_its_surroundings(capture_send):
    """An XML prologue or a trailing newline must not reach the pane."""
    sent = capture_send(
        lambda v: v.svg(svgstr="<?xml version='1.0'?><svg a='1'><g/></svg>\n")
    )
    assert content(sent) == "<svg a='1'><g/></svg>"


def test_svg_reads_a_file(capture_send, tmp_path):
    path = tmp_path / "drawing.svg"
    path.write_text("<svg width='2'><rect/></svg>")
    sent = capture_send(lambda v: v.svg(svgfile=str(path)))
    assert content(sent) == "<svg width='2'><rect/></svg>"


class _RawPath:
    """A minimal os.PathLike that is not a pathlib.Path."""

    def __init__(self, value):
        self._value = value

    def __fspath__(self):
        return self._value


@pytest.mark.parametrize(
    "wrap",
    [lambda p: p, lambda p: _RawPath(str(p)), lambda p: os.fsencode(str(p))],
    ids=["pathlib", "pathlike", "bytes"],
)
def test_svg_reads_pathlike_and_bytes_paths(capture_send, tmp_path, wrap):
    """svg() normalizes every os.PathLike shape, not just str filenames."""
    path = tmp_path / "drawing.svg"
    path.write_text("<svg width='2'><rect/></svg>")
    sent = capture_send(lambda v: v.svg(svgfile=wrap(path)))
    assert content(sent) == "<svg width='2'><rect/></svg>"


@pytest.mark.parametrize("text", ["line one\nline two", "研究 café", r"literal \n path"])
def test_svg_file_preserves_text(capture_send, tmp_path, text):
    """File input must produce the same SVG text as the string API."""
    markup = "<svg width='2'>\n<text>{}</text>\n</svg>".format(text)
    path = tmp_path / "drawing.svg"
    path.write_bytes((markup + "\n").encode("utf-8"))
    sent = capture_send(lambda v: v.svg(svgfile=str(path)))
    assert content(sent) == markup


def test_svg_passes_opts_through(capture_send):
    sent = capture_send(
        lambda v: v.svg(svgstr="<svg a='1'><g/></svg>", opts=dict(title="diagram"))
    )
    assert sent["payload"]["opts"]["title"] == "diagram"


@requires_assertions
@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({}, "should specify SVG string or filename"),
        (dict(svgstr="no markup here"), "could not parse SVG string"),
    ],
)
def test_svg_rejects_malformed_input(offline_client, kwargs, message):
    with pytest.raises(AssertionError, match=message):
        offline_client.svg(**kwargs)


def test_histogram_boolean_range_keeps_float_endpoints(capture_send):
    with pytest.warns(RuntimeWarning, match="Converting input from bool"):
        sent = capture_send(
            lambda viz: viz.histogram(np.array([False, True]), opts={"numbins": 3})
        )
    assert sent["payload"]["data"][0]["y"] == [1, 0, 1]


# -------------------------------------------------------- plotly export ----


class _RecordingFigure:
    """A stand-in for a Plotly figure that records what write_image received."""

    def __init__(self):
        self.paths = []

    def write_image(self, filepath, **kwargs):
        self.paths.append((filepath, kwargs))


@contextlib.contextmanager
def _fake_plotly():
    """Make ``import plotly`` succeed without the optional dependency."""
    module = types.ModuleType("plotly")
    module.utils = types.SimpleNamespace(PlotlyJSONEncoder=json.JSONEncoder)
    with patch.dict(sys.modules, {"plotly": module}):
        yield module


@pytest.mark.parametrize(
    "wrap",
    [lambda p: p, lambda p: _RawPath(str(p)), lambda p: os.fsencode(str(p))],
    ids=["pathlib", "pathlike", "bytes"],
)
def test_save_plotly_figure_normalizes_paths(offline_client, tmp_path, wrap):
    """Plotly only accepts str, so path-like inputs must be decoded first."""
    figure = _RecordingFigure()
    expected = str(tmp_path / "plot.png")
    with _fake_plotly():
        offline_client.save_plotly_figure(
            figure, wrap(tmp_path / "plot.png"), width=300
        )
    assert figure.paths == [(expected, {"width": 300})]


def test_save_plotly_figure_leaves_file_objects_untouched(offline_client):
    """A stream is a valid write_image target and must not be path-decoded."""
    figure = _RecordingFigure()
    sink = io.BytesIO()
    with _fake_plotly():
        offline_client.save_plotly_figure(figure, sink)
    assert figure.paths == [(sink, {})]


def test_plotlyplot_forwards_a_pathlike_save_path(
    offline_client, capture_send, tmp_path, monkeypatch
):
    recorded = {}
    monkeypatch.setattr(
        offline_client,
        "save_plotly_figure",
        lambda figure, filepath, **kwargs: recorded.update(
            filepath=filepath, kwargs=kwargs
        ),
    )
    save_path = _RawPath(str(tmp_path / "plot.png"))
    with _fake_plotly():
        capture_send(
            lambda v: v.plotlyplot(
                {"data": [], "layout": {}},
                save_path=save_path,
                save_kwargs={"width": 320},
            )
        )
    assert recorded == {"filepath": save_path, "kwargs": {"width": 320}}
