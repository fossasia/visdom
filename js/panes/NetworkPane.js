/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

// ignoring errors due to statically loaded d3 and saveSvgAsPng
/* eslint-disable no-undef */

import React, { useEffect, useId, useRef, useState } from 'react';

import { showToast } from '../toasts/toastEvents';
import Pane from './Pane';
import {
  downloadJpegWithDpi,
  downloadPngWithDpi,
} from './utils/Embeddpimetadata';
import { copyLatexToClipboard } from './utils/LatexExport';
import { downloadImageAsPdf } from './utils/pdfExport';

var NetworkPane = function (props) {
  const {
    content,
    directed,
    showEdgeLabels,
    showVertexLabels,
    _width,
    _height,
  } = props;

  const containerRef = useRef(null);
  const timeoutRef = useRef(null);
  const forceRef = useRef(null);
  const [downloadError, setDownloadError] = useState(null);

  // SVG references such as url(#id) are looked up in the whole page, so ids
  // shared between panes would point into another graph.
  const paneId = useId();
  const arrowheadId = `${paneId}-arrowhead`;
  const edgepathId = (i) => `${paneId}-edgepath${i}`;

  // private events
  // --------------

  // NetworkPane always capture at 2x resolution by default (a
  // legacy behavior predating the DPI dropdown), unlike PlotPane/
  // EmbeddingsPane whose no-dpi-given default is a true native 1x. This
  // constant is the single source of truth for that: both the capture
  // scale AND the embedded DPI tag are derived from it, so they can't
  // silently drift apart from each other.

  const NETWORKPANE_LEGACY_SCALE = 2;

  const handleExport = (format, dpi) => {
    const svg = containerRef.current?.querySelector('svg');

    if (!svg) {
      setDownloadError('Graph is not ready yet. Please try again.');
      if (timeoutRef.current) {
        clearTimeout(timeoutRef.current);
      }
      timeoutRef.current = setTimeout(() => {
        setDownloadError(null);
      }, 3000);
      return;
    }

    const filename = `${props.contentID || 'plot'}.${format}`;

    const scale = dpi ? dpi / 96 : NETWORKPANE_LEGACY_SCALE;

    requestAnimationFrame(() => {
      if (format === 'svg') {
        const clone = svg.cloneNode(true);
        inlineComputedStyles(svg, clone);
        const source = new XMLSerializer().serializeToString(clone);
        const blob = new Blob([source], {
          type: 'image/svg+xml;charset=utf-8',
        });
        const url = window.URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = url;
        link.download = filename;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        setTimeout(() => window.URL.revokeObjectURL(url), 1000);
        return;
      }

      if (format === 'pdf') {
        const PDF_CAPTURE_DPI = 300;
        const pdfScale = PDF_CAPTURE_DPI / 96;
        svgAsPngUri(
          svg,
          {
            scale: pdfScale,
            backgroundColor: '#FFFFFF',
            encoderType: 'image/jpeg',
            encoderOptions: 0.92,
          },
          (uri) => {
            downloadImageAsPdf(uri, filename, PDF_CAPTURE_DPI);
          }
        );
        return;
      }

      const dpiToEmbed = dpi || 96 * NETWORKPANE_LEGACY_SCALE;
      svgAsPngUri(
        svg,
        {
          scale,
          backgroundColor: '#FFFFFF',
          encoderType: format === 'jpg' ? 'image/jpeg' : 'image/png',
          encoderOptions: format === 'jpg' ? 0.92 : undefined,
        },
        (uri) => {
          if (format === 'jpg') {
            downloadJpegWithDpi(uri, filename, dpiToEmbed);
          } else {
            downloadPngWithDpi(uri, filename, dpiToEmbed);
          }
        }
      );
    });
  };

  const handleLatexExport = (style) => {
    copyLatexToClipboard(style, {
      contentID: props.contentID,
      id: props.id,
      caption: props.title,
      ext: 'pdf',
    })
      .then(() =>
        showToast('Copied!', 'success', {
          position: 'bottom-center',
          shape: 'pill',
          duration: 1500,
        })
      )
      .catch((err) => {
        console.error('NetworkPane LaTeX export failed:', err);
        showToast('Failed to Copy', 'error', {
          position: 'bottom-center',
          shape: 'pill',
          duration: 1500,
        });
      });
  };

  const SVG_STYLE_PROPS = [
    'fill',
    'stroke',
    'stroke-width',
    'stroke-opacity',
    'fill-opacity',
    'opacity',
    'font-family',
    'font-size',
  ];
  const inlineComputedStyles = (liveEl, cloneEl) => {
    const computed = window.getComputedStyle(liveEl);
    const styleStr = SVG_STYLE_PROPS.map(
      (prop) => `${prop}:${computed.getPropertyValue(prop)}`
    ).join(';');
    cloneEl.setAttribute('style', styleStr);

    for (let i = 0; i < liveEl.children.length; i++) {
      inlineComputedStyles(liveEl.children[i], cloneEl.children[i]);
    }
  };

  // effects
  // -------

  // initialize d3
  useEffect(() => {
    // stop the previous simulation's timer before starting a new one
    if (forceRef.current) {
      forceRef.current.stop();
    }
    d3.select(containerRef.current).selectAll('*').remove();
    CreateNetwork(content);

    return () => {
      if (forceRef.current) {
        forceRef.current.stop();
        forceRef.current = null;
      }
    };
  }, [content, directed, showEdgeLabels, showVertexLabels]);

  useEffect(() => {
    if (!containerRef.current) return;
    const svg = d3.select(containerRef.current).select('svg');
    if (svg.empty()) return; // nothing drawn yet
    svg.attr('viewBox', '0 0 ' + _width + ' ' + _height);
    if (forceRef.current) {
      forceRef.current.size([_width, _height]);
      forceRef.current.resume();
    }
  }, [_width, _height]);

  useEffect(() => {
    return () => {
      if (timeoutRef.current) {
        clearTimeout(timeoutRef.current);
      }
    };
  }, []);

  const CreateNetwork = (graph) => {
    var width = _width,
      height = _height;
    var color = d3.scale.category10();
    var force = d3.layout
      .force()
      .charge(-120)
      .linkDistance(120)
      .size([width, height]);
    forceRef.current = force;
    var svg = d3
      .select(containerRef.current)
      .select('svg')
      .attr('viewBox', '0 0 ' + width + ' ' + height)
      .attr('preserveAspectRatio', 'xMinYMin meet')
      .classed('svg-content', true);
    if (svg.empty()) {
      svg = d3
        .select(containerRef.current)
        .append('svg')
        .attr('viewBox', '0 0 ' + width + ' ' + height)
        .attr('preserveAspectRatio', 'xMinYMin meet')
        .classed('svg-content', true);
    }

    if (directed) {
      svg
        .append('defs')
        .append('marker')
        .attrs({
          id: arrowheadId,
          viewBox: '-0 -5 10 10',
          refX: 13,
          refY: 0,
          orient: 'auto',
          markerWidth: 13,
          markerHeight: 13,
          xoverflow: 'visible',
        })
        .append('svg:path')
        .attr('d', 'M 0,-5 L 10 ,0 L 0,5')
        .attr('fill', '#999')
        .style('stroke', 'none');
    }

    const nodeIndex = (node) => (typeof node === 'object' ? node.index : node);
    const edgeKey = (source, target) =>
      `${nodeIndex(source)}:${nodeIndex(target)}`;
    const edgeKeys = new Set(
      graph.edges.map((d) => edgeKey(d.source, d.target))
    );
    const reciprocalLinks = new Set(
      graph.edges.filter(
        (d) =>
          directed &&
          d.source !== d.target &&
          edgeKeys.has(edgeKey(d.target, d.source))
      )
    );
    const linkPath = (d) => {
      const { source, target } = d;
      if (source === target) {
        const { x, y } = source;
        const top = y - 60;
        return `M ${x} ${y} C ${x - 40} ${top} ${x + 40} ${top} ${x} ${y}`;
      }
      if (reciprocalLinks.has(d)) {
        const dx = target.x - source.x;
        const dy = target.y - source.y;
        const length = Math.hypot(dx, dy) || 1;
        const cx = (source.x + target.x) / 2 - (dy / length) * 30;
        const cy = (source.y + target.y) / 2 + (dx / length) * 30;
        return (
          `M ${source.x} ${source.y} Q ${cx} ${cy} ` + `${target.x} ${target.y}`
        );
      }
      return `M ${source.x} ${source.y} L ${target.x} ${target.y}`;
    };

    force.nodes(graph.nodes).links(graph.edges).start();

    var link = svg
      .selectAll('.link')
      .data(graph.edges)
      .enter()
      .append('path')
      .attr('fill', 'none')
      .attr('class', 'link')
      .attr('marker-end', directed ? `url(#${arrowheadId})` : null);

    link.append('title').text(function (d) {
      return d.type;
    });

    var edgepaths = svg
      .selectAll('.edgepath')
      .data(graph.edges)
      .enter()
      .append('path')
      .attrs({
        class: 'edgepath',
        'fill-opacity': 0,
        'stroke-opacity': 0,
        id: function (d, i) {
          return edgepathId(i);
        },
      })
      .style('pointer-events', 'none');

    var edgelabels = svg
      .selectAll('.edgelabel')
      .data(graph.edges)
      .enter()
      .append('text')
      .style('pointer-events', 'none')
      .attrs({
        class: 'edgelabel',
        'font-size': 10,
        fill: '#aaa',
      });
    if (showEdgeLabels) {
      edgelabels
        .append('textPath')
        .attr('xlink:href', (d, i) => `#${edgepathId(i)}`)
        .style('text-anchor', 'middle')
        .style('pointer-events', 'none')
        .attr('startOffset', '50%')
        .text((d) => d.label);
    }

    var node = svg
      .selectAll('.node')
      .data(graph.nodes)
      .enter()
      .append('g')
      .attr('class', 'node')
      .attr('r', 10) // radius
      .style('fill', function (d) {
        return color(d.club);
      })
      .call(force.drag);

    node.append('circle').attr('r', 10);

    node.append('title').text((d) => d.name);
    if (showVertexLabels) {
      node
        .append('text')
        .attr('dx', 12)
        .attr('dy', '.35em')
        .text((d) => d.label);
    }

    force.on('tick', function () {
      link.attr('d', linkPath);

      node.attr('transform', function (d) {
        return 'translate(' + d.x + ',' + d.y + ')';
      });

      edgepaths.attr('d', linkPath);

      edgelabels.attr('transform', function (d) {
        if (d.target.x < d.source.x) {
          var bbox = this.getBBox();

          var rx = bbox.x + bbox.width / 2;
          var ry = bbox.y + bbox.height / 2;
          return 'rotate(180 ' + rx + ' ' + ry + ')';
        } else {
          return 'rotate(0)';
        }
      });
    });
  };

  // rendering
  // ---------

  return (
    <Pane
      {...props}
      handleExport={handleExport}
      handleLatexExport={handleLatexExport}
    >
      {downloadError && <div className="error-message">{downloadError}</div>}
      <div
        ref={containerRef}
        style={{ height: '100%', width: '100%', flex: 1 }}
        className="Network_Div"
      />
    </Pane>
  );
};

NetworkPane = React.memo(NetworkPane, (props, nextProps) => {
  if (props.contentID !== nextProps.contentID) return false;
  else if (props.content !== nextProps.content) return false;
  else if (props.title !== nextProps.title) return false;
  else if (props.comment !== nextProps.comment) return false;
  else if (props.h !== nextProps.h || props.w !== nextProps.w) return false;
  else if (
    Math.round(props._width) !== Math.round(nextProps._width) ||
    Math.round(props._height) !== Math.round(nextProps._height)
  )
    return false;
  else if (props.directed !== nextProps.directed) return false;
  else if (props.showEdgeLabels !== nextProps.showEdgeLabels) return false;
  else if (props.showVertexLabels !== nextProps.showVertexLabels) return false;
  else if (props.isFocused !== nextProps.isFocused) return false;
  return true;
});

export default NetworkPane;
