#!/usr/bin/env python3

import re
from urllib.parse import quote, unquote

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QTextBrowser, QTextEdit, QLineEdit, QSizePolicy, QCheckBox,
    QApplication, QGroupBox, QGridLayout, QSplitter, QFrame, QStackedWidget
)
from PySide6.QtCore import Signal, Qt, QTimer
from PySide6.QtGui import QKeySequence, QFontDatabase, QShortcut
from .mermaid_browser import MermaidTextBrowser, MermaidDiagramPanel
from .streaming_markdown_browser import StreamingMarkdownBrowser
from ..services.streaming.streaming_renderer import MARKDOWN_CSS, render_markdown_to_html


class MarkdownCopyBrowser(QTextBrowser):
    """
    QTextBrowser subclass that copies the backing markdown source.

    When the user presses Ctrl+C or uses the context menu to copy, this widget
    copies the original markdown text rather than the rendered HTML.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._markdown_source = ""

    def set_markdown_source(self, markdown_text: str):
        """Store the markdown source for copy operations"""
        self._markdown_source = markdown_text

    def _copy_markdown(self):
        """Copy the markdown source to clipboard"""
        if self._markdown_source:
            QApplication.clipboard().setText(self._markdown_source)

    def keyPressEvent(self, event):
        """Intercept Ctrl+C to copy markdown"""
        if event.matches(QKeySequence.Copy):
            self._copy_markdown()
        else:
            super().keyPressEvent(event)

    def contextMenuEvent(self, event):
        """Override context menu to replace Copy action with markdown copy"""
        menu = self.createStandardContextMenu()

        # Find and replace the Copy action
        for action in menu.actions():
            if action.text().replace('&', '') == 'Copy':
                action.triggered.disconnect()
                action.triggered.connect(self._copy_markdown)
                break

        menu.exec(event.globalPos())
        menu.deleteLater()


class ExplainMermaidBrowser(MermaidTextBrowser):
    """
    MermaidTextBrowser subclass for the Explain Function view.

    Renders Mermaid flowcharts via BinAssist's MermaidTextBrowser (routing
    rendered diagrams to the separate zoomable panel) while preserving raw
    Markdown copy behavior (Ctrl+C and context menu).
    """

    def __init__(self, parent=None):
        super().__init__(parent, inline_diagrams=False)
        self._markdown_source = ""

    def set_markdown_source(self, markdown_text: str):
        """Store the markdown source for copy operations"""
        self._markdown_source = markdown_text
        if hasattr(super(), "set_markdown_source"):
            super().set_markdown_source(markdown_text)

    def _copy_markdown(self):
        """Copy the markdown source to clipboard"""
        if self._markdown_source:
            QApplication.clipboard().setText(self._markdown_source)

    def keyPressEvent(self, event):
        """Intercept Ctrl+C to copy markdown"""
        if event.matches(QKeySequence.Copy):
            self._copy_markdown()
        else:
            super().keyPressEvent(event)

    def contextMenuEvent(self, event):
        """Override context menu to replace Copy action with markdown copy"""
        menu = self.createStandardContextMenu()

        for action in menu.actions():
            if action.text().replace('&', '') == 'Copy':
                action.triggered.disconnect()
                action.triggered.connect(self._copy_markdown)
                break

        menu.exec(event.globalPos())
        menu.deleteLater()


class ExplainTabView(QWidget):
    # Signals for controller communication
    explain_function_requested = Signal()
    explain_line_requested = Signal()
    stop_function_requested = Signal()
    stop_line_requested = Signal()
    clear_requested = Signal()
    edit_mode_changed = Signal(bool)
    rag_enabled_changed = Signal(bool)
    mcp_enabled_changed = Signal(bool)
    # RLHF feedback signals
    rlhf_feedback_requested = Signal(bool)  # True for upvote, False for downvote
    # Line explanation panel signals
    line_explanation_closed = Signal()  # Emitted when user clicks close button
    # Navigation signals
    navigate_to_address_requested = Signal(int)
    navigate_to_function_requested = Signal(str)

    def __init__(self):
        super().__init__()
        self.is_edit_mode = False
        self.function_query_running = False
        self.line_query_running = False
        self.markdown_content = "No explanation available. Click 'Explain Function' or 'Explain Line' to generate content."
        self.line_markdown_content = ""  # Separate content for line explanation
        self.setup_ui()

    def setup_ui(self):
        layout = QVBoxLayout()
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(5)

        # Top row - Current Offset and Edit/Save button
        self.create_top_row(layout)

        # Vertical splitter: [0] side-by-side content/diagram, [1] line explanation, [2] security panel
        self.main_splitter = QSplitter(Qt.Vertical)

        # Horizontal splitter: [0] explanation text/editor (left), [1] Mermaid diagram (right)
        self.content_splitter = QSplitter(Qt.Horizontal)

        # Main text widget - HTML browser/Markdown editor inside a QStackedWidget
        self.create_main_text_widget()

        # Mermaid diagram subview (initially hidden)
        self.create_mermaid_panel()

        self.content_splitter.addWidget(self.explain_stack)
        self.content_splitter.addWidget(self.mermaid_panel)
        self.content_splitter.setStretchFactor(0, 3)  # Explanation text (left)
        self.content_splitter.setStretchFactor(1, 2)  # Mermaid diagram (right)

        # Line explanation panel (initially hidden)
        self.create_line_explanation_panel()

        # Security analysis panel (created before adding to splitter)
        self.create_security_panel()

        # Add widgets to vertical splitter
        self.main_splitter.addWidget(self.content_splitter)
        self.main_splitter.addWidget(self.line_explanation_group)
        self.main_splitter.addWidget(self.security_group)

        # Set initial vertical splitter sizes
        self.main_splitter.setSizes([400, 0, 160])
        self.main_splitter.setStretchFactor(0, 3)  # Explanation + Mermaid row
        self.main_splitter.setStretchFactor(1, 1)  # Line explanation
        self.main_splitter.setStretchFactor(2, 0)  # Security panel — doesn't compete for extra space

        layout.addWidget(self.main_splitter)

        # Bottom row - Action buttons
        self.create_bottom_row(layout)

        self.setLayout(layout)

    def create_top_row(self, parent_layout):
        top_row = QHBoxLayout()

        # Size-constrained and left-justified labels
        offset_label = QLabel("Current Offset:")
        offset_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        offset_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)

        self.current_offset_label = QLabel("0x0")
        self.current_offset_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.current_offset_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)

        # RAG and MCP checkboxes
        self.rag_checkbox = QCheckBox("RAG")
        self.rag_checkbox.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.rag_checkbox.setChecked(False)  # Default disabled
        self.rag_checkbox.toggled.connect(self.rag_enabled_changed.emit)

        self.mcp_checkbox = QCheckBox("MCP")
        self.mcp_checkbox.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.mcp_checkbox.setChecked(False)  # Default disabled
        self.mcp_checkbox.toggled.connect(self.mcp_enabled_changed.emit)

        # Size-constrained Edit button
        self.edit_save_button = QPushButton("Edit")
        self.edit_save_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.edit_save_button.clicked.connect(self.toggle_edit_mode)

        top_row.addWidget(offset_label)
        top_row.addWidget(self.current_offset_label)
        top_row.addStretch()  # Push checkboxes and button to the right
        top_row.addWidget(self.rag_checkbox)
        top_row.addWidget(self.mcp_checkbox)
        top_row.addWidget(self.edit_save_button)

        parent_layout.addLayout(top_row)

    def create_main_text_widget(self):
        # HTML browser for read-only mode with Mermaid flowchart extraction
        self.explain_browser = ExplainMermaidBrowser()
        self.explain_browser.set_markdown_source(self.markdown_content)
        self.explain_browser.setHtml(self.markdown_to_html(self.markdown_content))
        self.explain_browser.anchorClicked.connect(self._on_anchor_clicked)
        # Prevent default navigation for custom protocols
        self.explain_browser.setOpenLinks(False)
        self.explain_browser.set_html_postprocessor(self._linkify_bn_references)

        # Text editor for edit mode
        self.explain_editor = QTextEdit()
        self.explain_editor.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.explain_editor.setPlainText(self.markdown_content)

        # ESC key discards edits and returns to view mode
        esc_shortcut = QShortcut(QKeySequence(Qt.Key_Escape), self.explain_editor)
        esc_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        esc_shortcut.activated.connect(self.cancel_edit_mode)

        # Stack browser and editor so toggling edit mode keeps splitter sizes intact
        self.explain_stack = QStackedWidget()
        self.explain_stack.addWidget(self.explain_browser)
        self.explain_stack.addWidget(self.explain_editor)
        self.explain_stack.setCurrentWidget(self.explain_browser)

    def create_mermaid_panel(self):
        """Create the collapsible, zoomable Mermaid diagram subview."""
        self.mermaid_panel = MermaidDiagramPanel()
        self.explain_browser.diagrams_updated.connect(self._on_diagrams_updated)

    def create_line_explanation_panel(self):
        """Create the line explanation panel (collapsible, dismissable)"""
        self.line_explanation_group = QGroupBox("Line Explanation")
        self.line_explanation_group.setVisible(False)  # Initially hidden

        line_layout = QVBoxLayout()
        line_layout.setContentsMargins(5, 5, 5, 5)
        line_layout.setSpacing(3)

        # Header row with close button
        header_row = QHBoxLayout()
        header_row.addStretch()
        self.line_close_button = QPushButton("\u00d7")  # × symbol
        self.line_close_button.setFixedSize(20, 20)
        self.line_close_button.setToolTip("Close line explanation panel")
        self.line_close_button.clicked.connect(self._on_line_close_clicked)
        header_row.addWidget(self.line_close_button)
        line_layout.addLayout(header_row)

        # Line explanation browser
        self.line_explanation_browser = MarkdownCopyBrowser()
        self.line_explanation_browser.setOpenLinks(False)
        self.line_explanation_browser.anchorClicked.connect(self._on_anchor_clicked)
        line_layout.addWidget(self.line_explanation_browser)

        self.line_explanation_group.setLayout(line_layout)

    def create_bottom_row(self, parent_layout):
        bottom_row = QHBoxLayout()

        self.explain_function_button = QPushButton("Explain Function")
        self.explain_line_button = QPushButton("Explain Line")
        self.clear_button = QPushButton("Clear")

        # Connect button signals
        self.explain_function_button.clicked.connect(self._on_explain_function_clicked)
        self.explain_line_button.clicked.connect(self._on_explain_line_clicked)
        self.clear_button.clicked.connect(self.clear_requested.emit)

        bottom_row.addWidget(self.explain_function_button)
        bottom_row.addWidget(self.explain_line_button)
        bottom_row.addWidget(self.clear_button)

        parent_layout.addLayout(bottom_row)

    def create_security_panel(self):
        """Create the security analysis panel (added to splitter by setup_ui)."""
        self.security_group = QGroupBox("Security Analysis")
        self.security_group.setVisible(False)

        grid = QGridLayout()
        grid.setContentsMargins(8, 6, 8, 6)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(2)

        self.risk_label = QLabel("Risk: —")
        self.category_label = QLabel("Category: —")
        self.activity_label = QLabel("Activity: —")
        self.flags_label = QLabel("Flags: None")
        self.flags_label.setWordWrap(True)
        self.network_label = QLabel("Network APIs")
        self.file_label = QLabel("File I/O APIs")

        self.network_text = QTextEdit()
        self.network_text.setReadOnly(True)
        self.network_text.setMinimumHeight(36)
        self.network_text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.network_text.setLineWrapMode(QTextEdit.NoWrap)

        self.file_text = QTextEdit()
        self.file_text.setReadOnly(True)
        self.file_text.setMinimumHeight(36)
        self.file_text.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.file_text.setLineWrapMode(QTextEdit.NoWrap)

        grid.addWidget(self.risk_label, 0, 0)
        grid.addWidget(self.category_label, 0, 1)
        grid.addWidget(self.activity_label, 1, 0, 1, 2)
        grid.addWidget(self.flags_label, 2, 0, 1, 2)
        grid.addWidget(self.network_label, 3, 0)
        grid.addWidget(self.file_label, 3, 1)
        grid.addWidget(self.network_text, 4, 0)
        grid.addWidget(self.file_text, 4, 1)

        # Let API text area row grow when the panel is resized
        for r in range(0, 4):
            grid.setRowStretch(r, 0)
        grid.setRowStretch(4, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        self.security_group.setLayout(grid)

    def toggle_edit_mode(self):
        # Prevent edit mode changes during query execution
        if self.function_query_running or self.line_query_running:
            return

        self.is_edit_mode = not self.is_edit_mode

        if self.is_edit_mode:
            # Switch to edit mode
            self.explain_editor.setPlainText(self.markdown_content)
            self.explain_stack.setCurrentWidget(self.explain_editor)
            self.edit_save_button.setText("Save")
        else:
            # Switch to read mode (save)
            self.markdown_content = self.explain_editor.toPlainText()
            self.explain_browser.set_markdown_source(self.markdown_content)
            self.explain_browser.setHtml(self.markdown_to_html(self.markdown_content))
            self.explain_stack.setCurrentWidget(self.explain_browser)
            self.edit_save_button.setText("Edit")

        self.edit_mode_changed.emit(self.is_edit_mode)

    def cancel_edit_mode(self):
        """Discard edits and return to view mode without saving"""
        if not self.is_edit_mode:
            return
        self.is_edit_mode = False
        self.explain_stack.setCurrentWidget(self.explain_browser)
        self.edit_save_button.setText("Edit")

    def set_current_offset(self, offset_hex):
        """Update the displayed current offset"""
        self.current_offset_label.setText(offset_hex)

    def set_explanation_content(self, markdown_text):
        """Set the explanation content (in Markdown format)"""
        self.markdown_content = markdown_text
        if not self.is_edit_mode:
            # Check if user is near the bottom before updating
            should_auto_scroll = self._should_auto_scroll_to_bottom()
            scrollbar = self.explain_browser.verticalScrollBar()
            old_value = scrollbar.value() if scrollbar else 0

            # Store markdown source for copy operations
            self.explain_browser.set_markdown_source(markdown_text)

            # Render HTML (MermaidTextBrowser extracts mermaid blocks and emits diagrams_updated)
            self.explain_browser.setHtml(self.markdown_to_html(markdown_text))

            # Defer scroll restoration until after Qt processes the layout change
            if should_auto_scroll:
                QTimer.singleShot(0, self._scroll_to_bottom)
            else:
                def restore_scroll():
                    if scrollbar:
                        scrollbar.setValue(old_value)
                QTimer.singleShot(0, restore_scroll)
        else:
            self.explain_editor.setPlainText(markdown_text)

    def update_security_info(self, risk_level, category, activity_profile, security_flags, network_apis, file_io_apis):
        """Update the security analysis panel."""
        self.risk_label.setText(f"Risk: {risk_level or '—'}")
        self.category_label.setText(f"Category: {category or '—'}")
        self.activity_label.setText(f"Activity: {activity_profile or '—'}")

        flags_text = ", ".join(security_flags) if security_flags else "None"
        self.flags_label.setText(f"Flags: {flags_text}")

        self.network_text.setPlainText("\n".join(network_apis) if network_apis else "(none detected)")
        self.file_text.setPlainText("\n".join(file_io_apis) if file_io_apis else "(none detected)")

        has_data = bool(risk_level or category or activity_profile or security_flags or network_apis or file_io_apis)
        self.security_group.setVisible(has_data)

    def clear_security_info(self):
        """Clear and hide the security analysis panel."""
        self.risk_label.setText("Risk: —")
        self.category_label.setText("Category: —")
        self.activity_label.setText("Activity: —")
        self.flags_label.setText("Flags: None")
        self.network_text.clear()
        self.file_text.clear()
        self.security_group.setVisible(False)

    def is_rag_enabled(self):
        """Get the current state of the RAG checkbox"""
        return self.rag_checkbox.isChecked()

    def is_mcp_enabled(self):
        """Get the current state of the MCP checkbox"""
        return self.mcp_checkbox.isChecked()

    def set_rag_enabled(self, enabled):
        """Set the RAG checkbox state"""
        self.rag_checkbox.setChecked(enabled)

    def set_mcp_enabled(self, enabled):
        """Set the MCP checkbox state"""
        self.mcp_checkbox.setChecked(enabled)

    def get_explanation_content(self):
        """Get the current explanation content"""
        if self.is_edit_mode:
            return self.explain_editor.toPlainText()
        return self.markdown_content

    def clear_content(self):
        """Clear the explanation content and hide the diagram panel"""
        default_content = "No explanation available. Click 'Explain Function' or 'Explain Line' to generate content."
        self.mermaid_panel.clear()
        self.set_explanation_content(default_content)

    # Mermaid diagram panel methods

    def _ensure_mermaid_panel_visible(self):
        """Show the Mermaid panel on the right and allocate horizontal splitter space."""
        self.mermaid_panel.setVisible(True)
        sizes = self.content_splitter.sizes()
        if len(sizes) >= 2 and sizes[1] < 50:
            total_w = max(400, sum(sizes) or self.content_splitter.width())
            left_w = int(total_w * 0.55)
            right_w = total_w - left_w
            self.content_splitter.setSizes([left_w, right_w])

    def _on_diagrams_updated(self, diagrams: list):
        """Update and show the Mermaid diagram subview whenever diagrams are present."""
        if not diagrams:
            self.mermaid_panel.clear()
            return

        was_hidden = not self.mermaid_panel.isVisible()
        self.mermaid_panel.set_diagrams(diagrams)
        if was_hidden:
            self._ensure_mermaid_panel_visible()

    # Line explanation panel methods

    def set_line_explanation_content(self, markdown_text: str):
        """Set the line explanation content and show the panel"""
        self.line_markdown_content = markdown_text
        self.line_explanation_browser.set_markdown_source(markdown_text)
        self.line_explanation_browser.setHtml(self.markdown_to_html(markdown_text))
        self.line_explanation_group.setVisible(True)

        # Adjust vertical splitter to show line panel if hidden
        sizes = self.main_splitter.sizes()
        if len(sizes) >= 3 and sizes[1] < 50:
            security_size = sizes[2]
            remaining = max(100, sum(sizes) - security_size)
            self.main_splitter.setSizes([int(remaining * 0.6), int(remaining * 0.4), security_size])

    def clear_line_explanation(self):
        """Clear and hide the line explanation panel"""
        self.line_markdown_content = ""
        self.line_explanation_browser.set_markdown_source("")
        self.line_explanation_browser.setHtml("")
        self.line_explanation_group.setVisible(False)

    def get_line_explanation_content(self) -> str:
        """Get the current line explanation content"""
        return self.line_markdown_content

    def _on_line_close_clicked(self):
        """Handle close button click on line explanation panel"""
        self.clear_line_explanation()
        self.line_explanation_closed.emit()

    def _should_auto_scroll_to_bottom(self):
        """Check if we should auto-scroll to bottom (user is following the explanation)"""
        if not hasattr(self, 'explain_browser'):
            return True

        scrollbar = self.explain_browser.verticalScrollBar()
        if not scrollbar:
            return True

        current_pos = scrollbar.value()
        max_pos = scrollbar.maximum()

        if max_pos <= 0:
            return True

        return (max_pos - current_pos) <= 50

    def _scroll_to_bottom(self):
        """Scroll the text browser to the bottom"""
        if hasattr(self, 'explain_browser'):
            scrollbar = self.explain_browser.verticalScrollBar()
            if scrollbar:
                scrollbar.setValue(scrollbar.maximum())

    # Binary Ninja linkification & navigation helpers

    def _get_active_view_frame_and_bv(self):
        """Return (ViewFrame, BinaryView) for the active Binary Ninja window."""
        try:
            from binaryninjaui import UIContext
            ctx = UIContext.activeContext()
            if not ctx:
                return None, None
            vf = ctx.getCurrentViewFrame()
            if not vf:
                return None, None
            return vf, vf.getCurrentBinaryView()
        except Exception:
            return None, None

    def _get_known_function_names(self) -> list[str]:
        """Collect function names from the active BinaryView for exact linkification."""
        _, bv = self._get_active_view_frame_and_bv()
        if not bv:
            return []
        # Filter out very short names (< 3 chars) to avoid turning common words into links
        names = {f.name for f in bv.functions if f.name and len(f.name) >= 3}
        # Sort longest-first so longer names match before shorter prefixes
        return sorted(names, key=len, reverse=True)

    def _linkify_bn_references(self, html: str) -> str:
        """Convert hex addresses and function names in HTML text nodes into clickable links."""
        try:
            patterns = [
                # Hex addresses with at least 4 hex digits
                r"(?P<addr>\b0x[0-9a-fA-F]{4,16}\b)",
                # Standard auto-generated Binary Ninja / disassembler names
                r"(?P<auto_sym>\b(?:sub|fcn|loc|data|j_sub)_[0-9a-fA-F]{4,16}\b)",
            ]

            known_funcs = self._get_known_function_names()
            if known_funcs:
                escaped = "|".join(re.escape(name) for name in known_funcs)
                patterns.append(rf"(?P<func>(?<![\w$])(?:{escaped})(?![\w$]))")

            combined_re = re.compile("|".join(patterns))
            link_style = "color: #4da6ff; text-decoration: underline;"

            def _replace(match: re.Match) -> str:
                text = match.group(0)
                if match.group("addr"):
                    return f'<a href="bn-addr://{text}" style="{link_style}">{text}</a>'
                return f'<a href="bn-func://{quote(text)}" style="{link_style}">{text}</a>'

            # Split HTML into tags and text nodes so we never corrupt attributes or nest <a> tags
            tokens = re.split(r"(<[^>]+>)", html)
            skip_depth = 0
            skip_tags = ("a", "style", "script")
            out = []

            for token in tokens:
                if token.startswith("<"):
                    tag_match = re.match(r"<\s*(/?)\s*([a-zA-Z0-9]+)", token)
                    if tag_match:
                        is_closing = tag_match.group(1) == "/"
                        tag_name = tag_match.group(2).lower()
                        if tag_name in skip_tags:
                            skip_depth = max(0, skip_depth - 1) if is_closing else skip_depth + 1
                    out.append(token)
                elif skip_depth == 0:
                    out.append(combined_re.sub(_replace, token))
                else:
                    out.append(token)

            return "".join(out)
        except Exception as e:
            try:
                import binaryninja as bn
                bn.log_error(f"[BinAssist] Linkify error: {e}")
            except Exception:
                pass
            return html

    def _navigate_to_address(self, addr: int):
        """Navigate the active Binary Ninja code viewer to the given address."""
        self.navigate_to_address_requested.emit(addr)
        vf, bv = self._get_active_view_frame_and_bv()
        if not (vf and bv):
            try:
                import binaryninja as bn
                bn.log_warn(f"[BinAssist] Cannot navigate to {hex(addr)}: no active ViewFrame/BinaryView")
            except Exception:
                pass
            return

        # Try ViewFrame first, then BinaryView fallback
        if not vf.navigate(vf.getCurrentView(), addr):
            bv.navigate(bv.view, addr)

    def _navigate_to_function(self, func_name: str):
        """Resolve a function/symbol name and navigate the Binary Ninja code viewer to it."""
        self.navigate_to_function_requested.emit(func_name)
        vf, bv = self._get_active_view_frame_and_bv()
        if not (vf and bv):
            return

        target_addr = None

        # 1. Exact function match
        funcs = bv.get_functions_by_name(func_name)
        if funcs:
            target_addr = funcs[0].start
        else:
            # 2. Symbol lookup (covers data_, imported functions, labels)
            sym = bv.get_symbol_by_raw_name(func_name)
            if not sym:
                syms = bv.get_symbols_by_name(func_name)
                sym = syms[0] if syms else None
            if sym:
                target_addr = sym.address
            else:
                # 3. Fallback: parse hex suffix from sub_401000 / loc_401000 / data_401000
                m = re.match(r"^(?:sub|fcn|loc|data|j_sub)_([0-9a-fA-F]+)$", func_name)
                if m:
                    target_addr = int(m.group(1), 16)

        if target_addr is not None:
            if not vf.navigate(vf.getCurrentView(), target_addr):
                bv.navigate(bv.view, target_addr)
        else:
            try:
                import binaryninja as bn
                bn.log_warn(f"[BinAssist] Could not resolve symbol/function: {func_name}")
            except Exception:
                pass

    def markdown_to_html(self, markdown_text):
        """Convert Markdown text to HTML for display with clickable BN navigation links"""
        try:
            html = render_markdown_to_html(markdown_text, include_css=False)
            html = self._linkify_bn_references(html)
            feedback_html = self._get_feedback_html()

            nav_css = """
            <style>
                a.bn-nav-link {
                    color: #4da6ff;
                    text-decoration: none;
                    border-bottom: 1px dotted #4da6ff;
                }
                a.bn-nav-link:hover {
                    text-decoration: underline;
                }
            </style>
            """

            return f"""
            {MARKDOWN_CSS}
            {nav_css}
            <div>
                {html}
                {feedback_html}
            </div>
            """
        except Exception:
            return f"<pre>{markdown_text}</pre>"

    def _get_feedback_html(self):
        """Generate HTML for RLHF feedback thumbs up/down links"""
        return """
        <div style='text-align: center; margin-top: 20px; padding-top: 10px; border-top: 1px solid #ddd;'>
            <a href='rlhf://upvote' style='text-decoration: none; color: #666; margin-right: 15px; font-size: 14px;'>👍</a>
            <a href='rlhf://downvote' style='text-decoration: none; color: #666; margin-right: 15px; font-size: 14px;'>👎</a>
        </div>
        """

    def _on_anchor_clicked(self, url):
        """Handle clicks on HTML anchors (RLHF feedback, Mermaid links, and BN navigation)"""
        url_str = url.toString()
        try:
            import binaryninja as bn
            bn.log_info(f"[BinAssist] Anchor clicked: {url_str}")
        except Exception:
            pass

        if url_str == "rlhf://upvote":
            self.rlhf_feedback_requested.emit(True)
        elif url_str == "rlhf://downvote":
            self.rlhf_feedback_requested.emit(False)
        elif url_str.startswith("mermaid://view/"):
            try:
                idx = int(url_str.split("/")[-1])
                self._ensure_mermaid_panel_visible()
                self.mermaid_panel.select_diagram(idx)
            except ValueError:
                pass
        elif url_str.startswith("bn-addr://"):
            try:
                addr = int(url_str.removeprefix("bn-addr://"), 16)
                self._navigate_to_address(addr)
            except ValueError:
                pass
        elif url_str.startswith("bn-func://"):
            func_name = unquote(url_str.removeprefix("bn-func://"))
            if func_name:
                self._navigate_to_function(func_name)

    def _on_explain_function_clicked(self):
        """Handle explain function button click - toggles between explain and stop"""
        if self.function_query_running:
            self.stop_function_requested.emit()
        else:
            self.explain_function_requested.emit()

    def _on_explain_line_clicked(self):
        """Handle explain line button click - toggles between explain and stop"""
        if self.line_query_running:
            self.stop_line_requested.emit()
        else:
            self.explain_line_requested.emit()

    def set_function_query_running(self, running: bool):
        """Update function query running state and button text"""
        was_running = self.function_query_running
        self.function_query_running = running
        if running:
            self.explain_function_button.setText("Stop")
            self.explain_function_button.setStyleSheet("background-color: #ff6b6b; color: white;")
            self.edit_save_button.setEnabled(False)
            self.edit_save_button.setToolTip("Edit mode disabled during query execution")
        else:
            self.explain_function_button.setText("Explain Function")
            self.explain_function_button.setStyleSheet("")
            if not self.line_query_running:
                self.edit_save_button.setEnabled(True)
                self.edit_save_button.setToolTip("Toggle edit mode")
            # Re-render once streaming finishes so complete Mermaid blocks and links are processed
            if was_running and self.markdown_content and not self.is_edit_mode:
                self.set_explanation_content(self.markdown_content)

    def set_line_query_running(self, running: bool):
        """Update line query running state and button text"""
        self.line_query_running = running
        if running:
            self.explain_line_button.setText("Stop")
            self.explain_line_button.setStyleSheet("background-color: #ff6b6b; color: white;")
            self.edit_save_button.setEnabled(False)
            self.edit_save_button.setToolTip("Edit mode disabled during query execution")
        else:
            self.explain_line_button.setText("Explain Line")
            self.explain_line_button.setStyleSheet("")
            if not self.function_query_running:
                self.edit_save_button.setEnabled(True)
                self.edit_save_button.setToolTip("Toggle edit mode")