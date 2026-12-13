#!/bin/sh

mkdir -p py/visdom/static/js
mkdir -p py/visdom/static/js/mathjax/3.2.2/es5
wget "https://cdnjs.cloudflare.com/ajax/libs/mathjax/3.2.2/es5/tex-mml-svg.js" -O py/visdom/static/js/mathjax/3.2.2/es5/tex-mml-svg.js
wget https://unpkg.com/plotly.js@3.7.0/dist/plotly.min.js -O py/visdom/static/js/plotly-plotly.min.js
wget https://unpkg.com/sjcl@1.0.7/sjcl.js -O py/visdom/static/js/sjcl.js
wget https://d3js.org/d3.v3.min.js -O py/visdom/static/js/d3.v3.min.js
wget https://d3js.org/d3-selection-multi.v1.js -O py/visdom/static/js/d3-selection-multi.v1.js
wget https://unpkg.com/save-svg-as-png@1.4.17/lib/saveSvgAsPng.js -O py/visdom/static/js/saveSvgAsPng.js
wget https://unpkg.com/layout-bin-packer@1.4.0/dist/layout-bin-packer.js -O py/visdom/static/js/layout_bin_packer.js


mkdir -p py/visdom/static/css
wget https://unpkg.com/react-resizable@3.1.3/css/styles.css -O py/visdom/static/css/react-resizable-styles.css
wget https://unpkg.com/react-grid-layout@2.2.3/css/styles.css -O py/visdom/static/css/react-grid-layout-styles.css

cat py/visdom/VERSION > py/visdom/static/version.built
