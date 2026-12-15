#!/bin/sh

set -e

download_asset() (
    url="$1"
    destination="$2"

    mkdir -p "$(dirname "$destination")"

    tmp_file=$(mktemp "${destination}.tmp.XXXXXX")
    trap 'rm -f "$tmp_file"' 0
    trap 'exit 1' HUP INT TERM

    if ! wget -O "$tmp_file" "$url" || [ ! -s "$tmp_file" ]; then
        echo "Failed to download $url" >&2
        exit 1
    fi

    chmod 644 "$tmp_file"
    mv -f "$tmp_file" "$destination"
)

download_asset "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/es5/tex-mml-svg.js" \
    py/visdom/static/js/mathjax/3.2.2/es5/tex-mml-svg.js

download_asset "https://unpkg.com/plotly.js@3.7.0/dist/plotly.min.js" \
    py/visdom/static/js/plotly-plotly.min.js

download_asset "https://unpkg.com/sjcl@1.0.7/sjcl.js" \
    py/visdom/static/js/sjcl.js

download_asset "https://d3js.org/d3.v3.min.js" \
    py/visdom/static/js/d3.v3.min.js

download_asset "https://d3js.org/d3-selection-multi.v1.js" \
    py/visdom/static/js/d3-selection-multi.v1.js

download_asset "https://unpkg.com/save-svg-as-png@1.4.17/lib/saveSvgAsPng.js" \
    py/visdom/static/js/saveSvgAsPng.js

download_asset "https://unpkg.com/layout-bin-packer@1.4.0/dist/layout-bin-packer.js" \
    py/visdom/static/js/layout_bin_packer.js

download_asset "https://unpkg.com/react-resizable@3.1.3/css/styles.css" \
    py/visdom/static/css/react-resizable-styles.css

download_asset "https://unpkg.com/react-grid-layout@2.2.3/css/styles.css" \
    py/visdom/static/css/react-grid-layout-styles.css

cat py/visdom/VERSION > py/visdom/static/version.built
