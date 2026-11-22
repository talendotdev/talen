// The Excalidraw editor, as Tether's drawing pages use it (theme/static/js/drawing.js).
// Bundled with React by build.mjs into theme/static/vendor/excalidraw/excalidraw.js.
import React from "react";
import { createRoot } from "react-dom/client";
import { CaptureUpdateAction, Excalidraw, exportToSvg, reconcileElements, restoreElements } from "@excalidraw/excalidraw";

// Render Excalidraw into `element`. Returns `render(props)` to re-render with new props (a theme
// change, view-only mode), plus `unmount`. Props are Excalidraw's, with sensible defaults.
export function mount(element, props) {
  const root = createRoot(element);
  let current = props;
  const render = (next = {}) => {
    current = { ...current, ...next };
    root.render(
      React.createElement(Excalidraw, {
        UIOptions: {
          // Pasted images would need file storage; there's none yet.
          tools: { image: false },
          canvasActions: { loadScene: false, saveToActiveFile: false },
        },
        ...current,
      }),
    );
  };
  render();
  return { render, unmount: () => root.unmount() };
}

export { CaptureUpdateAction, exportToSvg, reconcileElements, restoreElements };
