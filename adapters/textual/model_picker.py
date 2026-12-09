"""Model picker overlay and incremental provider model-list workers."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING

from textual import work
from textual.containers import Container, Horizontal, VerticalScroll
from textual.widgets import Input, Static, Tree

if TYPE_CHECKING:
    from adapters.textual.app import AgentTextualApp


def _enter_model_select_mode(self: AgentTextualApp) -> None:
    if self._processing:
        self._append_chat("System", "Cannot switch models while AI is processing.")
        return

    self._mode = "model_select"
    self._refresh_footer_bindings()
    self._model_search = ""
    self.query_one("#chat_row", Horizontal).add_class("hidden")
    self.query_one("#model_select", Container).remove_class("hidden")
    self.screen.add_class("model-select-mode")

    input_widget = self.query_one("#input", Input)
    input_widget.value = ""
    input_widget.placeholder = "Search models... Enter selects one match, Ctrl+G cancels"
    input_widget.focus()

    if self._models_by_provider:
        # Show the cached model list immediately for fast selection, then
        # start a background refresh below. This lets a provider that failed
        # previously recover on the next \models open without making the
        # user wait on an empty/loading tree.
        self._render_model_tree()
    else:
        self._set_model_header("Loading provider model lists...")
        self._show_model_loading_tree()

    if not self._model_tree_loading:
        self._model_tree_loading = True
        self._load_models_worker()


def _exit_model_select_mode(self: AgentTextualApp) -> None:
    self._mode = "chat"
    self._refresh_footer_bindings()
    self.query_one("#model_select", Container).add_class("hidden")
    self.query_one("#chat_row", Horizontal).remove_class("hidden")
    self.screen.remove_class("model-select-mode")

    input_widget = self.query_one("#input", Input)
    input_widget.value = ""
    input_widget.placeholder = "Type a message and press Enter..."
    input_widget.focus()
    self.query_one("#chat_scroll", VerticalScroll).scroll_end(animate=False)


def action_cancel_model_select(self: AgentTextualApp) -> None:
    if self._mode == "model_select":
        self._exit_model_select_mode()


def _set_model_header(self: AgentTextualApp, text: str) -> None:
    self.query_one("#model_header", Static).update(text)


def _show_model_loading_tree(self: AgentTextualApp) -> None:
    tree = self.query_one("#model_tree", Tree)
    root = tree.root
    root.set_label("Models")
    root.remove_children()
    root.add_leaf("Loading models...")
    root.expand()


def _models_with_default(self: AgentTextualApp, provider_key: str, models: list[str]) -> list[str]:
    provider = self.runtime.providers[provider_key]
    unique_models = list(dict.fromkeys(models))
    if provider.default_model:
        unique_models = [provider.default_model] + [
            model for model in unique_models if model != provider.default_model
        ]
    return unique_models


def _start_model_loading_incremental(self: AgentTextualApp) -> None:
    # Preserve any cached model lists so reopening \models is instant.
    # Provider API results fill in as each parallel refresh completes.
    had_cached_models = bool(self._models_by_provider)
    previous_models = self._models_by_provider
    self._models_by_provider = {
        key: self._models_with_default(key, previous_models.get(key, []))
        for key in self.runtime.providers
    }
    self._model_provider_status = {
        key: "skipped" if not provider.supports_model_listing else "loading"
        for key, provider in self.runtime.providers.items()
    }
    self._model_tree_loaded = had_cached_models
    self._model_tree_loading = True

    if self._mode == "model_select":
        self._render_model_tree()


@work(thread=True, exclusive=True, group="model-listing")


def _load_models_worker(self: AgentTextualApp) -> None:
    self._from_any_thread(self._start_model_loading_incremental)

    fetchable = {
        key: provider
        for key, provider in self.runtime.providers.items()
        if provider.supports_model_listing
    }

    if not fetchable:
        self._from_any_thread(self._finish_model_loading)
        return

    def fetch_one(key: str) -> tuple[str, list[str]]:
        models = self.runtime.provider_models(key)
        return key, models

    max_workers = min(len(fetchable), 8)
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_key = {
            executor.submit(fetch_one, key): key
            for key in fetchable
        }

        for future in as_completed(future_to_key):
            key = future_to_key[future]
            provider = self.runtime.providers[key]
            try:
                finished_key, models = future.result()
            except Exception as e:  # noqa: BLE001
                print(f"[model-listing] {provider.label}: {e}", flush=True)
                finished_key = key
                models = []

            self._from_any_thread(
                self._update_provider_models_incremental,
                finished_key,
                models,
            )

    self._from_any_thread(self._finish_model_loading)


def _update_provider_models_incremental(self: AgentTextualApp, provider_key: str, models: list[str]) -> None:
    if provider_key not in self.runtime.providers:
        return

    if models:
        self._models_by_provider[provider_key] = self._models_with_default(provider_key, models)
    else:
        # list_provider_models currently returns [] for both errors and real
        # empty lists. Keep any cached successful list on refresh failure; on
        # first load this still leaves the configured default_model visible.
        self._models_by_provider[provider_key] = self._models_with_default(
            provider_key,
            self._models_by_provider.get(provider_key, []),
        )

    self._model_provider_status[provider_key] = "loaded"
    if self._mode == "model_select":
        self._render_model_tree()


def _finish_model_loading(self: AgentTextualApp) -> None:
    for key, status in list(self._model_provider_status.items()):
        if status == "loading":
            self._model_provider_status[key] = "unavailable"

    self._model_tree_loaded = True
    self._model_tree_loading = False
    if self._mode == "model_select":
        self._render_model_tree()


def _render_model_tree(self: AgentTextualApp) -> None:
    if self._mode != "model_select":
        return

    tree = self.query_one("#model_tree", Tree)
    root = tree.root
    root.set_label("Models")
    root.remove_children()
    root.expand()

    query = self._model_search.lower()
    current_provider = self.state.model_config.provider_key
    current_model = self.state.model_config.model
    visible_matches: list[tuple[str, str]] = []

    for key, provider in self.runtime.providers.items():
        models = self._models_by_provider.get(key, [])
        provider_matches = query in key.lower() or query in provider.label.lower()
        filtered_models = [
            model for model in models
            if not query or provider_matches or query in model.lower()
        ]

        if query and not filtered_models:
            continue

        status = self._model_provider_status.get(key, "loaded" if self._model_tree_loaded else "loading")
        status_suffix = ""
        if status == "loading":
            status_suffix = " — loading..."
        elif status == "unavailable":
            status_suffix = " — unavailable"
        elif status == "skipped":
            status_suffix = " — listing disabled"

        provider_node = root.add(f"{provider.label} [{key}]{status_suffix}")
        provider_node.expand()

        if not filtered_models:
            if status == "loading":
                provider_node.add_leaf("Loading models...")
            elif status == "unavailable":
                provider_node.add_leaf("Could not fetch models; enter model ID manually or configure default_model")
            else:
                provider_node.add_leaf("No models available; configure default_model")
            continue

        for model in filtered_models:
            visible_matches.append((key, model))
            marker = "✓ " if key == current_provider and model == current_model else ""
            node = provider_node.add_leaf(f"{marker}{model}")
            node.data = ("model", key, model)

    self._visible_model_matches = visible_matches

    if not visible_matches:
        root.add_leaf("No models match your search.")
        self._set_model_header("No matching models. Change the search text or press Ctrl+G to cancel.")
    elif query:
        loading_count = sum(
            1 for status in self._model_provider_status.values()
            if status == "loading"
        )
        loading_suffix = f" {loading_count} provider(s) still loading." if loading_count else ""
        self._set_model_header(
            f"{len(visible_matches)} matching model(s). Narrow to one and press Enter, or select a tree item."
            f"{loading_suffix}"
        )
    else:
        loading_count = sum(
            1 for status in self._model_provider_status.values()
            if status == "loading"
        )
        if loading_count:
            self._set_model_header(
                f"Model lists are loading in parallel; {loading_count} provider(s) still pending. "
                "Type to search; Enter selects one match; Ctrl+G cancels."
            )
        else:
            self._set_model_header(
                "Select a model from the tree. Type to search; Enter selects one match; Ctrl+G cancels."
            )


def _submit_model_selection(self: AgentTextualApp) -> None:
    if len(self._visible_model_matches) == 1:
        provider_key, model = self._visible_model_matches[0]
        self._switch_model(provider_key, model)
        return

    if not self._visible_model_matches:
        self._set_model_header("No matching models. Change the search text or press Ctrl+G to cancel.")
        return

    self._set_model_header(
        f"{len(self._visible_model_matches)} matches. Narrow search to one model or select a tree item."
    )


def _rebuild_runtime_for_provider_model(self: AgentTextualApp, provider, model: str) -> None:
    """Ask the runtime to switch; it owns the client and model context."""
    self.runtime.switch_model(provider.key, model)
    self._drain_runtime_events()
    self._refresh_state()


def _switch_model(self: AgentTextualApp, provider_key: str, model: str) -> None:
    provider = self.runtime.providers.get(provider_key)
    if provider is None:
        self._set_model_header(f"Unknown provider: {provider_key}")
        return

    try:
        self._rebuild_runtime_for_provider_model(provider, model)
    except Exception as e:  # noqa: BLE001
        self._set_model_header(f"Model switch failed: {e}")
        return

    self._exit_model_select_mode()
    if not getattr(self.runtime, "supports_privileged_approval", True):
        self._append_chat("System", "Model switch requested; awaiting server confirmation.")
    else:
        self._append_chat(
            "System",
            f"Model changed to {self.state.model_config.provider_label} / {self.state.model_config.model}.",
        )
