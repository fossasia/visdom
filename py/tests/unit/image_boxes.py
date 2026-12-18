#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Unit tests for ``Visdom.image_boxes``.

The boxes are drawn into the image in Python, so every test decodes the
payload and checks the pixels the browser would receive.
"""

import base64
import io
import json
import re

import numpy as np
import pytest
from PIL import Image

pytestmark = pytest.mark.unit

RED = [255, 0, 0]
BLACK = [0, 0, 0]


def decode(sent):
    """Return (mimetype, pixels) for a captured image payload."""
    header, encoded = sent["payload"]["data"][0]["content"]["src"].split(",", 1)
    return header, np.asarray(Image.open(io.BytesIO(base64.b64decode(encoded))))


def black(h=20, w=20):
    return np.zeros((3, h, w), dtype=np.uint8)


def draw(capture_send, img, boxes, **kwargs):
    return decode(capture_send(lambda v: v.image_boxes(img, boxes, **kwargs)))[1]


def test_sends_a_single_png_image(capture_send):
    sent = capture_send(lambda v: v.image_boxes(black(4, 5), [[0, 0, 2, 2]]))
    assert sent["endpoint"] == "events"
    assert len(sent["payload"]["data"]) == 1
    assert sent["payload"]["data"][0]["type"] == "image"
    mimetype, pixels = decode(sent)
    assert mimetype == "data:image/png;base64"
    assert pixels.shape == (4, 5, 3)
    assert sent["payload"]["opts"]["width"] == 5
    assert sent["payload"]["opts"]["height"] == 4


def test_draws_the_outline_and_leaves_the_inside(capture_send):
    pixels = draw(
        capture_send,
        black(),
        [[5, 6, 14, 15]],
        opts=dict(colors=[255, 0, 0], line_width=1),
    )
    for y, x in [(6, 5), (6, 14), (15, 5), (15, 14), (6, 10), (10, 5)]:
        assert pixels[y, x].tolist() == RED
    for y, x in [(10, 10), (5, 5), (6, 4), (16, 14), (6, 15)]:
        assert pixels[y, x].tolist() == BLACK


def test_line_width_thickens_the_outline_inwards(capture_send):
    pixels = draw(
        capture_send,
        black(),
        [[2, 2, 17, 17]],
        opts=dict(colors=[255, 0, 0], line_width=3),
    )
    assert pixels[10, 2:5].tolist() == [RED] * 3
    assert pixels[10, 5].tolist() == BLACK
    assert pixels[10, 1].tolist() == BLACK


def test_xywh_matches_xyxy(capture_send):
    xyxy = draw(capture_send, black(), [[3, 4, 12, 16]])
    xywh = draw(capture_send, black(), [[3, 4, 9, 12]], opts=dict(box_format="xywh"))
    assert xywh.tolist() == xyxy.tolist()


def test_sides_past_the_edge_are_not_drawn(capture_send):
    """Only the right side is inside, so no fake side appears on the border."""
    pixels = draw(
        capture_send,
        black(),
        [[-5, -5, 10, 30]],
        opts=dict(colors=[255, 0, 0], line_width=1),
    )
    assert (pixels[:, 10] == RED).all()
    assert not np.delete(pixels, 10, axis=1).any()


def test_a_side_just_past_the_edge_shows_its_inner_part(capture_send):
    """A thick side half outside the image is drawn as far as it reaches in."""
    pixels = draw(
        capture_send,
        black(),
        [[2, 2, 21, 18]],
        opts=dict(colors=[255, 0, 0], line_width=4),
    )
    assert (pixels[10, 18:20] == RED).all()
    assert not pixels[10, 6:18].any()


def test_a_thick_line_does_not_spill_past_a_small_box(capture_send):
    """PIL draws outlines inwards, so a thin box must not grow outwards."""
    pixels = draw(
        capture_send,
        black(),
        [[10, 5, 11, 15]],
        opts=dict(colors=[255, 0, 0], line_width=6),
    )
    assert (pixels[5:16, 10:12] == RED).all()
    pixels = pixels.copy()
    pixels[5:16, 10:12] = 0
    assert not pixels.any()


def test_tag_stays_in_the_image_for_a_box_past_the_top_left(capture_send):
    plain = draw(capture_send, black(40, 40), [[-30, -30, 30, 30]])
    tagged = draw(capture_send, black(40, 40), [[-30, -30, 30, 30]], labels=["cat"])
    assert (tagged != plain).any(axis=2)[0:8, 0:12].any()


def test_a_box_fully_outside_is_skipped(capture_send):
    pixels = draw(
        capture_send,
        black(),
        [[25, 2, 30, 8], [-9, -9, -1, -1]],
        labels=["a", "b"],
    )
    assert not pixels.any()


def test_no_boxes_sends_the_image_unchanged(capture_send):
    img = np.random.RandomState(0).randint(0, 256, (3, 6, 7)).astype(np.uint8)
    for boxes in ([], np.zeros((0, 4))):
        pixels = draw(capture_send, img, boxes)
        assert pixels.tolist() == np.transpose(img, (1, 2, 0)).tolist()


def test_score_threshold_hides_low_scoring_boxes(capture_send):
    pixels = draw(
        capture_send,
        black(40, 80),
        [[2, 20, 10, 30], [50, 20, 60, 30]],
        scores=[0.2, 0.8],
        opts=dict(score_threshold=0.5),
    )
    assert not pixels[:, :40].any()
    assert pixels[:, 40:].any()


def test_score_threshold_keeps_a_score_equal_to_it(capture_send):
    pixels = draw(
        capture_send,
        black(),
        [[2, 10, 10, 18]],
        scores=[0.5],
        opts=dict(score_threshold=0.5),
    )
    assert pixels.any()


def test_same_label_same_color_and_new_label_new_color(capture_send):
    pixels = draw(
        capture_send,
        black(40, 40),
        [[2, 2, 10, 10], [20, 2, 30, 10], [2, 20, 10, 30]],
        labels=["", "", "dog"],
        opts=dict(line_width=1),
    )
    assert pixels[5, 2].tolist() == pixels[5, 20].tolist()
    assert pixels[25, 2].tolist() != pixels[5, 2].tolist()
    assert pixels[25, 2].any() and pixels[5, 2].any()


def test_label_tag_sits_above_the_box(capture_send):
    plain = draw(capture_send, black(40, 40), [[5, 20, 35, 35]])
    tagged = draw(capture_send, black(40, 40), [[5, 20, 35, 35]], labels=["cat"])
    assert not plain[:20].any()
    assert tagged[:20].any()
    assert tagged[20:].tolist() == plain[20:].tolist()


def test_label_tag_moves_inside_a_box_on_the_top_edge(capture_send):
    plain = draw(capture_send, black(40, 40), [[5, 0, 35, 35]])
    tagged = draw(capture_send, black(40, 40), [[5, 0, 35, 35]], scores=[0.9])
    assert (tagged != plain).any(axis=2)[2:8, 7:20].any()


def test_score_alone_is_written_as_a_tag(capture_send):
    plain = draw(capture_send, black(40, 40), [[5, 20, 35, 35]])
    scored = draw(capture_send, black(40, 40), [[5, 20, 35, 35]], scores=[0.5])
    assert scored[:20].any() and not plain[:20].any()


def test_grayscale_is_drawn_in_color(capture_send):
    pixels = draw(
        capture_send,
        np.zeros((10, 10), dtype=np.uint8),
        [[1, 1, 8, 8]],
        opts=dict(colors=[255, 0, 0], line_width=1),
    )
    assert pixels.shape == (10, 10, 3)
    assert pixels[1, 4].tolist() == RED


def test_rgba_keeps_its_alpha_and_stays_png(capture_send):
    img = np.zeros((4, 10, 10), dtype=np.uint8)
    img[3] = 100
    sent = capture_send(
        lambda v: v.image_boxes(
            img, [[1, 1, 8, 8]], opts=dict(colors=[255, 0, 0], jpgquality=80)
        )
    )
    mimetype, pixels = decode(sent)
    assert mimetype == "data:image/png;base64"
    assert pixels.shape == (10, 10, 4)
    assert pixels[1, 4].tolist() == [255, 0, 0, 255]
    assert pixels[5, 5].tolist() == [0, 0, 0, 100]


def test_jpgquality_sends_a_jpeg(capture_send):
    sent = capture_send(
        lambda v: v.image_boxes(black(), [[1, 1, 8, 8]], opts=dict(jpgquality=80))
    )
    assert decode(sent)[0] == "data:image/jpeg;base64"


def test_float_image_follows_the_image_range_rules(capture_send):
    img = np.full((3, 10, 10), 0.5, dtype=np.float32)
    pixels = draw(capture_send, img, [])
    assert set(np.unique(pixels)) == {127}


def test_integer_image_is_treated_like_image_heatmap(capture_send):
    img = np.full((3, 4, 4), 300, dtype=np.int64)
    assert set(np.unique(draw(capture_send, img, []))) == {255}


def test_caption_is_carried(capture_send):
    sent = capture_send(
        lambda v: v.image_boxes(black(), [], opts=dict(caption="detections"))
    )
    assert sent["payload"]["data"][0]["content"]["caption"] == "detections"


def test_colors_are_not_sent_and_opts_stay_json(capture_send):
    opts = dict(colors=np.array([[255, 0, 0]]), box_format="xyxy")
    sent = capture_send(lambda v: v.image_boxes(black(), [[1, 1, 5, 5]], opts=opts))
    assert "colors" not in sent["payload"]["opts"]
    json.dumps(sent["payload"]["opts"])
    assert "colors" in opts


def test_per_box_colors(capture_send):
    pixels = draw(
        capture_send,
        black(20, 40),
        [[1, 1, 10, 10], [20, 1, 30, 10]],
        opts=dict(colors=[[255, 0, 0], [0, 255, 0]], line_width=1),
    )
    assert pixels[5, 1].tolist() == RED
    assert pixels[5, 20].tolist() == [0, 255, 0]


def test_labels_accept_numpy_and_bytes(capture_send):
    as_str = draw(capture_send, black(40, 40), [[5, 20, 35, 35]], labels=["cat"])
    for labels in (np.array(["cat"]), [b"cat"]):
        assert (
            draw(capture_send, black(40, 40), [[5, 20, 35, 35]], labels=labels).tolist()
            == as_str.tolist()
        )


def test_torch_tensors_are_accepted(capture_send):
    torch = pytest.importorskip("torch")
    from_numpy = draw(
        capture_send, black(), [[2, 2, 12, 12]], scores=[0.7], labels=["a"]
    )
    from_torch = draw(
        capture_send,
        torch.zeros(3, 20, 20, dtype=torch.uint8),
        torch.tensor([[2.0, 2.0, 12.0, 12.0]]),
        scores=torch.tensor([0.7]),
        labels=["a"],
    )
    assert from_torch.tolist() == from_numpy.tolist()


def test_huge_xywh_size_is_clipped_not_an_error(capture_send):
    pixels = draw(
        capture_send,
        black(),
        [[2, 2, 1e308, 1e308]],
        opts=dict(box_format="xywh", colors=[255, 0, 0], line_width=1),
    )
    assert (pixels[2:, 2] == RED).all() and (pixels[2, 2:] == RED).all()
    assert not pixels[3:, 3:].any()


def tag_height(pixels, x=5):
    """Rows above the box (top at y=200) that the tag colored at column x."""
    return int(pixels[:200, x].any(axis=1).sum())


def test_label_text_grows_with_the_image(capture_send):
    def height(size):
        img = np.zeros((3, size, size), dtype=np.uint8)
        pixels = draw(capture_send, img, [[5, 200, size - 5, size - 5]], labels=["Ag"])
        return tag_height(pixels)

    assert height(320) < height(960)


def test_font_size_sets_the_label_size(capture_send):
    img = np.zeros((3, 400, 400), dtype=np.uint8)

    def height(font_size):
        pixels = draw(
            capture_send,
            img,
            [[5, 200, 395, 395]],
            labels=["Ag"],
            opts=dict(font_size=font_size),
        )
        return tag_height(pixels)

    assert height(10) < height(20) < height(40)


def test_falls_back_to_the_fixed_font_on_old_pillow(capture_send, monkeypatch):
    """Pillow < 10.1 has no size argument; labels still render."""
    from PIL import ImageFont

    real = ImageFont.load_default

    def old_load_default(**kwargs):
        if kwargs:
            raise TypeError("load_default() got an unexpected keyword argument")
        return real()

    monkeypatch.setattr(ImageFont, "load_default", old_load_default)
    plain = draw(capture_send, black(40, 40), [[5, 20, 35, 35]])
    tagged = draw(capture_send, black(40, 40), [[5, 20, 35, 35]], labels=["cat"])
    assert tagged[:20].any() and not plain[:20].any()


@pytest.mark.parametrize(
    "img, boxes, kwargs, message",
    [
        (black(), [1, 2, 3, 4], {}, "boxes must be Nx4"),
        (black(), [[1, 2, 3]], {}, "boxes must be Nx4"),
        (black(), [[1, 2, np.nan, 4]], {}, "finite"),
        (black(), [[1, 2, np.inf, 4]], {}, "finite"),
        (black(), [[5, 5, 2, 8]], {}, "x2 >= x1"),
        (black(), [[1, 1, -2, 3]], {"opts": {"box_format": "xywh"}}, ">= 0"),
        (black(), [[1, 1, 2, 3]], {"opts": {"box_format": "cxcywh"}}, "box_format"),
        (black(), [[1, 1, 2, 3]], {"labels": ["a", "b"]}, "labels has 2"),
        (black(), [[1, 1, 2, 3]], {"labels": "a"}, "1D sequence"),
        (black(), [[1, 1, 2, 3]], {"labels": [["a"]]}, "1D sequence"),
        (black(), [[1, 1, 2, 3]], {"scores": [0.1, 0.2]}, "scores must have"),
        (black(), [[1, 1, 2, 3]], {"scores": [np.nan]}, "finite"),
        (black(), [[1, 1, 2, 3]], {"opts": {"score_threshold": 0.5}}, "needs scores"),
        (
            black(),
            [[1, 1, 2, 3]],
            {"scores": [0.1], "opts": {"score_threshold": float("nan")}},
            "finite number",
        ),
        (black(), [[1, 1, 2, 3]], {"opts": {"colors": [1, 2]}}, "colors must have"),
        (black(), [[1, 1, 2, 3]], {"opts": {"colors": [256, 0, 0]}}, "[0, 255]"),
        (black(), [[1, 1, 2, 3]], {"opts": {"colors": [0.5, 0, 0]}}, "[0, 255]"),
        (black(), [[1, 1, 2, 3]], {"opts": {"colors": ["r", "g", "b"]}}, "[0, 255]"),
        (black(), [[1, 1, 2, 3]], {"opts": {"line_width": 0}}, "line_width"),
        (black(), [[1, 1, 2, 3]], {"opts": {"line_width": 1.5}}, "line_width"),
        (black(), [[1, 1, 2, 3]], {"opts": {"line_width": True}}, "line_width"),
        (black(), [[1, 1, 2, 3]], {"opts": {"font_size": 0}}, "font_size"),
        (black(), [[1, 1, 2, 3]], {"opts": {"font_size": 12.5}}, "font_size"),
        (black(), [[1, 1, 2, 3]], {"opts": {"font_size": True}}, "font_size"),
        (np.zeros((2, 5, 5), np.uint8), [], {}, "C in (1, 3, 4)"),
        (np.zeros((3, 3, 5, 5), np.uint8), [], {}, "C in (1, 3, 4)"),
        (np.zeros((3, 0, 5), np.uint8), [], {}, "must not be empty"),
    ],
)
def test_rejects_bad_input(capture_send, img, boxes, kwargs, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        capture_send(lambda v: v.image_boxes(img, boxes, **kwargs))
