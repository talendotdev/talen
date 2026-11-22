# Excalidraw libraries

Shape libraries every drawing starts with in its Library panel (chat/drawing.html's
`data-libraries`, loaded by theme/static/js/drawing.js). Downloaded from [libraries.excalidraw.com](https://libraries.excalidraw.com),
whose libraries are published under the MIT license:

| File | Library | Author |
| --- | --- | --- |
| `basic-ux-wireframing-elements.excalidrawlib` | Basic UX/wireframing elements | gabi.macakova |
| `forms-extras.excalidrawlib` | 14 shapes from [Forms](https://libraries.excalidraw.com/libraries/g-script/forms.excalidrawlib) | Nicolas Goudry (G.Script) |

`forms-extras` holds only the Forms shapes Basic UX has no equivalent for (segmented control,
date field, number stepper, menu, next and back buttons, + button, colour picker, media controls,
indeterminate checkboxes and radios, rich text toolbar), scaled to 0.6 to match Basic UX's sizes
and named. The rest of Forms duplicated Basic UX's buttons, checkboxes, radios, dropdown, toggle
and help icon, so the full library was dropped.

To add a library, download its `.excalidrawlib` here (re-saved as compact JSON) and list it in
`data-libraries` in chat/drawing.html. Removing a file from that list also removes its shapes
from browsers that had it (drawing.js tracks which shapes came from which file).
