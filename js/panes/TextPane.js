/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import React, { useContext, useEffect, useRef } from 'react';
import ScrollToBottom from 'react-scroll-to-bottom';

import ApiContext from '../api/ApiContext';
import EventSystem from '../EventSystem';
import Pane from './Pane';
import { typesetMathJax } from './utils/mathjaxHelpers';

var TextPane = function (props) {
  const { sendPaneMessage } = useContext(ApiContext);
  const { envID, id, content, isFocused } = props;
  const contentRef = useRef();

  useEffect(() => {
    if (!isFocused) return;

    const onEvent = (e) => {
      switch (e.type) {
        case 'keydown':
        case 'keypress': {
          const tag = e.target.tagName;
          if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') {
            break;
          }
          if (!(e.ctrlKey || e.metaKey)) {
            e.preventDefault();
          }
          break;
        }
        case 'keyup':
          sendPaneMessage(
            {
              event_type: 'KeyPress',
              key: e.key,
              key_code: e.keyCode,
            },
            id,
            envID
          );
          break;
      }
    };

    EventSystem.subscribe('global.event', onEvent);
    return () => EventSystem.unsubscribe('global.event', onEvent);
  }, [isFocused, id, envID, sendPaneMessage]);

  // define action for Pane's download button
  const handleDownload = () => {
    var blob = new Blob([content], { type: 'text/plain' });
    var url = window.URL.createObjectURL(blob);
    var link = document.createElement('a');
    link.download = 'visdom_text.txt';
    link.href = url;
    link.click();
  };

  useEffect(() => {
    let cancelled = false;
    typesetMathJax(contentRef.current, () => cancelled);
    return () => {
      cancelled = true;
    };
  }, [content]);

  // rendering
  // ---------

  const LARGE_BACKLOG_CONTENT_LENGTH = 50000;
  const initialScrollBehavior =
    content && content.length > LARGE_BACKLOG_CONTENT_LENGTH
      ? 'auto'
      : 'smooth';

  return (
    <Pane {...props} handleDownload={handleDownload}>
      <ScrollToBottom
        className="content-text"
        scrollViewClassName="content-text-scroll-view"
        followButtonClassName="content-text-follow-button"
        initialScrollBehavior={initialScrollBehavior}
        mode="bottom"
      >
        <div ref={contentRef} dangerouslySetInnerHTML={{ __html: content }} />
      </ScrollToBottom>
    </Pane>
  );
};

TextPane = React.memo(TextPane, (props, nextProps) => {
  if (props.id !== nextProps.id || props.envID !== nextProps.envID)
    return false;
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
  else if (props._commentResetKey !== nextProps._commentResetKey) return false;
  return true;
});

export default TextPane;
