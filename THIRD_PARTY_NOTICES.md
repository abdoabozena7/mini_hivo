# Third-party notices

## `coding_agent` reference — MIT

The integration brief identifies the reference as “Abderahman Mohamed / `coding_agent`.” The
[upstream license](https://github.com/abdoabozena7/coding_agent/blob/main/LICENSE) names
Abdelrahman Abozena as the copyright holder. Its notice is reproduced verbatim:

```text
MIT License

Copyright (c) 2026 Abdelrahman Abozena

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## `OrchCode_Studio` UI attribution

`OrchCode_Studio` (`Hivo Studio`, `https://github.com/abdoabozena7/OrchCode_Studio_-Multi-Agent-Coding-System-`) is first-party software authored and owned by Abdelrahman Abozena (`@abdoabozena7`). Its desktop Studio UI (`App.tsx`, `SwarmDock.tsx`, `reasoningTimeline.ts`, `activityStream.ts`, `styles.css`, `@hivo/protocol` types, and `hivo-icon` assets) is directly integrated into `apps/studio/` by its copyright holder and wired to Mini Hivo's Python v2 single-authority runtime (`hivo/desktop/`).

## Studio dependencies

| Dependency | Upstream license |
| --- | --- |
| React and React DOM | MIT |
| Vite | MIT |
| Lucide (`lucide-react`) | ISC (see its package notices for MIT-licensed Feather icons) |
| Tauri (`@tauri-apps/api`, `@tauri-apps/plugin-dialog`) | Apache-2.0 or MIT |

Dependency license files and notices apply to their packages. Studio’s HTML shell
uses system UI and monospace fonts and loads its entry point locally. It makes no
runtime requests to external font or asset CDNs.
