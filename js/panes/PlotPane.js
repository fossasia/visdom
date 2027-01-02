/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import './PlotPane.css';

import React, { useContext, useEffect, useRef, useState } from 'react';
const { usePrevious } = require('../util');
import ApiContext from '../api/ApiContext';
import { showToast } from '../toasts/toastEvents';
import Pane from './Pane';
import {
  draggedIndexes,
  pinDragged,
  useAnnotations,
} from './utils/annotations';
import {
  downloadJpegWithDpi,
  downloadPngWithDpi,
} from './utils/Embeddpimetadata';
import { copyLatexToClipboard } from './utils/LatexExport';
import { typesetMathJax } from './utils/mathjaxHelpers';
import { downloadImageAsPdf } from './utils/pdfExport';
const { sgg } = require('ml-savitzky-golay-generalized');

const smoothingCopy = (trace) => {
  const copy = Object.assign({}, trace);
  if (copy.marker) {
    copy.marker = Object.assign({}, copy.marker);
    if (copy.marker.line) {
      copy.marker.line = Object.assign({}, copy.marker.line);
    }
  }
  return copy;
};

// The trace with a lower opacity. It is not a copy, because what Plotly writes
// to it, like a line hidden in the legend, has to reach the trace.
const fadedTrace = (trace) =>
  new Proxy(trace, {
    get: (target, key) =>
      key === 'opacity' ? 0.35 * target.opacity : target[key],
  });

// A 2D mesh is drawn with lines too, but it is a shape, not a series to smooth.
const isLinePlot = (trace) =>
  trace['type'] == 'scatter' &&
  trace['mode'] == 'lines' &&
  trace['meta'] !== 'mesh';

// Indices of the points Plotly draws; a missing value is a gap in the line.
const drawnPoints = ({ x, y }) => {
  const drawn = [];
  if (!x || !y) return drawn;
  for (let i = 0; i < Math.min(x.length, y.length); i++) {
    // x can also be a date or a category, so only rule out missing values
    const hasX = x[i] != null && !Number.isNaN(x[i]);
    // isNumericValue accepts Infinity, which Plotly does not draw
    if (hasX && isNumericValue(y[i]) && Number.isFinite(Number(y[i])))
      drawn.push(i);
  }
  return drawn;
};

// The y values from the first to the last drawn point, with a straight line
// across each gap.
const fillGaps = (y, drawn) => {
  const filled = [];
  for (let k = 1; k < drawn.length; k++) {
    const from = drawn[k - 1];
    const to = drawn[k];
    filled.push(Number(y[from]));
    for (let i = from + 1; i < to; i++) {
      const part = (i - from) / (to - from);
      filled.push(y[from] * (1 - part) + y[to] * part);
    }
  }
  filled.push(Number(y[drawn[drawn.length - 1]]));
  return filled;
};

const AXIS_ATTR = { x: 'xaxis', y: 'yaxis' };

// Match Plotly ISO date strings (requiring at least YYYY-MM) so bare numbers
// stay numeric and categorical labels such as "train" stay categorical.
const ISO_DATE_RE = new RegExp(
  '^\\s*-?\\d{4}-(?:0?[1-9]|1[0-2])' +
    '(?:-(?:0?[1-9]|[12]\\d|3[01])' +
    '(?:[Tt ]\\d{1,2}(?::\\d{1,2}(?::\\d{1,2}(?:\\.\\d+)?)?)?' +
    '(?:[Zz]|[+-]\\d{2}:?\\d{2})?)?)?\\s*$'
);

const isDateLikeValue = (val) =>
  val instanceof Date || (typeof val === 'string' && ISO_DATE_RE.test(val));

const isNumericValue = (val) =>
  (typeof val === 'number' && !Number.isNaN(val)) ||
  (typeof val === 'string' &&
    val.trim() !== '' &&
    Number.isFinite(Number(val)));

// axisID is Plotly's short name for an axis, like 'x', 'y' or 'y2'
const inferDataAxisType = (plotContent, axisID) => {
  const axisCoord = axisID[0];
  const axisAttr = AXIS_ATTR[axisCoord];
  const traces = Array.isArray(plotContent?.data) ? plotContent.data : [];
  const values = [];
  for (const trace of traces) {
    if (!trace) continue;
    if ((trace[axisAttr] || axisCoord) !== axisID) continue;
    const seq = trace[axisCoord];
    if (
      ArrayBuffer.isView(seq) &&
      !(seq instanceof DataView) &&
      seq.length > 0
    ) {
      return 'linear';
    }
    if (Array.isArray(seq) && seq.length > 0) {
      for (const item of seq) {
        if (item !== null && item !== undefined) {
          values.push(item);
        }
      }
      if (values.length > 0) break;
    }
  }
  if (values.length === 0) return 'linear';
  if (values.some((v) => Array.isArray(v))) return 'multicategory';

  let dateCount = 0;
  let numericCount = 0;
  for (const val of values) {
    if (isDateLikeValue(val)) {
      dateCount += 1;
    } else if (isNumericValue(val)) {
      numericCount += 1;
    }
  }
  if (dateCount > values.length / 2) return 'date';
  if (numericCount > values.length / 2) return 'linear';
  return 'category';
};

const resolveAxisType = (axis, plotContent, axisID, renderedType) => {
  if (axis?.type && axis.type !== '-') return axis.type;
  if (renderedType && renderedType !== '-') return renderedType;
  return inferDataAxisType(plotContent, axisID);
};

const mergeAxisZoom = (
  oldAxis,
  newAxis,
  oldContent,
  newContent,
  axisID,
  renderedOldType
) => {
  const newRangeSet = newAxis?.autorange === false;
  if (oldAxis === undefined || oldAxis.autorange !== false || newRangeSet) {
    return newAxis;
  }
  const oldType = resolveAxisType(oldAxis, oldContent, axisID, renderedOldType);
  const newType = resolveAxisType(newAxis, newContent, axisID);
  if (oldType !== newType) {
    return newAxis;
  }
  return newAxis !== undefined
    ? {
        ...oldAxis,
        ...newAxis,
        autorange: oldAxis.autorange,
        range: oldAxis.range,
      }
    : oldAxis;
};

function disposePlot(plotElement) {
  // Purge removes the canvases. Keep their contexts so rapid closes can
  // release the WebGL slots without waiting for garbage collection.
  const contexts = Array.from(
    plotElement.querySelectorAll('canvas'),
    (canvas) => {
      // An unused canvas accepts a 2D context. Avoid allocating a WebGL slot
      // during cleanup, which could evict another pane's context.
      if (canvas.getContext('2d')) return null;
      return canvas.getContext('webgl2') || canvas.getContext('webgl');
    }
  );
  Plotly.purge(plotElement);
  for (const context of contexts) {
    if (context && !context.isContextLost()) {
      context.getExtension('WEBGL_lose_context')?.loseContext();
    }
  }
}

const isScene = (key) => /^scene\d*$/.test(key);
const TRACES_3D = [
  'cone',
  'isosurface',
  'mesh3d',
  'scatter3d',
  'streamtube',
  'surface',
  'volume',
];

// On a scroll Plotly writes the camera from before it to the layout, so take
// the camera from the scene itself. One set by the script is left alone.
const keepCameras = (fullLayout, newContent, isUserCamera) => {
  const newLayout = newContent.layout;
  const scenes = (newContent.data || [])
    .filter((trace) => TRACES_3D.includes(trace?.type))
    .map((trace) => trace.scene || 'scene');
  for (const key of new Set(scenes)) {
    const scene = fullLayout?.[key]?._scene;
    // there is no camera when WebGL is not available
    if (!scene?.camera) continue;
    const camera = newLayout[key]?.camera;
    if (camera === undefined || isUserCamera(key, camera)) {
      newLayout[key] = { ...newLayout[key], camera: scene.getCamera() };
    }
  }
};

// Pairs the old and new items with the same key. A key can repeat, traces may
// share a name or have none, so the first goes with the first and so on.
const matchItems = (oldItems, newItems, keyOf) => {
  const byKey = new Map();
  for (const item of oldItems || []) {
    const key = keyOf(item);
    if (byKey.has(key)) byKey.get(key).push(item);
    else byKey.set(key, [item]);
  }
  return (newItems || [])
    .map((item) => [byKey.get(keyOf(item))?.shift(), item])
    .filter(([oldItem, item]) => oldItem && oldItem !== item);
};

// Plotly ignores anything here that is not a list
const asList = (value) => (Array.isArray(value) ? value : []);

const MENU_KINDS = ['updatemenus', 'sliders'];
const menusOf = (content, kind) =>
  asList(content?.layout?.[kind]).filter(
    (menu) => menu && typeof menu === 'object'
  );

// The entries of a dropdown, a row of buttons or a slider
const menuEntries = (menu) => asList(menu.buttons || menu.steps);
const menuLabels = (menu) =>
  menuEntries(menu).map((entry, i) => entry?.label ?? i);

// Whether an entry still does the same, a script may only have renamed it
const sameAction = (entry, other) =>
  !!entry?.args &&
  !!other?.args &&
  entry.method === other.method &&
  JSON.stringify(entry.args) === JSON.stringify(other.args);

// Whether the entries of a menu show and hide traces
const setsVisible = (menu) =>
  menuEntries(menu).some((entry) => {
    const change = entry?.args?.[0];
    return change === 'visible' || change?.visible !== undefined;
  });

// Pairs the old and new menus that have the most entries in common, the script
// may have added, removed or renamed some.
const matchMenus = (oldMenus, newMenus) => {
  const pairs = [];
  for (const menu of newMenus) {
    const entries = menuEntries(menu);
    const labels = new Set(menuLabels(menu));
    for (const oldMenu of oldMenus) {
      const oldEntries = menuEntries(oldMenu);
      const common = menuLabels(oldMenu).filter(
        (label, i) => labels.has(label) || sameAction(oldEntries[i], entries[i])
      ).length;
      if (common > 0) pairs.push({ oldMenu, menu, common });
    }
  }
  const used = new Set();
  return pairs
    .sort((a, b) => b.common - a.common)
    .filter(({ oldMenu, menu }) => {
      if (used.has(oldMenu) || used.has(menu)) return false;
      used.add(oldMenu).add(menu);
      return true;
    });
};

// Where the active entry of the old menu is in the new one. Labels can repeat,
// and -1 is a button that was switched off.
const findActive = (oldMenu, menu) => {
  const { active } = oldMenu;
  if (active === -1) return active;
  // a renamed entry can get the label another one had before
  const [oldEntry, entry] = [oldMenu, menu].map((m) => menuEntries(m)[active]);
  if (sameAction(oldEntry, entry)) return active;
  const oldLabels = menuLabels(oldMenu);
  const isSame = (label) => label === oldLabels[active];
  const nth = oldLabels.slice(0, active).filter(isSame).length;
  return [...menuLabels(menu).entries()].filter(([, label]) => isSame(label))[
    nth
  ]?.[0];
};

var PlotPane = (props) => {
  const { contentID, type, selected } = props;
  const isHistory = type === 'plot_history';

  // state variables
  // --------------
  const plotlyRef = useRef();
  const captionRef = useRef();
  const maxsmoothvalue = 100;
  const [smoothWidgetActive, setSmoothWidgetActive] = useState(false);
  const [propertyEdits, setPropertyEdits] = useState(0);
  const [smoothvalue, setSmoothValue] = useState(1);
  const [actualSelected, setActualSelected] = useState(
    isHistory ? selected || 0 : 0
  );
  const { sendPlotLayoutUpdate, sessionInfo } = useContext(ApiContext);
  const userCameras = useRef({});
  const drawnValues = useRef(new WeakMap());
  const pickedValues = useRef(new WeakMap());
  const userDragmode = useRef(undefined);
  const unansweredSaves = useRef([]);
  const seenLayouts = useRef(new WeakSet());
  const redrawn = useRef(Promise.resolve(true));
  const pendingOperations = useRef(new Set());
  const plotGeneration = useRef(0);

  const trackOperation = (operation) => {
    const pending = pendingOperations.current;
    pending.add(operation);
    const done = () => pending.delete(operation);
    operation.then(done, done);
  };

  const content = isHistory
    ? props.content[Math.min(actualSelected, props.content.length - 1)]
    : props.content;

  const previousContent = usePrevious(content);

  useEffect(() => {
    if (isHistory && selected !== undefined) {
      setActualSelected(selected);
    }
  }, [selected]);

  const frame = isHistory ? actualSelected : undefined;

  // Save an edit, and remember it until the server answers, together with the
  // unanswered edits before it.
  const saveLayout = (patch) => {
    const saves = unansweredSaves.current;
    const edited = { ...saves.findLast((s) => s.frame === frame)?.edited };
    for (const key in patch) edited[key] = JSON.stringify(patch[key]);
    saves.push({ frame, edited });
    sendPlotLayoutUpdate(props.envID, props.id, patch, frame);
  };

  const annotations = useAnnotations({
    plotlyRef,
    trackOperation,
    content,
    envID: props.envID,
    paneID: props.id,
    frame,
    saveLayout,
    readonly: !!sessionInfo?.readonly,
  });

  useEffect(() => {
    let cancelled = false;
    typesetMathJax(captionRef.current, () => cancelled);
    return () => {
      cancelled = true;
    };
  }, [content && content.caption]);

  // private events
  // -------------
  const toggleSmoothWidget = () => {
    setSmoothWidgetActive(!smoothWidgetActive);
  };
  const updateSmoothSlider = (value) => {
    setSmoothValue(value);
  };

  const dpiToScale = (dpi) => (dpi ? dpi / 96 : 1);
  const PDF_CAPTURE_DPI = 300;

  const handleExport = (format, dpi) => {
    if (format === 'pdf') {
      Plotly.toImage(plotlyRef.current, {
        format: 'jpeg',
        scale: dpiToScale(PDF_CAPTURE_DPI),
      })
        .then((dataUrl) => {
          downloadImageAsPdf(
            dataUrl,
            `${contentID || 'plot'}.pdf`,
            PDF_CAPTURE_DPI
          );
        })
        .catch((err) => {
          showToast('Failed to Export PDF', 'error', { duration: 4000 });
          // eslint-disable-next-line no-console
          console.error('PlotPane PDF export failed:', err);
        });
      return;
    }

    if (format === 'svg') {
      Plotly.downloadImage(plotlyRef.current, {
        format: 'svg',
        filename: contentID || 'plot',
      });
      return;
    }

    const dpiToEmbed = dpi || 96;
    Plotly.toImage(plotlyRef.current, {
      format: format === 'jpg' ? 'jpeg' : 'png',
      scale: dpiToScale(dpiToEmbed),
    })
      .then((dataUrl) => {
        const filename = `${contentID || 'plot'}.${format}`;
        if (format === 'jpg') {
          downloadJpegWithDpi(dataUrl, filename, dpiToEmbed);
        } else {
          downloadPngWithDpi(dataUrl, filename, dpiToEmbed);
        }
      })
      .catch((err) => {
        // eslint-disable-next-line no-console
        console.error(`PlotPane ${format.toUpperCase()} export failed:`, err);
      });
  };

  const handleMetadataExport = () => {
    const graph = plotlyRef.current;
    const metadata = {
      data: graph?.data ?? content?.data ?? [],
      layout: graph?.layout ?? content?.layout ?? {},
    };
    const json = JSON.stringify(metadata, null, 2);
    const blob = new Blob([json], { type: 'application/json' });
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `${contentID || 'plot'}_metadata.json`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    setTimeout(() => window.URL.revokeObjectURL(url), 1000);
  };

  const handleLatexExport = (style) => {
    const rawTitle = content?.layout?.title;
    const plotTitle = typeof rawTitle === 'string' ? rawTitle : rawTitle?.text;
    copyLatexToClipboard(style, {
      contentID,
      id: props.id,
      caption: content?.caption || plotTitle,
    })
      .then(() =>
        showToast('Copied!', 'success', {
          position: 'bottom-center',
          shape: 'pill',
          duration: 1500,
        })
      )
      .catch((err) => {
        console.error('PlotPane LaTeX export failed:', err);
        showToast('Failed to Copy', 'error', {
          position: 'bottom-center',
          shape: 'pill',
          duration: 1500,
        });
      });
  };

  const handlePropertyUpdate = () => {
    rememberPicks();
    setPropertyEdits((edits) => edits + 1);
  };

  const updateHistorySlider = (ev) => {
    setActualSelected(parseInt(ev.target.value));
  };

  // events
  // ------
  const isDisplayed = (el) =>
    !!(el && el.offsetWidth > 0 && el.offsetHeight > 0);
  useEffect(() => {
    const plotElement = plotlyRef.current;
    if (!plotElement) return;
    const generation = ++plotGeneration.current;

    const resizeObserver = new ResizeObserver(() => {
      redrawn.current.then((redrawSucceeded) => {
        if (
          generation === plotGeneration.current &&
          plotlyRef.current === plotElement &&
          redrawSucceeded &&
          plotElement._fullLayout &&
          isDisplayed(plotElement)
        ) {
          trackOperation(Plotly.Plots.resize(plotElement));
        }
      });
    });

    resizeObserver.observe(plotElement);
    return () => {
      resizeObserver.disconnect();
      // Redraws, resizes and annotation edits can finish out of order.
      // Use the captured element since React clears the ref on unmount.
      Promise.allSettled([...pendingOperations.current]).then(() => {
        // A replayed mount effect must keep its live plot intact.
        if (generation === plotGeneration.current) disposePlot(plotElement);
      });
    };
  }, []);
  // What the user can pick: which traces are shown, and the entry of a menu.
  // Plotly writes it to the same objects the script sent.
  const forEachPick = (visit) => {
    for (const trace of content?.data || []) visit(trace, 'visible');
    for (const kind of MENU_KINDS) {
      for (const menu of menusOf(content, kind)) visit(menu, 'active');
    }
  };
  const rememberPicks = () =>
    forEachPick((item, key) => {
      if (item[key] === drawnValues.current.get(item)) return;
      drawnValues.current.set(item, item[key]);
      pickedValues.current.set(item, item[key]);
    });

  useEffect(() => {
    // The server answers every save with the layout it stored. Put back the
    // edits made since the save that is answered here.
    const layout = content?.layout;
    if (layout && !seenLayouts.current.has(layout)) {
      seenLayouts.current.add(layout);
      const isOfFrame = (save) => save.frame === frame;
      const saves = unansweredSaves.current.filter(isOfFrame);
      const answered = saves.findLastIndex(({ edited }) =>
        Object.entries(edited).every(
          ([key, value]) => JSON.stringify(layout[key]) === value
        )
      );
      const newer = answered === -1 ? [] : saves.slice(answered + 1);
      const edited = newer.at(-1)?.edited;
      for (const key in edited) layout[key] = JSON.parse(edited[key]);
      unansweredSaves.current = unansweredSaves.current
        .filter((save) => !isOfFrame(save))
        .concat(newer);
    }

    if (previousContent && content) {
      // Copy what the user picked, unless the script has changed it since
      const picked = pickedValues.current;
      const isPicked = (item, key) =>
        picked.has(item) && picked.get(item) === item[key];
      const keepPicked = (oldItem, item, key, value) => {
        if (isPicked(oldItem, key)) {
          item[key] = value;
          picked.set(item, value);
        }
      };
      // The traces shown by an entry that is gone may be gone too, keeping the
      // others hidden would leave the plot empty.
      let keepVisible = true;
      for (const kind of MENU_KINDS) {
        const oldMenus = menusOf(previousContent, kind);
        const gone = new Set(oldMenus);
        for (const { oldMenu, menu } of matchMenus(
          oldMenus,
          menusOf(content, kind)
        )) {
          const active = findActive(oldMenu, menu);
          if (active === undefined) continue;
          gone.delete(oldMenu);
          keepPicked(oldMenu, menu, 'active', active);
        }
        for (const menu of gone) {
          if (isPicked(menu, 'active') && setsVisible(menu)) {
            keepVisible = false;
          }
        }
      }
      if (keepVisible) {
        for (const [oldTrace, trace] of matchItems(
          previousContent.data,
          content.data,
          ({ name }) => name
        )) {
          keepPicked(oldTrace, trace, 'visible', oldTrace.visible);
        }
      }

      // Copy user modified zooms only when the axis type has not changed
      const prevLayout = previousContent.layout || {};
      const nextLayout = content.layout || (content.layout = {});
      const fullLayout = plotlyRef.current?._fullLayout;
      const extraAxes = (content.data || [])
        .flatMap((trace) => [trace?.xaxis, trace?.yaxis])
        .filter((axisID) => /^[xy]\d+$/.test(axisID));
      for (const axisID of new Set(['x', 'y', ...extraAxes])) {
        const axis = axisID[0] + 'axis' + axisID.slice(1);
        const merged = mergeAxisZoom(
          prevLayout[axis],
          nextLayout[axis],
          previousContent,
          content,
          axisID,
          fullLayout?.[axis]?.type
        );
        if (merged !== nextLayout[axis]) {
          nextLayout[axis] = merged;
        }
      }
      // Keep the tool picked in the modebar, or drawing ends with every redraw
      if (nextLayout.dragmode === undefined && userDragmode.current) {
        nextLayout.dragmode = userDragmode.current;
      }
      // an append reuses the layout, with the camera Plotly wrote to it
      keepCameras(
        fullLayout,
        content,
        (key, camera) =>
          nextLayout === prevLayout &&
          JSON.stringify(camera) === userCameras.current[key]
      );
    }

    forEachPick((item, key) => drawnValues.current.set(item, item[key]));
    newPlot();
  }, [
    content,
    props.version,
    actualSelected,
    smoothWidgetActive,
    smoothvalue,
    propertyEdits,
    annotations.modebarButton,
    sessionInfo?.readonly,
  ]);

  useEffect(() => {
    const plotElement = plotlyRef.current;
    if (!plotElement) return;

    const handleRelayout = (eventdata) => {
      if (eventdata && 'dragmode' in eventdata) {
        userDragmode.current = eventdata.dragmode;
      }
      for (const key of Object.keys(plotElement.layout).filter(isScene)) {
        userCameras.current[key] = JSON.stringify(
          plotElement.layout[key].camera
        );
      }

      const touchedShapes = Object.keys(eventdata).some((k) =>
        k.includes('shapes')
      );
      const dragged = draggedIndexes(eventdata);
      if (!touchedShapes && !dragged.length) return;

      // Save right away, new data or another plot can take its place any time.
      const shapes = plotElement.layout?.shapes || [];
      const patch = { shapes };

      if (dragged.length) {
        patch.annotations = pinDragged(
          plotElement.layout?.annotations,
          dragged
        );
      }

      if (content && content.layout) {
        content.layout.shapes = shapes;
        if (patch.annotations) {
          content.layout.annotations = patch.annotations;
        }
      }

      saveLayout(patch);
    };

    plotElement.on('plotly_relayout', handleRelayout);
    return () => {
      plotElement.removeListener('plotly_relayout', handleRelayout);
    };
  }, [props.envID, props.id, actualSelected, content]);

  useEffect(() => {
    const plotElement = plotlyRef.current;
    if (!plotElement) return;

    const events = [
      'plotly_restyle',
      'plotly_update',
      'plotly_buttonclicked',
      'plotly_sliderchange',
    ];
    for (const event of events) plotElement.on(event, rememberPicks);
    return () => {
      for (const event of events) {
        plotElement.removeListener(event, rememberPicks);
      }
    };
  }, [content]);

  useEffect(() => {
    const plotElement = plotlyRef.current;
    if (!plotElement || !smoothWidgetActive) return;

    // The legend only toggles the original line, redraw its smoothed copy too
    const handleRestyle = ([changes]) => {
      if ('visible' in changes) newPlot();
    };

    plotElement.on('plotly_restyle', handleRestyle);
    return () => plotElement.removeListener('plotly_restyle', handleRestyle);
  });

  // rendering
  // ---------

  const newPlot = () => {
    if (!content || !content.data) return;
    var data = content.data;

    // add smoothed line plots for existing line plots
    var smooth_data = [];
    content.data.filter(isLinePlot).forEach((d) => {
      d.opacity = d.opacity ?? 1.0;
    });
    if (smoothWidgetActive) {
      const faded = new Map();
      smooth_data = data.filter(isLinePlot).map((d) => {
        var smooth_d = smoothingCopy(d);
        var windowSize = 2 * smoothvalue + 1;

        const drawn = drawnPoints(d);

        // remove legend of smoothed plot
        smooth_d.showlegend = false;

        // turn off smoothing for smoothvalue of 3 or too small arrays
        if (windowSize < 5 || drawn.length <= 5) {
          // it is the same line, a second one would make a faded line darker
          smooth_d.opacity = 0;

          return smooth_d;
        }

        // savitzky golay requires the window size to be ≥ 5
        windowSize = Math.max(windowSize, 5);

        // the filter reads a gap (null) as 0, so fill the gaps for it
        const filled = fillGaps(d.y, drawn);

        // window size needs to be odd
        if (filled.length % 2 == 0)
          windowSize = Math.min(windowSize, filled.length - 1);
        else windowSize = Math.min(windowSize, filled.length);
        const smoothed = sgg(filled, 1, { windowSize: windowSize });

        // keep only the drawn points, so the gaps are empty (NaN) again
        // Plotly would not redraw a plain array: datarevision is unchanged
        smooth_d.y = new Float64Array(d.y.length).fill(NaN);
        drawn.forEach((i) => {
          smooth_d.y[i] = smoothed[i - drawn[0]];
        });

        // adapt color & transparency
        faded.set(d, fadedTrace(d));
        if (smooth_d.marker?.line) smooth_d.marker.line.color = 0;

        return smooth_d;
      });

      // pad data in case we have some smoothed lines
      // (lets plotly use the same colors if no colors are given by the user)
      if (smooth_data.length > 0) {
        data = data.map((d) => faded.get(d) || d);
        let num_to_fill = 10 - (data.length % 10);
        for (let i = 0; i < num_to_fill; i++) data.push({});
      }
    }

    // required for Plotly.react to register the update
    const layout = content.layout || (content.layout = {});
    content.layout.datarevision = props.version + '_' + actualSelected;

    // Adjust top margin and title position
    layout.margin = layout.margin || {};

    if (layout.title) {
      if (typeof layout.title === 'string') {
        layout.title = { text: layout.title };
      }
      if (layout.title.text) {
        layout.margin.t = 85;
      } else {
        layout.margin.t = 30;
      }
    } else {
      layout.margin.t = 30;
    }

    if (content.caption) {
      layout.margin.b = Math.max(layout.margin.b || 60, 100);
    }

    // draw / redraw plot with layout-options
    redrawn.current = Plotly.react(
      plotlyRef.current,
      data.concat(smooth_data),
      content.layout,
      {
        displaylogo: false,
        doubleClick: 'reset',
        doubleClickDelay: 500,
        modeBarButtonsToAdd: ['drawopenpath', 'eraseshape'].concat(
          annotations.modebarButton ? [annotations.modebarButton] : []
        ),
        modeBarButtonsToRemove: ['toImage', 'sendDataToCloud'],
        // dragging a note box leaves its arrow on the data point
        edits: { annotationTail: !sessionInfo?.readonly },
      }
    ).then(
      () => true,
      (err) => {
        console.error('Plotly failed to redraw pane ' + props.id, err);
        return false;
      }
    );
    trackOperation(redrawn.current);
  };

  // check if data can be smoothed
  var contains_line_plots =
    content && content.data && content.data.some(isLinePlot);

  var smooth_widget_button = '';
  var smooth_widget = '';
  if (contains_line_plots) {
    smooth_widget_button = (
      <button
        key="smooth_widget_button"
        title="smooth lines"
        onClick={toggleSmoothWidget}
        className={smoothWidgetActive ? 'pull-right active' : 'pull-right'}
      >
        ~
      </button>
    );
    if (smoothWidgetActive) {
      smooth_widget = (
        <div className="widget" key="smooth_widget">
          <div style={{ display: 'flex' }}>
            <span>Smoothing:&nbsp;&nbsp;</span>
            <input
              type="range"
              min="1"
              max={maxsmoothvalue}
              value={smoothvalue}
              onChange={(ev) => updateSmoothSlider(ev.target.value)}
            />
            <span>&nbsp;&nbsp;&nbsp;&nbsp;</span>
          </div>
        </div>
      );
    }
  }

  var history_widget = '';
  if (isHistory && props.show_slider && props.content.length > 1) {
    history_widget = (
      <div className="widget" key="history_slider">
        <div style={{ display: 'flex' }}>
          <span>Frame:&nbsp;&nbsp;</span>
          <input
            type="range"
            min="0"
            max={props.content.length - 1}
            value={actualSelected}
            onChange={updateHistorySlider}
          />
          <span>
            &nbsp;&nbsp;
            {actualSelected}/{props.content.length - 1}
            &nbsp;&nbsp;
          </span>
        </div>
      </div>
    );
  }

  var caption_widget = '';
  if (content && content.caption) {
    caption_widget = (
      <div className="widget plot-caption" key="plot_caption" ref={captionRef}>
        {content.caption}
      </div>
    );
  }

  return (
    <Pane
      {...props}
      handleExport={handleExport}
      handleMetadataExport={handleMetadataExport}
      handleLatexExport={handleLatexExport}
      onPropertyUpdate={handlePropertyUpdate}
      barwidgets={[smooth_widget_button]}
      widgets={[
        history_widget,
        caption_widget,
        smooth_widget,
        annotations.hint,
      ]}
      enablePropertyList
    >
      <div
        id={contentID}
        style={{ height: '100%', width: '100%' }}
        className={`plotly-graph-div${
          content.data?.[0]?.type === 'heatmap'
            ? ' plotly-heatmap'
            : content.data?.[0]?.type === 'contour'
              ? ' plotly-contour'
              : content.data?.[0]?.type === 'surface'
                ? ' plotly-surface'
                : ''
        }`}
        ref={plotlyRef}
      />
      {annotations.editor}
    </Pane>
  );
};

// prevent rerender unless we know we need one
// (previously known as shouldComponentUpdate)
PlotPane = React.memo(PlotPane, (props, nextProps) => {
  if (props.contentID !== nextProps.contentID) return false;
  else if (props.h !== nextProps.h || props.w !== nextProps.w) return false;
  else if (props.comment !== nextProps.comment) return false;
  else if (props.isFocused !== nextProps.isFocused) return false;
  return true;
});

export default PlotPane;
