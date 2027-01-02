/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import React, { useEffect, useRef } from 'react';

import { showToast } from '../toasts/toastEvents';
import Pane from './Pane';
import { copyLatexToClipboard } from './utils/LatexExport';
import { typesetMathJax } from './utils/mathjaxHelpers';

// A Map, so a subtype like "constructor" is not read off Object.prototype.
const IMAGE_EXTENSIONS = new Map([
  ['jpeg', 'jpg'],
  ['svg+xml', 'svg'],
  ['x-icon', 'ico'],
  ['vnd.microsoft.icon', 'ico'],
  ['x-ms-bmp', 'bmp'],
]);

// The suffix for a data URI's format; any other URL's format is unknown.
const imageSuffix = (src) => {
  const match = /^data:image\/([a-z0-9.+-]+)[;,]/i.exec(src || '');
  if (!match) return '';
  const subtype = match[1].toLowerCase();
  return `.${IMAGE_EXTENSIONS.get(subtype) || subtype}`;
};

var ImageComparePane = function (props) {
  const { content, title, id, contentID } = props;
  const containerRef = useRef();

  useEffect(() => {
    let cancelled = false;
    typesetMathJax(containerRef.current, () => cancelled);
    return () => {
      cancelled = true;
    };
  }, [content]);

  // If content isn't an array, fallback
  if (!Array.isArray(content)) {
    return <Pane {...props}>Invalid Image Data</Pane>;
  }

  const filenameFor = (img, index) => {
    // Keep the same basename usable in a download and a LaTeX file argument.
    const basename = String(title || '')
      .replace(/\s+/g, ' ')
      .trim()
      .replace(/[\\/:*?"<>|{}$&#%^~]/g, '-');
    const suffix = content.length > 1 ? `_${index + 1}` : '';
    return `${basename || 'visdom_compare'}${suffix}${imageSuffix(img.src)}`;
  };

  const handleDownload = () => {
    content.forEach((img, index) => {
      setTimeout(async () => {
        const link = document.createElement('a');
        link.download = filenameFor(img, index);
        link.href = img.src;

        // Browsers ignore download names on cross-origin links.
        let blobUrl;
        if (
          /^https?:$/.test(link.protocol) &&
          link.origin !== window.location.origin
        ) {
          try {
            const response = await fetch(link.href);
            if (!response.ok) throw new Error(response.statusText);
            const image = await response.blob();
            if (!image.type.startsWith('image/'))
              throw new Error('Expected an image');
            blobUrl = URL.createObjectURL(image);
            link.href = blobUrl;
          } catch {
            // The host may allow displaying the image but block CORS reads.
            showToast(
              `Save the linked image as ${link.download} for LaTeX.`,
              'info'
            );
            link.target = '_blank';
            link.rel = 'noopener';
          }
        }

        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        if (blobUrl) setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
      }, index * 300);
    });
  };

  const handleLatexExport = (style) => {
    const isSingleImage = content.length <= 1;
    copyLatexToClipboard(style, {
      contentID,
      id,
      filename: content.length === 1 ? filenameFor(content[0], 0) : undefined,
      caption: title || (isSingleImage ? content[0]?.caption : undefined),
      images: isSingleImage
        ? undefined
        : content.map((img, index) => ({
            filename: filenameFor(img, index),
            caption: img.caption,
          })),
    })
      .then(() =>
        showToast('Copied!', 'success', {
          position: 'bottom-center',
          shape: 'pill',
          duration: 1500,
        })
      )
      .catch((err) => {
        // eslint-disable-next-line no-console
        console.error('ImageComparePane LaTeX export failed:', err);
        showToast('Failed to Copy', 'error', {
          position: 'bottom-center',
          shape: 'pill',
          duration: 1500,
        });
      });
  };

  return (
    <Pane
      {...props}
      handleDownload={handleDownload}
      handleLatexExport={handleLatexExport}
    >
      <div
        ref={containerRef}
        style={{
          display: 'flex',
          flexDirection: 'row',
          width: '100%',
          height: '100%',
          overflowX: 'auto',
          alignItems: 'stretch',
          justifyContent: 'space-around',
        }}
      >
        {content.map((imgItem, idx) => (
          <figure
            key={`${id}-compare-${idx}`}
            data-testid="compare-cell"
            style={{
              flex: 1,
              display: 'flex',
              flexDirection: 'column',
              alignItems: 'center',
              padding: '5px',
              minHeight: 0,
              margin: 0,
            }}
          >
            {/* Only show caption when comparing multiple images */}
            {content.length > 1 && imgItem.caption && (
              <figcaption
                className="widget"
                style={{
                  flexShrink: 0,
                  marginBottom: '5px',
                  fontWeight: 'bold',
                }}
              >
                {imgItem.caption}
              </figcaption>
            )}
            <div
              style={{
                flex: 1,
                minHeight: 0,
                position: 'relative',
                width: '100%',
              }}
            >
              <img
                className="content-image"
                alt={imgItem.caption || 'Compare Image'}
                src={imgItem.src}
                style={{
                  position: 'absolute',
                  top: 0,
                  left: 0,
                  width: '100%',
                  height: '100%',
                  objectFit: 'contain',
                }}
              />
            </div>
          </figure>
        ))}
      </div>
    </Pane>
  );
};

ImageComparePane = React.memo(ImageComparePane, (props, nextProps) => {
  if (props.contentID !== nextProps.contentID) return false;
  else if (props.content !== nextProps.content) return false;
  else if (props.title !== nextProps.title) return false;
  else if (props.comment !== nextProps.comment) return false;
  else if (props.h !== nextProps.h || props.w !== nextProps.w) return false;
  else if (
    Math.round(props.width) !== Math.round(nextProps.width) ||
    Math.round(props.height) !== Math.round(nextProps.height)
  )
    return false;
  else if (props.isFocused !== nextProps.isFocused) return false;
  return true;
});

export default ImageComparePane;
