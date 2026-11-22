// The Excalidraw editor, as Tether's drawing pages use it (theme/static/js/drawing.js).
// Bundled with React by build.mjs into theme/static/vendor/excalidraw/excalidraw.js.
import React from "react";
import { createRoot } from "react-dom/client";
import {
  CaptureUpdateAction,
  Excalidraw,
  LiveCollaborationTrigger,
  MainMenu,
  exportToSvg,
  reconcileElements,
  restoreElements,
  restoreLibraryItems,
} from "@excalidraw/excalidraw";

const h = React.createElement;

// The hamburger menu: Excalidraw's useful defaults plus Tether's own `items`
// ([{ label, onSelect, danger }]; a null entry is a separator).
function menu(items, editable) {
  const own = items.map((item, i) =>
    item
      ? h(MainMenu.Item, { key: `tether-${i}`, onSelect: item.onSelect, className: item.danger ? "tether-menu-danger" : undefined }, item.label)
      : h(MainMenu.Separator, { key: `tether-${i}` }),
  );
  return h(
    MainMenu,
    null,
    ...own,
    h(MainMenu.Separator, { key: "sep" }),
    h(MainMenu.DefaultItems.SearchMenu, { key: "search" }),
    h(MainMenu.DefaultItems.SaveAsImage, { key: "image" }),
    h(MainMenu.DefaultItems.Export, { key: "export" }),
    h(MainMenu.DefaultItems.Help, { key: "help" }),
    editable ? h(MainMenu.DefaultItems.ClearCanvas, { key: "clear" }) : null,
    h(MainMenu.Separator, { key: "sep2" }),
    h(MainMenu.DefaultItems.ChangeCanvasBackground, { key: "background" }),
  );
}

// Render Excalidraw into `element`. Returns `render(props)` to re-render with new props (a theme
// change, view-only mode), plus `unmount`. Props are Excalidraw's, with sensible defaults, plus:
// - `menuItems`: Tether's entries for the hamburger menu (see `menu`).
// - `onShare`: shows a Share button at the top right, next to Library.
export function mount(element, props) {
  const root = createRoot(element);
  let current = props;
  const render = (next = {}) => {
    current = { ...current, ...next };
    const { menuItems = [], onShare, ...rest } = current;
    root.render(
      h(
        Excalidraw,
        {
          UIOptions: {
            // Images live in the scene's `files`, which drawings don't store yet.
            tools: { image: false },
            canvasActions: { loadScene: false, saveToActiveFile: false, toggleTheme: null },
          },
          renderTopRightUI: onShare ? () => h(LiveCollaborationTrigger, { isCollaborating: false, onSelect: onShare }) : undefined,
          ...rest,
        },
        menu(menuItems, !rest.viewModeEnabled),
      ),
    );
  };
  render();
  return { render, unmount: () => root.unmount() };
}

export { CaptureUpdateAction, exportToSvg, reconcileElements, restoreElements, restoreLibraryItems };
