import numpy as np


# image compare demo
# Creates solid-color images with matching titles in two sibling environments
# so that opening both at once produces an image_compare pane.
def image_compare_basic(viz, env, args):
    red = np.zeros((3, 100, 100), dtype=np.uint8)
    red[0, :, :] = 200

    blue = np.zeros((3, 100, 100), dtype=np.uint8)
    blue[2, :, :] = 200

    viz.image(
        red,
        env=env,
        opts={
            "title": "CompareTest",
            "caption": "Image A",
        },
    )
    viz.image(
        blue,
        env=env + "_compare",
        opts={
            "title": "CompareTest",
            "caption": "Image B",
        },
    )


# compare a png in one env with a jpeg in another
def image_compare_mixed_formats(viz, env, args):
    img = np.random.rand(3, 64, 64)
    viz.image(img, env=env, opts={"title": "CompareMixed"})
    viz.image(
        img, env=env + "_compare", opts={"title": "CompareMixed", "jpgquality": 50}
    )


# image demo
def image_basic(viz, env, args):
    img_callback_win = viz.image(
        np.random.rand(3, 512, 256),
        opts={"title": "Random!", "caption": "Click me!"},
        env=env,
    )
    return img_callback_win


def image_heatmap_basic(viz, env, args):
    img = np.random.rand(3, 128, 128)
    ys, xs = np.mgrid[0:128, 0:128]
    heatmap = np.exp(-((ys - 64) ** 2 + (xs - 64) ** 2) / (2 * 20.0**2))
    return viz.image_heatmap(
        img,
        heatmap,
        opts={"title": "Heatmap overlay", "colormap": "jet", "alpha": 0.6},
        env=env,
    )


def image_boxes_basic(viz, env, args):
    ys, xs = np.mgrid[0:240, 0:320]
    img = np.stack([xs / 320, ys / 240, np.full_like(xs, 0.6, dtype=float)])
    boxes = np.array([[20, 30, 140, 200], [160, 60, 300, 180], [200, 10, 260, 50]])
    return viz.image_boxes(
        img,
        boxes,
        labels=["cat", "dog", "cat"],
        scores=[0.92, 0.81, 0.12],
        opts={"title": "Bounding boxes", "score_threshold": 0.3},
        env=env,
    )


def image_callback(viz, env, args):
    img_callback_win = image_basic(viz, env, args)
    img_coord_text = viz.text("Coords: ", env=env)

    def img_click_callback(event):
        nonlocal img_coord_text
        if event["event_type"] != "Click":
            return

        coords = "x: {}, y: {};".format(
            event["image_coord"]["x"], event["image_coord"]["y"]
        )
        img_coord_text = viz.text(coords, win=img_coord_text, append=True, env=env)

    viz.register_event_handler(img_click_callback, img_callback_win)


# image callback demo
image_color = 0


def image_callback2(viz, env, args):
    def show_color_image_window(color, win=None):
        image = np.full([3, 256, 256], color, dtype=float)
        return viz.image(
            image,
            opts=dict(title="Colors", caption="Press arrows to alter color."),
            win=win,
            env=env,
        )

    callback_image_window = show_color_image_window(image_color)

    def image_callback(event):
        global image_color
        if event["event_type"] == "KeyPress":
            if event["key"] == "ArrowRight":
                image_color = min(image_color + 0.2, 1)
            if event["key"] == "ArrowLeft":
                image_color = max(image_color - 0.2, 0)
            show_color_image_window(image_color, callback_image_window)

    viz.register_event_handler(image_callback, callback_image_window)


# image demo save as jpg
def image_save_jpeg(viz, env, args):
    viz.image(
        np.random.rand(3, 512, 256),
        opts=dict(
            title="Random image as jpg!", caption="How random as jpg.", jpgquality=50
        ),
        env=env,
    )


# image history demo
def image_history(viz, env, args):
    viz.image(
        np.random.rand(3, 512, 256),
        win="image_history",
        opts=dict(
            caption="First random", store_history=True, title="Pick your random!"
        ),
        env=env,
    )
    viz.image(
        np.random.rand(3, 512, 256),
        win="image_history",
        opts=dict(caption="Second random!", store_history=True),
        env=env,
    )


# grid of images
def image_grid(viz, env, args):
    viz.images(
        np.random.rand(20, 3, 64, 64),
        opts=dict(title="Random images", caption="How random."),
        env=env,
    )


# image slider sync demo — one slider drives two panes
def image_slider_sync(viz, env, args):
    n_frames = 4
    colors = np.linspace(0.2, 0.8, n_frames)

    win_a = None
    win_b = None
    for i, c in enumerate(colors):
        frame = np.full((3, 128, 256), c)
        win_a = viz.image(
            frame,
            win=win_a,
            opts=dict(
                title="Model A",
                caption="Frame {}".format(i),
                store_history=True,
            ),
            env=env,
        )
        win_b = viz.image(
            1.0 - frame,
            win=win_b,
            opts=dict(
                title="Model B (synced)",
                caption="Frame {}".format(i),
                store_history=True,
            ),
            env=env,
        )

    viz.update_image_slider(win_a, 0, env=env)
    viz.update_image_slider(win_b, 0, env=env)

    def on_slider_moved(event):
        if event["event_type"] != "SliderMoved":
            return
        viz.update_image_slider(win_b, event["index"], env=env)

    viz.register_event_handler(on_slider_moved, win_a)


# SVG plotting
def image_svg(viz, env, args):
    svgstr = """
    <svg height="300" width="300">
      <ellipse cx="80" cy="80" rx="50" ry="30"
       style="fill:red;stroke:purple;stroke-width:2" />
      Sorry, your browser does not support inline SVG.
    </svg>
    """
    viz.svg(svgstr=svgstr, opts=dict(title="Example of SVG Rendering"), env=env)
