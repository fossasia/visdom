/**
 * Copyright 2017-present, The Visdom Authors
 * All rights reserved.
 *
 * This source code is licensed under the license found in the
 * LICENSE file in the root directory of this source tree.
 *
 */

import React, { useContext } from 'react';

import ApiContext from '../api/ApiContext';
import Pane from './Pane';
import PropertyItem from './PropertyItem';

var PropertiesPane = function (props) {
  const { sendPaneMessage } = useContext(ApiContext);
  const { envID, id, content, onFocus } = props;

  // private events
  // --------------

  // send updates in PropertyItem directly to all observers / sources
  const updateValue = (propId, value) => {
    onFocus(id, () => {
      sendPaneMessage(
        {
          event_type: 'PropertyUpdate',
          propertyId: propId,
          value: value,
        },
        id,
        envID
      );
    });
  };

  // download button saves the settings as json
  const handleDownload = () => {
    let blob = new Blob([JSON.stringify(content)], {
      type: 'application/json',
    });
    let url = window.URL.createObjectURL(blob);
    let link = document.createElement('a');
    link.download = 'visdom_properties.json';
    link.href = url;
    link.click();
  };

  // rendering
  // ---------

  return (
    <Pane {...props} handleDownload={handleDownload}>
      <div className="content-properties">
        <table className="table table-bordered table-condensed table-properties">
          <tbody>
            {content.map((prop, propId) => (
              <tr key={propId}>
                <td className="table-properties-name">{prop.name}</td>
                <td className="table-properties-value">
                  <PropertyItem
                    {...prop}
                    propId={propId}
                    updateValue={updateValue}
                    blurStopPropagation={true}
                  />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Pane>
  );
};

PropertiesPane = React.memo(PropertiesPane, (props, nextProps) => {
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

export default PropertiesPane;
