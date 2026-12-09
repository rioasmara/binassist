import base64
import hashlib
import html
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import urllib.request
from typing import Dict, Optional

from PySide6.QtCore import QBuffer, QIODevice, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QImage, QKeySequence, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
)

try:
    import markdown
    HAS_MARKDOWN = True
except ImportError:
    HAS_MARKDOWN = False

# Matches completed ```mermaid ... ``` fenced code blocks
MERMAID_BLOCK_RE = re.compile(r"```mermaid\s*\n(.*?)```", re.DOTALL)


class MermaidRenderWorker(QThread):
    """Renders Mermaid diagram code to PNG bytes off the main UI thread (100% local by default)."""

    finished_render = Signal(str, bytes, str)  # (cache_key, png_bytes, error_msg)

    def __init__(self, cache_key: str, mermaid_code: str, use_online_fallback: bool = False, parent=None):
        super().__init__(parent)
        self.cache_key = cache_key
        self.mermaid_code = self._sanitize_mermaid(mermaid_code.strip())
        self.use_online_fallback = use_online_fallback

    @staticmethod
    def _sanitize_mermaid(code: str) -> str:
        """Quote node labels that contain special characters like (), [], or {}."""
        def sanitize_line(line: str) -> str:
            stripped = line.lstrip()
            if not stripped or stripped.startswith(
                ("%%", "flowchart", "graph", "subgraph", "end", "style", "classDef", "class", "click")
            ):
                return line

            out = []
            i = 0
            n = len(line)
            while i < n:
                # Match a node ID immediately followed by '[' or '{'
                m = re.match(r"([A-Za-z0-9_]+)([\[{])", line[i:])
                if m and (i == 0 or not (line[i - 1].isalnum() or line[i - 1] == "_")):
                    node_id = m.group(1)
                    open_ch = m.group(2)
                    close_ch = "]" if open_ch == "[" else "}"
                    start = i + len(m.group(0))

                    # Find matching closing bracket/brace using depth tracking
                    depth = 1
                    j = start
                    while j < n and depth > 0:
                        if line[j] == open_ch:
                            depth += 1
                        elif line[j] == close_ch:
                            depth -= 1
                        j += 1

                    if depth == 0:
                        label = line[start : j - 1]
                        if not (label.startswith('"') and label.endswith('"')) and any(
                            ch in label for ch in '()[]{}"'
                        ):
                            safe_label = label.replace('"', "'")
                            out.append(f'{node_id}{open_ch}"{safe_label}"{close_ch}')
                        else:
                            out.append(line[i:j])
                        i = j
                        continue

                out.append(line[i])
                i += 1
            return "".join(out)

        return "\n".join(sanitize_line(line) for line in code.splitlines())

    @staticmethod
    def _find_mmdc() -> Optional[str]:
        """Locate mmdc in PATH or default Windows npm global directory."""
        found = shutil.which("mmdc") or shutil.which("mmdc.cmd")
        if found:
            return found
        appdata = os.environ.get("APPDATA", "")
        candidate = os.path.join(appdata, "npm", "mmdc.cmd")
        if os.path.isfile(candidate):
            return candidate
        return None

    @staticmethod
    def _crop_png_margins(png_bytes: bytes, pad: int = 8) -> bytes:
        """Trim empty transparent or solid-color margins from the mmdc-rendered PNG."""
        img = QImage.fromData(png_bytes)
        if img.isNull():
            return png_bytes

        rgba = img.convertToFormat(QImage.Format.Format_RGBA8888)
        w, h = rgba.width(), rgba.height()
        bpl = rgba.bytesPerLine()
        raw = bytes(rgba.constBits())

        if raw[3] < 10:
            # Transparent background: ignore RGB noise and check alpha channel only
            def row_is_empty(y: int) -> bool:
                alphas = raw[y * bpl + 3 : y * bpl + w * 4 : 4]
                return max(alphas) < 10

            def pixel_is_content(row: bytes, x: int) -> bool:
                return row[x * 4 + 3] >= 10
        else:
            # Solid background: allow slight color tolerance
            bg_r, bg_g, bg_b = raw[0], raw[1], raw[2]
            bg_row = raw[0:4] * w

            def row_is_empty(y: int) -> bool:
                row = raw[y * bpl : y * bpl + w * 4]
                if row == bg_row:
                    return True
                for x in range(0, w * 4, 4):
                    if (
                        abs(row[x] - bg_r) > 6
                        or abs(row[x + 1] - bg_g) > 6
                        or abs(row[x + 2] - bg_b) > 6
                    ):
                        return False
                return True

            def pixel_is_content(row: bytes, x: int) -> bool:
                idx = x * 4
                return (
                    abs(row[idx] - bg_r) > 6
                    or abs(row[idx + 1] - bg_g) > 6
                    or abs(row[idx + 2] - bg_b) > 6
                )

        top = 0
        while top < h and row_is_empty(top):
            top += 1
        if top == h:
            return png_bytes

        bottom = h - 1
        while bottom > top and row_is_empty(bottom):
            bottom -= 1

        left, right = w - 1, 0
        for y in range(top, bottom + 1):
            row = raw[y * bpl : y * bpl + w * 4]
            for x in range(left):
                if pixel_is_content(row, x):
                    left = x
                    break
            for x in range(w - 1, right, -1):
                if pixel_is_content(row, x):
                    right = x
                    break

        x0 = max(0, left - pad)
        y0 = max(0, top - pad)
        x1 = min(w - 1, right + pad)
        y1 = min(h - 1, bottom + pad)

        cropped = img.copy(x0, y0, x1 - x0 + 1, y1 - y0 + 1)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        cropped.save(buf, "PNG")
        return bytes(buf.data())

    def run(self):
        # 1. Try local mermaid-cli (mmdc) first for offline/private binary analysis
        mmdc_path = self._find_mmdc()
        if mmdc_path:
            png_bytes, err = self._render_local_mmdc(mmdc_path)
            if png_bytes:
                self.finished_render.emit(self.cache_key, png_bytes, "")
                return
            if not self.use_online_fallback:
                self.finished_render.emit(self.cache_key, b"", err)
                return

        # 2. Optional fallback to mermaid.ink API (disabled by default)
        if self.use_online_fallback:
            png_bytes, err = self._render_mermaid_ink()
            if png_bytes:
                self.finished_render.emit(self.cache_key, png_bytes, "")
                return
            self.finished_render.emit(self.cache_key, b"", err)
            return

        self.finished_render.emit(
            self.cache_key,
            b"",
            "Local 'mmdc' not found. Install it with: npm.cmd install -g @mermaid-js/mermaid-cli",
        )

    def _render_local_mmdc(self, mmdc_path: str) -> tuple[Optional[bytes], str]:
        in_file = None
        out_file = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".mmd", delete=False, encoding="utf-8") as f:
                f.write(self.mermaid_code)
                in_file = f.name

            out_file = in_file + ".png"
            cmd = [
                mmdc_path,
                "-i", in_file,
                "-o", out_file,
                "-t", "dark",
                "-b", "transparent",
            ]
            kwargs = {"capture_output": True, "text": True, "timeout": 30}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

            result = subprocess.run(cmd, **kwargs)
            if result.returncode == 0 and os.path.exists(out_file):
                with open(out_file, "rb") as img_f:
                    return self._crop_png_margins(img_f.read()), ""
            err_detail = (result.stderr or result.stdout or f"exit code {result.returncode}").strip()
            return None, f"Local mmdc failed: {err_detail}"
        except Exception as e:
            return None, f"Local mmdc error: {e}"
        finally:
            for path in (in_file, out_file):
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

    def _render_mermaid_ink(self) -> tuple[Optional[bytes], str]:
        try:
            encoded = base64.urlsafe_b64encode(self.mermaid_code.encode("utf-8")).decode("ascii")
            url = f"https://mermaid.ink/img/{encoded}?theme=dark&bgColor=1e1e1e"
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (BinAssist-Mermaid/1.0)",
                    "Accept": "image/png",
                },
            )
            ctx = ssl._create_unverified_context()
            with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
                return resp.read(), ""
        except Exception as e:
            return None, f"Mermaid render failed: {type(e).__name__}: {e}"


class ZoomableGraphicsView(QGraphicsView):
    """QGraphicsView with mouse-wheel zoom (under cursor) and click-drag panning."""

    zoom_changed = Signal(int)  # Emits current zoom percentage

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._pixmap_item: Optional[QGraphicsPixmapItem] = None
        self._zoom_factor = 1.0

        self.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
        )
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setStyleSheet("background-color: #1e1e1e; border: 1px solid #3c3c3c;")

    def set_image_bytes(self, png_bytes: bytes):
        self._scene.clear()
        self._pixmap_item = None
        pixmap = QPixmap()
        if pixmap.loadFromData(png_bytes):
            self._pixmap_item = self._scene.addPixmap(pixmap)
            self._scene.setSceneRect(self._pixmap_item.boundingRect())
            self.fit_to_view()

    def clear_image(self):
        self._scene.clear()
        self._pixmap_item = None
        self._zoom_factor = 1.0
        self.zoom_changed.emit(100)

    def wheelEvent(self, event):
        if not self._pixmap_item:
            return
        delta = event.angleDelta().y()
        if delta > 0:
            self.zoom_in()
        elif delta < 0:
            self.zoom_out()

    def zoom_in(self):
        self._apply_zoom(1.15)

    def zoom_out(self):
        self._apply_zoom(1.0 / 1.15)

    def reset_zoom(self):
        if not self._pixmap_item:
            return
        self.resetTransform()
        self._zoom_factor = 1.0
        self.zoom_changed.emit(100)

    def fit_to_view(self):
        if not self._pixmap_item:
            return
        self.fitInView(self._pixmap_item, Qt.AspectRatioMode.KeepAspectRatio)
        self._zoom_factor = self.transform().m11()
        self.zoom_changed.emit(int(self._zoom_factor * 100))

    def _apply_zoom(self, factor: float):
        if not self._pixmap_item:
            return
        new_zoom = self._zoom_factor * factor
        if 0.1 <= new_zoom <= 10.0:
            self.scale(factor, factor)
            self._zoom_factor = new_zoom
            self.zoom_changed.emit(int(self._zoom_factor * 100))


class MermaidDiagramPanel(QGroupBox):
    """Collapsible subview for displaying and zooming Mermaid diagrams."""

    closed = Signal()

    def __init__(self, parent=None):
        super().__init__("Mermaid Diagram", parent)
        self.setVisible(False)
        self._diagrams: list[dict] = []  # [{"bytes": b"...", "error": "", "loading": False}]

        layout = QVBoxLayout(self)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(4)

        # Toolbar
        toolbar = QHBoxLayout()
        self.diagram_selector = QComboBox()
        self.diagram_selector.setVisible(False)
        self.diagram_selector.currentIndexChanged.connect(self._display_diagram)

        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color: #aaa; font-style: italic;")

        self.zoom_out_btn = QPushButton("−")
        self.zoom_out_btn.setFixedSize(24, 22)
        self.zoom_out_btn.setToolTip("Zoom Out")

        self.zoom_label = QLabel("100%")
        self.zoom_label.setFixedWidth(40)
        self.zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.zoom_in_btn = QPushButton("+")
        self.zoom_in_btn.setFixedSize(24, 22)
        self.zoom_in_btn.setToolTip("Zoom In")

        self.fit_btn = QPushButton("Fit")
        self.fit_btn.setFixedHeight(22)
        self.fit_btn.setToolTip("Fit diagram to panel")

        self.reset_btn = QPushButton("100%")
        self.reset_btn.setFixedHeight(22)
        self.reset_btn.setToolTip("Reset zoom to 100%")

        self.close_btn = QPushButton("\u00d7")
        self.close_btn.setFixedSize(22, 22)
        self.close_btn.setToolTip("Close diagram panel")

        toolbar.addWidget(self.diagram_selector)
        toolbar.addWidget(self.status_label)
        toolbar.addStretch()
        toolbar.addWidget(self.zoom_out_btn)
        toolbar.addWidget(self.zoom_label)
        toolbar.addWidget(self.zoom_in_btn)
        toolbar.addWidget(self.fit_btn)
        toolbar.addWidget(self.reset_btn)
        toolbar.addWidget(self.close_btn)
        layout.addLayout(toolbar)

        # Zoomable graphics view
        self.graphics_view = ZoomableGraphicsView(self)
        self.graphics_view.setMinimumHeight(180)
        layout.addWidget(self.graphics_view)

        # Wire controls
        self.zoom_in_btn.clicked.connect(self.graphics_view.zoom_in)
        self.zoom_out_btn.clicked.connect(self.graphics_view.zoom_out)
        self.fit_btn.clicked.connect(self.graphics_view.fit_to_view)
        self.reset_btn.clicked.connect(self.graphics_view.reset_zoom)
        self.close_btn.clicked.connect(self._on_close)
        self.graphics_view.zoom_changed.connect(lambda pct: self.zoom_label.setText(f"{pct}%"))

    def set_diagrams(self, diagrams: list[dict]):
        """Update the list of rendered/loading diagrams from MermaidTextBrowser."""
        self._diagrams = diagrams
        if not diagrams:
            self.clear()
            return

        prev_idx = max(0, self.diagram_selector.currentIndex())
        self.diagram_selector.blockSignals(True)
        self.diagram_selector.clear()
        for i in range(len(diagrams)):
            self.diagram_selector.addItem(f"Diagram #{i + 1}")
        self.diagram_selector.setVisible(len(diagrams) > 1)
        target_idx = min(prev_idx, len(diagrams) - 1)
        self.diagram_selector.setCurrentIndex(target_idx)
        self.diagram_selector.blockSignals(False)

        self._display_diagram(target_idx)

    def select_diagram(self, index: int):
        if 0 <= index < len(self._diagrams):
            self.diagram_selector.setCurrentIndex(index)
            self._display_diagram(index)

    def _display_diagram(self, index: int):
        if not (0 <= index < len(self._diagrams)):
            return
        item = self._diagrams[index]
        if item.get("bytes"):
            self.status_label.setText("")
            self.graphics_view.set_image_bytes(item["bytes"])
        elif item.get("error"):
            self.graphics_view.clear_image()
            self.status_label.setText(f"Error: {item['error']}")
        else:
            self.graphics_view.clear_image()
            self.status_label.setText("Rendering Mermaid diagram...")

    def clear(self):
        self._diagrams = []
        self.diagram_selector.clear()
        self.diagram_selector.setVisible(False)
        self.status_label.setText("")
        self.graphics_view.clear_image()
        self.setVisible(False)

    def _on_close(self):
        self.setVisible(False)
        self.closed.emit()


class MermaidTextBrowser(QTextBrowser):
    """
    Drop-in replacement for StreamingMarkdownBrowser / QTextBrowser
    that renders Mermaid flowcharts locally and supports live LLM streaming.
    """

    diagrams_updated = Signal(list)  # Emits list of {"bytes": bytes, "error": str, "loading": bool}

    def __init__(self, parent=None, use_online_fallback: bool = False, inline_diagrams: bool = True):
        super().__init__(parent)
        self.setOpenLinks(False)
        self.use_online_fallback = use_online_fallback
        self.inline_diagrams = inline_diagrams

        self._raw_markdown: str = ""
        self._markdown_source: str = ""
        self._committed_html: str = ""
        self._image_cache: Dict[str, str] = {}        # cache_key -> base64 PNG string
        self._raw_image_cache: Dict[str, bytes] = {}  # cache_key -> raw PNG bytes
        self._error_cache: Dict[str, str] = {}        # cache_key -> error message
        self._active_workers: Dict[str, MermaidRenderWorker] = {}
        self._html_postprocessor = None

        # Debounce timer to avoid re-rendering on every single streamed LLM token
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(150)
        self._render_timer.timeout.connect(self._render_content)

    def set_html_postprocessor(self, func):
        """Optional callable(html: str) -> str applied before displaying HTML."""
        self._html_postprocessor = func

    # --- StreamingMarkdownBrowser compatibility API ---

    def reset_streaming(self):
        """Reset streaming state before a new LLM response starts."""
        self._render_timer.stop()
        self._raw_markdown = ""
        self._markdown_source = ""
        self._committed_html = ""
        self.diagrams_updated.emit([])
        super().clear()

    def apply_render_update(self, update):
        """Handle incremental or full RenderUpdate objects from StreamingRenderer."""
        scrollbar = self.verticalScrollBar()
        at_bottom = scrollbar.value() >= scrollbar.maximum() - 10 if scrollbar else True
        prev_pos = scrollbar.value() if scrollbar else 0

        full_html = getattr(update, "full_html", None) or getattr(update, "html", None)
        if getattr(update, "is_full", False) and full_html is not None:
            self._committed_html = full_html
            display_html = full_html
        else:
            committed = getattr(update, "committed_html", "") or ""
            pending = getattr(update, "pending_html", "") or ""
            if committed:
                self._committed_html += committed
            display_html = self._committed_html + pending

        if self._html_postprocessor:
            display_html = self._html_postprocessor(display_html)

        super().setHtml(display_html)

        if scrollbar:
            if at_bottom:
                scrollbar.setValue(scrollbar.maximum())
            else:
                scrollbar.setValue(prev_pos)

    def append_chunk(self, chunk: str):
        """Append a streamed markdown chunk and schedule a debounced render."""
        if not chunk:
            return
        self._raw_markdown += chunk
        self._markdown_source = self._raw_markdown
        self._render_timer.start()

    def finish_streaming(self):
        """Flush any pending debounced render once streaming completes."""
        self._render_timer.stop()
        self._render_content()

    def flush(self):
        """Alias for finish_streaming."""
        self.finish_streaming()

    def set_markdown_source(self, markdown_text: str):
        """Store the backing markdown source for copy and Mermaid rendering."""
        self._raw_markdown = markdown_text or ""
        self._markdown_source = self._raw_markdown

    # --- Standard Qt API overrides for drop-in compatibility ---

    def setMarkdown(self, text: str):
        self._raw_markdown = text or ""
        self._markdown_source = self._raw_markdown
        self._render_timer.start()

    def setPlainText(self, text: str):
        self._raw_markdown = text or ""
        self._markdown_source = self._raw_markdown
        self._render_timer.start()

    def setHtml(self, text: str):
        """
        If the backing markdown contains Mermaid blocks, render via the
        Mermaid pipeline instead of displaying raw fenced code HTML.
        """
        if self._raw_markdown and MERMAID_BLOCK_RE.search(self._raw_markdown):
            self._render_timer.start()
        else:
            self.diagrams_updated.emit([])
            super().setHtml(text)

    def clear(self):
        self._render_timer.stop()
        self._raw_markdown = ""
        self._markdown_source = ""
        self._committed_html = ""
        self.diagrams_updated.emit([])
        super().clear()

    def toPlainText(self) -> str:
        return self._raw_markdown

    def keyPressEvent(self, event):
        """Intercept Ctrl+C to copy raw markdown when available."""
        if event.matches(QKeySequence.Copy) and self._markdown_source:
            QApplication.clipboard().setText(self._markdown_source)
        else:
            super().keyPressEvent(event)

    # --- Rendering logic ---

    def _get_cache_key(self, code: str) -> str:
        return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()

    def _render_content(self):
        scrollbar = self.verticalScrollBar()
        at_bottom = scrollbar.value() >= scrollbar.maximum() - 10 if scrollbar else True
        prev_pos = scrollbar.value() if scrollbar else 0

        diagrams_payload: list[dict] = []

        def replace_mermaid(match: re.Match) -> str:
            code = match.group(1).strip()
            if not code:
                return ""

            idx = len(diagrams_payload)
            key = self._get_cache_key(code)

            if key in self._raw_image_cache:
                diagrams_payload.append({"bytes": self._raw_image_cache[key], "error": "", "loading": False})
                if self.inline_diagrams:
                    b64_img = self._image_cache[key]
                    return (
                        f'<div style="margin: 4px 0; text-align: center; line-height: 100%;">'
                        f'<img src="data:image/png;base64,{b64_img}" />'
                        f"</div>"
                    )
                return (
                    f'<div style="margin: 6px 0; padding: 6px 10px; border: 1px solid #3c5a78; '
                    f'border-radius: 4px; background-color: #1e2a38;">'
                    f'<a href="mermaid://view/{idx}" style="color: #6cb6ff; text-decoration: none;">'
                    f'&#128202; View Mermaid Diagram #{idx + 1} in Diagram Panel</a></div>'
                )

            if key in self._error_cache:
                err = self._error_cache[key]
                diagrams_payload.append({"bytes": b"", "error": err, "loading": False})
                return (
                    f'<div style="color: #ff6b6b; border: 1px solid #ff6b6b; padding: 6px; margin: 8px 0;">'
                    f"<b>Mermaid Error:</b> {html.escape(err)}<pre>{html.escape(code)}</pre></div>"
                )

            diagrams_payload.append({"bytes": b"", "error": "", "loading": True})
            # Kick off background render if not already running
            if key not in self._active_workers:
                worker = MermaidRenderWorker(key, code, self.use_online_fallback, self)
                worker.finished_render.connect(self._on_render_finished)
                self._active_workers[key] = worker
                worker.start()

            return (
                '<div style="color: #888; font-style: italic; padding: 8px; '
                'border: 1px dashed #555; margin: 8px 0;">Rendering Mermaid diagram...</div>'
            )

        processed_md = MERMAID_BLOCK_RE.sub(replace_mermaid, self._raw_markdown)
        self.diagrams_updated.emit(diagrams_payload)

        if HAS_MARKDOWN:
            html_body = markdown.markdown(
                processed_md,
                extensions=["fenced_code", "tables", "nl2br"],
            )
        else:
            html_body = f"<pre>{html.escape(processed_md)}</pre>"

        if self._html_postprocessor:
            html_body = self._html_postprocessor(html_body)

        feedback_html = """
        <div style='text-align: center; margin-top: 20px; padding-top: 10px; border-top: 1px solid #444;'>
            <a href='rlhf://upvote' style='text-decoration: none; color: #888; margin-right: 15px; font-size: 14px;'>👍</a>
            <a href='rlhf://downvote' style='text-decoration: none; color: #888; margin-right: 15px; font-size: 14px;'>👎</a>
        </div>
        """

        styled_html = f"""
        <html>
        <head>
        <style>
            body {{
                font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                font-size: 13px;
            }}
            pre, code {{
                background-color: #2b2b2b;
                padding: 2px 4px;
                border-radius: 4px;
                font-family: monospace;
            }}
            pre {{
                padding: 8px;
                overflow-x: auto;
            }}
            table {{
                border-collapse: collapse;
                margin: 8px 0;
            }}
            th, td {{
                border: 1px solid #555;
                padding: 4px 8px;
            }}
        </style>
        </head>
        <body>
            {html_body}
            {feedback_html}
        </body>
        </html>
        """

        super().setHtml(styled_html)

        if scrollbar:
            if at_bottom:
                scrollbar.setValue(scrollbar.maximum())
            else:
                scrollbar.setValue(prev_pos)

    def _on_render_finished(self, cache_key: str, png_bytes: bytes, error_msg: str):
        worker = self._active_workers.pop(cache_key, None)
        if worker:
            worker.deleteLater()

        if png_bytes:
            self._raw_image_cache[cache_key] = png_bytes
            self._image_cache[cache_key] = base64.b64encode(png_bytes).decode("ascii")
        else:
            self._error_cache[cache_key] = error_msg or "Unknown rendering error"

        self._render_content()