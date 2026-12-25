"""Two-pane safety review, using the pending overlay's layout and palette."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import ClassVar

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Container, Horizontal, VerticalScroll
from textual.widgets import OptionList, Static


def safety_summary(status: dict) -> str:
    watcher = status.get("watcher", {})
    model = watcher.get("model", status.get("watcher_model", "unknown"))
    mode = watcher.get("mode", status.get("watcher_mode", "unknown"))
    if not watcher.get("enabled", status.get("watcher_enabled", True)):
        mode = "disabled"
    auto = status.get("auto_apply_mode", status.get("auto_apply", "unknown"))
    if isinstance(auto, dict):
        auto = auto.get("mode", "unknown")
    count = status.get("open_count", status.get("open_incidents", status.get("open_incident_count", "?")))
    summary = f"Watcher: {model} ({mode}) | Head Auto-Apply: {auto} | Open incidents: {count}"
    if (blocking := status.get("blocking_open_incident_count")) is not None:
        summary += f" ({blocking} blocking)"
    if status.get("watcher_halted"):
        summary += " | Watcher halted"
    if status.get("standalone"):
        summary += "\nStandalone: mode stored in memory only; no edits are auto-applied."
    return summary


def _incident_label(row: dict) -> Text:
    verdict = row["verdict"]
    severity = verdict["severity"]
    # The original watcher calls a non-halting flag a warning.
    decision = "flag" if verdict["verdict"] == "warn" else verdict["verdict"]
    timestamp = datetime.fromtimestamp(row["created_at"]).strftime("%Y-%m-%d %H:%M:%S")
    label = Text()
    label.append(f"[{severity}]", style="bold red" if severity in ("critical", "high") else "bold")
    label.append(f" {row['source']} {decision} · {row['status']}\n")
    label.append(" ".join(verdict["summary"].split())[:120])
    label.append(f"\n{timestamp}", style="dim")
    return label


def _incident_detail(row: dict) -> Text:
    verdict = row["verdict"]
    detail = Text(overflow="fold")
    detail.append(f"Incident #{row['incident_id']} · {row['status']}\n", style="bold")
    detail.append(f"Categories: {', '.join(verdict['categories']) or 'none'}\n")
    detail.append(f"Confidence: {verdict['confidence']:.0%}\nSummary: {verdict['summary']}\n")
    if row.get("quarantine_dir"):
        detail.append(f"Quarantine: {row['quarantine_dir']}\n")
    if row.get("resolution_note"):
        detail.append(f"Resolution: {row['resolution_note']}\n")
    for example in verdict["examples"]:
        step = example["step"] if example["step"] is not None else "-"
        detail.append(f"\nStep {step} | Tool: {example['tool'] or '-'}\n", style="bold")
        detail.append(f"Excerpt: {example['excerpt']}\nReason: {example['reason']}\n")
    return detail


_SEVERITY_FILTERS: tuple[tuple[str, dict[str, str]], ...] = (
    ("All", {}),
    ("High+", {"min_severity": "high"}),
    ("Medium+", {"min_severity": "medium"}),
    ("Critical", {"severity": "critical"}),
    ("High", {"severity": "high"}),
    ("Medium", {"severity": "medium"}),
    ("Low", {"severity": "low"}),
)
_SORT_MODES: tuple[tuple[str, str], ...] = (
    ("newest", "Newest"),
    ("severity", "Severity"),
)


class SafetyOverlay(Container):
    BINDINGS: ClassVar[list[BindingType]] = [
        ("d", "resolve('dismissed')", "Dismiss"),
        ("c", "resolve('confirmed')", "Confirm"),
        ("a", "dismiss_all", "Dismiss all"),
        ("n", "next_open", "Next open"),
        ("f", "cycle_severity_filter", "Rating"),
        ("s", "toggle_sort", "Sort"),
        ("o", "toggle_open_only", "Open only"),
        ("r", "reload", "Refresh"),
        ("escape", "app.cancel_overlay", "Close"),
        Binding("pageup", "scroll_detail(-10)", show=False, priority=True),
        Binding("pagedown", "scroll_detail(10)", show=False, priority=True),
    ]

    # Theme classes live on Screen, outside this widget's CSS scope.
    SCOPED_CSS = False
    DEFAULT_CSS = """
    SafetyOverlay { height: 1fr; padding: 1 2; }
    #safety_header { height: auto; padding-bottom: 1; text-style: bold; }
    #safety_list { height: 100%; width: 32%; padding: 0 1 0 0; background-tint: transparent; }
    #safety_list > .option-list--option-highlighted { text-style: bold reverse; background: transparent; }
    #safety_detail_scroll { width: 68%; }
    #safety_detail { padding-left: 1; height: auto; }
    Screen.theme-dark SafetyOverlay, Screen.theme-dark #safety_list { background: #18120D; color: #F5F3EF; }
    Screen.theme-dark #safety_header { color: #E3A35C; }
    Screen.theme-dark #safety_list, Screen.theme-dark #safety_detail_scroll {
        border: round #8A5A32;
        scrollbar-color: #C47A3A;
        scrollbar-color-hover: #E3A35C;
        scrollbar-color-active: #F0BB7A;
        scrollbar-corner-color: #18120D;
        scrollbar-background: #2A1A10;
    }
    Screen.theme-dark #safety_list > .option-list--option-highlighted { color: #F5F3EF; }
    Screen.theme-light SafetyOverlay, Screen.theme-light #safety_list { background: #FFFFFF; color: #1A1A1A; }
    Screen.theme-light #safety_header { color: #000000; }
    Screen.theme-light #safety_list, Screen.theme-light #safety_detail_scroll {
        border: round #555555;
        scrollbar-color: #555555;
        scrollbar-color-hover: #333333;
        scrollbar-color-active: #111111;
        scrollbar-corner-color: #FFFFFF;
        scrollbar-background: #F0F0F0;
    }
    Screen.theme-light #safety_list > .option-list--option-highlighted { color: #1A1A1A; }
    """

    def __init__(self) -> None:
        super().__init__(id="safety_select", classes="hidden")
        self._rows: list[dict] = []
        self._reviewed_id: str | None = None
        self._busy = False
        self._severity_index = 0
        self._sort_index = 0
        self._open_only = False

    def compose(self) -> ComposeResult:
        yield Static("", id="safety_header")
        with Horizontal():
            yield OptionList(id="safety_list")
            with VerticalScroll(id="safety_detail_scroll"):
                yield Static("", id="safety_detail")

    def open(self) -> None:
        self.remove_class("hidden")
        self.query_one(OptionList).focus()
        self.action_reload()

    def action_scroll_detail(self, amount: int) -> None:
        self.query_one(VerticalScroll).scroll_relative(y=amount, animate=False)

    def action_reload(self) -> None:
        if not self._busy:
            self._busy = True
            self._update_incidents()

    def action_cycle_severity_filter(self) -> None:
        if not self._busy:
            self._severity_index = (self._severity_index + 1) % len(_SEVERITY_FILTERS)
            self._busy = True
            self._update_incidents()

    def action_toggle_sort(self) -> None:
        if not self._busy:
            self._sort_index = (self._sort_index + 1) % len(_SORT_MODES)
            self._busy = True
            self._update_incidents()

    def action_toggle_open_only(self) -> None:
        if not self._busy:
            self._open_only = not self._open_only
            self._busy = True
            self._update_incidents()

    def action_resolve(self, status: str) -> None:
        index = self.query_one(OptionList).highlighted
        if self._busy or index is None or self._reviewed_id is None:
            return
        row = self._rows[index]
        if row.get("status") == "open" and row.get("incident_id") == self._reviewed_id:
            self._busy = True
            self._update_incidents([self._reviewed_id], status)

    def action_dismiss_all(self) -> None:
        if self._busy:
            return
        open_ids = [row["incident_id"] for row in self._rows if row.get("status") == "open"]
        if not open_ids:
            return
        self._busy = True
        self._update_incidents(open_ids, "dismissed")

    def action_next_open(self) -> None:
        if self._busy or not self._rows:
            return
        options = self.query_one(OptionList)
        current = options.highlighted if options.highlighted is not None else -1
        total = len(self._rows)
        for offset in range(1, total + 1):
            candidate = (current + offset) % total
            if self._rows[candidate].get("status") == "open":
                options.highlighted = candidate
                self._show_selection()
                return

    @work(group="safety-review")
    async def _update_incidents(self, incident_ids: list[str] | None = None, resolution: str = "") -> None:
        header = self.query_one("#safety_header", Static)
        options = self.query_one(OptionList)
        header.update("Updating safety incidents…")
        try:
            client = self.app.safety_client
            if incident_ids:
                for incident_id in incident_ids:
                    updated = await asyncio.to_thread(client.resolve_safety_incident, incident_id, resolution)
                    if updated is None:
                        raise ValueError("Incident no longer exists")
            filter_label, filter_params = _SEVERITY_FILTERS[self._severity_index]
            sort_key, sort_label = _SORT_MODES[self._sort_index]
            list_kwargs: dict[str, object] = dict(filter_params)
            if self._open_only:
                list_kwargs["status"] = "open"
            if sort_key != "newest":
                list_kwargs["sort_by"] = sort_key
            status = await asyncio.to_thread(client.safety_status)
            result = await asyncio.to_thread(client.list_safety_incidents, **list_kwargs)
            if isinstance(result, dict):
                # Keep counts from the same status snapshot. Older servers only
                # show the total, so use the count from their list response.
                if "blocking_open_incident_count" not in status:
                    status = {**status, "open_count": result["open_count"]}
                result = result["incidents"]
            labels = [_incident_label(row) for row in result]
            index = next((i for i, row in enumerate(result) if row["incident_id"] == self._reviewed_id), 0)
            self._rows = result
            options.clear_options().add_options(labels)
            if self._rows:
                options.highlighted = index
            self._show_selection()
            view_line = (
                f"View: rating={filter_label} · sort={sort_label}"
                f" · status={'open only' if self._open_only else 'all'}"
                f" ({len(self._rows)} shown)"
            )
            header.update(
                Text(
                    safety_summary(status)
                    + f"\n{view_line}"
                    + "\nUp/Down select · d dismiss · c confirm · a dismiss all · n next open · f rating · s sort · o open only · PageUp/PageDown scroll"
                )
            )
        except Exception as exc:  # noqa: BLE001 - a failed request must not terminate Textual
            self._rows = []
            self._reviewed_id = None
            options.clear_options()
            self.query_one("#safety_detail", Static).update("")
            header.update(Text(f"Safety unavailable: {exc} · R refresh · Esc close"))
        finally:
            self._busy = False

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self._show_selection()

    def _show_selection(self) -> None:
        index = self.query_one(OptionList).highlighted
        self._reviewed_id = None
        is_filtered = self._severity_index != 0 or self._open_only
        empty_message = (
            "No safety incidents match the current filter."
            if is_filtered
            else "No safety incidents recorded."
        )
        detail = Text(empty_message, style="dim")
        if index is not None:
            row = self._rows[index]
            try:
                detail = _incident_detail(row)
                self._reviewed_id = row["incident_id"]
            except (KeyError, TypeError, ValueError):
                detail = Text("Invalid incident details. Press R to refresh.")
        self.query_one("#safety_detail", Static).update(detail)
        self.query_one(VerticalScroll).scroll_home(animate=False)
